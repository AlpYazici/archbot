"""Personal-data and secret masking for everything an agent reads.

Applied by the engine to the issue (title, description, comments) right
after it is read from the tracker, so no phase prompt ever carries the raw
values. Built-in classes are generic; instance-specific identifiers (e.g. a
national id format) come from the profile as extra named regexes.

    [privacy]
    mask = ["secret", "email", "phone", "iban"]      # built-in classes to apply
    patterns = { national_id = '\\b[1-9][0-9]{10}\\b' }  # extra classes

A match is replaced by `[<class> masked]`; the class names, not the values,
are what the agent sees. Before any class, `mask` strips the invisible
characters that can hide instructions from a human reader while a model
still reads them (counted as `invisible_unicode`).
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping

from pydantic import BaseModel, Field

BUILTIN: dict[str, str] = {
    # key=value style credentials and well-known token prefixes
    "secret": (r"(?i)\b(?:api[_-]?key|token|secret|password|passwd|authorization)\b\s*[:=]\s*\S+"
               r"|\b(?:ghp|gho|ghs|github_pat)_[A-Za-z0-9_]{20,}"
               r"|\bsk-[A-Za-z0-9_-]{20,}|\bxox[abprs]-[A-Za-z0-9-]{10,}|\bAKIA[0-9A-Z]{16}\b"),
    "email": r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b",
    "iban": r"\b[A-Z]{2}\d{2}(?:\s?[A-Z0-9]{4}){3,7}(?:\s?[A-Z0-9]{1,3})?\b",
    "phone": r"(?<![\w+])\+?\d{1,3}?[\s.-]?\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{2}[\s.-]?\d{2}(?!\d)",
}


class PrivacyRules(BaseModel):
    mask: list[str] = Field(default_factory=lambda: ["secret"])
    patterns: dict[str, str] = Field(default_factory=dict)

    def compiled(self) -> list[tuple[str, re.Pattern[str]]]:
        out = []
        for name in self.mask:
            if name not in BUILTIN:
                raise ValueError(f"unknown privacy class {name!r}; built-ins: {sorted(BUILTIN)}")
            out.append((name, re.compile(BUILTIN[name])))
        # Instance patterns first-class too; applied before the generic phone
        # rule would swallow e.g. an 11-digit id.
        return [(n, re.compile(p)) for n, p in self.patterns.items()] + out


# Characters a human reader does not see but a model reads (the "Rules File
# Backdoor" class): zero-width (U+200B-U+200F, U+2060-U+2064, U+FEFF), bidi
# controls (U+202A-U+202E, U+2066-U+2069) and Unicode tags (U+E0000-U+E007F).
INVISIBLE = "invisible_unicode"
_INVISIBLE_RE = re.compile(
    "[\u200b-\u200f\u2060-\u2064\ufeff\u202a-\u202e\u2066-\u2069\U000e0000-\U000e007f]")


def mask(text: str, rules: list[tuple[str, re.Pattern[str]]]) -> tuple[str, dict[str, int]]:
    """`text` without invisible characters (whatever the rules) and with every
    rule's matches masked; the counts per class, `INVISIBLE` included."""
    text, n = _INVISIBLE_RE.subn("", text)
    counts: dict[str, int] = {INVISIBLE: n} if n else {}
    for name, rx in rules:
        text, n = rx.subn(f"[{name} masked]", text)
        if n:
            counts[name] = counts.get(name, 0) + n
    return text, counts


# Environment variables whose values are credentials, by name: the Claude
# tokens (`…_TOKEN`, `…_TOKEN_2`), GitHub / Jira / Slack tokens, webhook
# secrets, private and API keys.
SECRET_ENV = re.compile(r"(?:TOKEN|SECRET|PASSWORD|PRIVATE_KEY|API_KEY)(?:_\d+)?$")


def scrub_env(text: str) -> str:
    """`text` without the literal value — plain or JSON-escaped — of any
    credential-named variable of this process's environment. What the
    platform stores of an agent run (the conversation, the live steps, the
    `runs` rows) can never carry one, whatever the agent printed; text that
    merely talks about tokens stays. A value with stray whitespace (a
    trailing newline) is also masked without it."""
    for name, value in os.environ.items():
        if len(value.strip()) < 8 or not SECRET_ENV.search(name):
            continue
        for form in (value, json.dumps(value)[1:-1], value.strip()):
            text = text.replace(form, "[secret masked]")
    return text


# Well-known credential shapes in a change's added lines (never the generic
# key=value one: code names tokens all the time). Anthropic keys
# (sk-ant-...); OpenAI-style ones (sk-..., sk-proj-...) only with a random
# body - upper and lower case and a digit -, not after a hyphen: kebab-case
# names (`--sk-primary-color`, `sk-test-000...`) are no key. The process's
# own keys are caught by value whatever their shape.
_LEAK = re.compile(r"\b(?:ghp|gho|ghs|ghu|github_pat)_[A-Za-z0-9_]{20,}|\bsk-ant-[A-Za-z0-9_-]{20,}"
                   r"|(?<![\w-])sk-(?=[A-Za-z0-9_-]*[A-Z])(?=[A-Za-z0-9_-]*[a-z])"
                   r"(?=[A-Za-z0-9_-]*\d)[A-Za-z0-9_-]{20,}"
                   r"|\bxox[abprs]-[A-Za-z0-9-]{10,}|\bxapp-\d-[A-Za-z0-9-]{10,}|\bAKIA[0-9A-Z]{16}\b"
                   r"|-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----")


def leaked_credentials(text: str) -> list[str]:
    """The kinds of credential `text` carries — the value of a
    credential-named variable of this process (by its name), or a
    well-known token shape — never the values themselves."""
    kinds = [f"the value of ${name}" for name, value in os.environ.items()
             if len(value.strip()) >= 8 and SECRET_ENV.search(name) and value.strip() in text]
    if _LEAK.search(text):
        kinds.append("a token-shaped string")
    return kinds


def credential_refusal(added: Mapping[str, str]) -> str | None:
    """Why a change is not committed when the lines it adds (`added`, per
    path) carry a credential — its files and kinds, never the values; None
    when they carry none."""
    leaks = {path: kinds for path, text in added.items() if (kinds := leaked_credentials(text))}
    if not leaks:
        return None
    return ("the change contains a credential — nothing is committed ("
            + "; ".join(f"{path}: {', '.join(kinds)}" for path, kinds in leaks.items()) + ")")


def scrub_json(value):
    """`scrub_env` over every string of a JSON-serializable value."""
    return json.loads(scrub_env(json.dumps(value)))
