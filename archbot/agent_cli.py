#!/usr/bin/env python3
"""archbot-agent: the agent runtime for any OpenAI-compatible chat-completions
API, a drop-in for the `claude` CLI as the bot runs it (agent_execution): the
argv of `AgentCommand.build_command` (an unknown flag is an error), the
prompt on stdin, stream-json on stdout, `--session-id` / `--resume`, SIGINT
to interrupt. Standard library only, Python 3.11: the sandbox image installs
it as archbot-agent, as it does tools_relay.py.

It is the runtime's permission engine: the built-ins Read, Write, Edit,
Glob, Grep, Bash and the MCP servers' tools are exposed only as `--tools` and
`--allowedTools` grant them, minus `--disallowedTools`; any other call is an
error result, never a prompt. The file tools stay under the working
directory and the `--add-dir` roots (symlinks resolved); Bash and the MCP
servers run without the OPENAI_* variables; the Bash deny patterns are
defence in depth - the container is the barrier.

Environment: OPENAI_API_KEY (required), OPENAI_BASE_URL (default
https://api.openai.com/v1), OPENAI_MODEL (without --model), the proxy
variables, and the home ARCHBOT_AGENT_HOME, else CLAUDE_CONFIG_DIR, else
~/.archbot-agent. A session is <home>/agent-sessions/<id>.jsonl, one chat
message per line, appended as it comes; the system prompt is not kept.

Exit codes: 0 success, 1 an error result (API error, turn cap, a failure
named by its type only), 2 a usage or setup error (stderr, no stream), 130
interrupted (no result event).
"""

import fnmatch
import http.client
import json
import os
import queue
import re
import shlex
import signal
import stat
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
import uuid
from pathlib import Path

VERSION = "1.0.0"
DEFAULT_BASE_URL = "https://api.openai.com/v1"
BUILTINS = ("Read", "Write", "Edit", "Glob", "Grep", "Bash")
SESSIONS = "agent-sessions"

# The result texts of failed API calls. The 429 one matches the account
# pool's limit patterns (accounts._LIMIT, the reset epoch accounts._EPOCH) so
# the account cools down; the other two must not: every account would fail
# the same way.
RATE_LIMIT = "API Error: 429 rate limit"
OVERFLOW = "API Error: the conversation is longer than the model's context window"
NO_TOOLS = "API Error: the model does not support tool calls; choose one with function calling"
# The answer a resume gives a tool call an interrupt left without one: the
# API rejects a call id without its result.
INTERRUPTED = "The run was interrupted before this tool call returned; it may have run in part."

_READ_LINES = 2000          # lines of a Read without a limit
_LINE_MAX = 2000            # characters kept of one line
_FILE_MAX = 10 << 20        # bytes of a file Read or Edit loads
_READ_MAX = 100_000         # characters of a Read result
_OUTPUT_MAX = 30_000        # characters of a Grep or Bash result
_GLOB_MAX = 1000            # paths of a Glob result
_BASH_MS, _BASH_MAX_MS = 120_000, 600_000
_SEARCH_SECONDS = 120
_HTTP_SECONDS = 600
_MCP_SECONDS = 600
_RETRY_DELAYS = (1, 3)      # seconds before the two retries of a 5xx / connection error
# A 429 whose Retry-After is this short (a per-minute limit) is waited out in
# place, up to _RATE_WAITS times per call; a longer one ends the run, so the
# pool rests the account.
_RATE_WAIT_MAX, _RATE_WAITS = 60, 3

# Flags with a value; those in _REPEATED add up, any other's last value wins.
# Accepted without effect: --effort, --permission-prompts,
# --system-prompt-snapshot, --setting-sources, --max-budget-usd (no cost
# here) and the switches -p, --verbose, --strict-mcp-config (no MCP config is
# read but --mcp-config's).
_VALUED = frozenset((
    "--output-format", "--permission-mode", "--permission-prompts", "--effort", "--tools",
    "--allowedTools", "--disallowedTools", "--append-system-prompt", "--add-dir",
    "--system-prompt-snapshot", "--setting-sources", "--resume", "--session-id", "--max-turns",
    "--model", "--mcp-config", "--max-budget-usd",
))
_REPEATED = frozenset(("--add-dir", "--tools", "--allowedTools", "--disallowedTools",
                       "--mcp-config"))
_SWITCHES = frozenset(("-p", "--print", "--verbose", "--strict-mcp-config", "--version"))
_SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_TOOL_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")

# Live Bash and MCP server processes, each the leader of its own process
# group: an interrupt kills the groups.
_CHILDREN: set = set()


class UsageError(Exception):
    """A bad command line or setup: exit 2, no stream."""


class ToolError(Exception):
    """A tool call that failed: an error result for the model."""


class ApiError(Exception):
    """A failed API call: its text is the run's error result."""


def _warn(message: str) -> None:
    sys.stderr.write(f"archbot-agent: {message}\n")
    sys.stderr.flush()


def _emit(event: dict) -> None:
    sys.stdout.write(json.dumps(event) + "\n")
    sys.stdout.flush()


def _cap(text: str, limit: int) -> str:
    """`text` cut to `limit` characters, its middle dropped."""
    if len(text) <= limit:
        return text
    half = limit // 2
    return f"{text[:half]}\n... ({len(text) - 2 * half} characters cut) ...\n{text[-half:]}"


def parse_args(argv: list) -> dict:
    """The command line as {flag: value}; the repeatable flags as lists."""
    opts: dict = {flag: [] for flag in _REPEATED}
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg in _SWITCHES:
            opts[arg] = True
            i += 1
            continue
        if arg not in _VALUED:
            raise UsageError(f"unknown option {arg}" if arg.startswith("-")
                             else f"unexpected argument {arg[:40]!r}: the prompt comes on stdin")
        if i + 1 == len(argv):
            raise UsageError(f"{arg} needs a value")
        if arg in _REPEATED:
            opts[arg].append(argv[i + 1])
        else:
            opts[arg] = argv[i + 1]
        i += 2
    if opts.get("--version"):
        return opts
    if opts.get("--output-format") != "stream-json":
        raise UsageError("--output-format stream-json is required")
    if str(opts.get("--permission-mode", "")).lower() == "bypasspermissions":
        raise UsageError("--permission-mode bypassPermissions is refused: every tool must be "
                         "granted")
    turns = opts.get("--max-turns")
    if turns is not None and not (turns.isdigit() and int(turns) > 0):
        raise UsageError("--max-turns must be a positive number")
    if "--session-id" in opts and "--resume" in opts:
        raise UsageError("--session-id and --resume exclude each other")
    for flag in ("--session-id", "--resume"):
        if flag in opts and not _SESSION_ID.fullmatch(opts[flag]):
            raise UsageError(f"{flag}: not a session id: {opts[flag][:40]!r}")
    return opts


_ENTRY = re.compile(r"([A-Za-z0-9_-]+)(?:\((.*)\))?", re.DOTALL)


def _entries(values: list) -> list:
    """(name, spec) of every entry of tool lists ("Read,Bash(git *)", comma
    or space separated); spec is the text in parentheses, None without."""
    out, cur, depth = [], "", 0
    for ch in " ".join(values) + " ":
        if depth == 0 and (ch == "," or ch.isspace()):
            if cur:
                m = _ENTRY.fullmatch(cur)
                if not m:
                    raise UsageError(f"not a tool name or pattern: {cur!r}")
                out.append((m[1], m[2]))
            cur = ""
            continue
        depth += (ch == "(") - (ch == ")")
        cur += ch
    if cur:
        raise UsageError(f"unbalanced parentheses in {cur.strip()!r}")
    return out


class Policy:
    """What a run may use: the built-ins `--tools` offers (all six without
    it) that `--tools` or `--allowedTools` grant, the MCP tools `mcp__<server>`
    or `mcp__<server>__<tool>` grants, minus `--disallowedTools`. Fail closed:
    a scoped allow pattern grants nothing, a scoped deny pattern of a tool
    other than Bash denies the whole tool."""

    def __init__(self, tools: list, allowed: list, disallowed: list) -> None:
        listed, allow, deny = _entries(tools), _entries(allowed), _entries(disallowed)
        offered = {n for n, spec in listed if spec is None} if tools else set(BUILTINS)
        self.granted = {n for n, spec in listed + allow if spec is None}
        self.denied = {n for n, spec in deny if spec is None or n != "Bash"}
        self.bash_deny = [spec.strip() for n, spec in deny if n == "Bash" and spec is not None]
        self.builtins = [t for t in BUILTINS
                         if t in offered and t in self.granted and t not in self.denied]
        for n, spec in allow:
            if spec is not None:
                _warn(f"{n}({spec}) grants nothing: scoped allow patterns are not supported")

    def mcp_allowed(self, server: str, tool: str | None = None) -> bool:
        """Whether a server may start (tool None: one of its tools is
        granted), or one of its tools be exposed."""
        whole = f"mcp__{server}"
        names = [whole] if tool is None else [whole, f"{whole}__{tool}"]
        if any(n in self.denied for n in names):
            return False
        if tool is None:
            return any(g == whole or g.startswith(whole + "__") for g in self.granted)
        return any(n in self.granted for n in names)

    def bash_refusal(self, command: str) -> str | None:
        """Why `command` may not run - a --disallowedTools Bash pattern
        matches a command it runs - or None. A pattern names a command and
        its first words (`git *`, `gh`, `npm publish`): it matches them with
        any arguments. Fail closed: a command name the shell computes
        ($VAR, $(...), backticks, a glob, a brace expansion) is refused, and
        so is a shell that runs code from its input (a pipe, a redirection,
        a process substitution) or a BASH_ENV / ENV setting. Name matching
        cannot see code a program runs itself (python -c, a script written
        first, a copied binary): the container is the barrier."""
        if not self.bash_deny:
            return None
        try:
            commands = _commands(command)
        except ValueError as exc:
            return str(exc)
        for words, own in commands:
            head = words[0]
            if own and (head.startswith("$")
                        or (head not in ("[", "[[") and any(c in head for c in "*?[{"))):
                return f"the command name {head!r} is computed and cannot be checked"
            line = " ".join([os.path.basename(head), *words[1:]])
            for spec in self.bash_deny:
                base = spec[:-2] if spec.endswith((":*", " *")) else spec
                if fnmatch.fnmatchcase(line, base) or fnmatch.fnmatchcase(line, base + " *"):
                    return f"Bash({spec}) is denied"
        return None


_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\+?=")
_REDIRECT = re.compile(r"\d*(?:[<>]|&>)")
_REDIRECT_ALONE = re.compile(r"\d*(?:<<?<?|>>?|&>>?|[<>]&)-?")
_KEYWORDS = frozenset(("!", "if", "then", "else", "elif", "do", "while", "until", "time",
                       "coproc"))
# Commands that run their arguments as a command.
_WRAPPERS = frozenset(("env", "command", "builtin", "exec", "nohup", "nice", "timeout", "stdbuf",
                       "xargs", "sudo", "setsid", "find", "ionice", "taskset", "flock", "setpriv",
                       "prlimit", "chrt", "unshare", "nsenter"))
# Commands that run an argument as shell code.
_SHELLS = frozenset(("sh", "bash", "dash", "zsh", "ksh", "eval", "trap", "flock", "script"))
# Commands that run shell code from a file, or from their input without one.
_SOURCES = frozenset(("sh", "bash", "dash", "zsh", "ksh", "source", ".", "script"))
_C_OPTION = re.compile(r"-[A-Za-z]*c[A-Za-z]*|--command")
# Variables naming a file every new shell runs first.
_STARTUP = re.compile(r"(?:BASH_)?ENV=")


def _runs_input(words: list) -> bool:
    """Whether a shell, `source` or `script` runs code its command line does
    not hold: no -c, and no script file or one from a redirection or process
    substitution (script without -c runs a shell on its input)."""
    args = words[1:]
    if any(_C_OPTION.fullmatch(w) for w in args):
        return False  # the -c argument is checked as shell code
    if os.path.basename(words[0]) == "script" or any(re.match(r"\d*<", w) for w in args):
        return True
    k = 0
    while k < len(args) and args[k].startswith(("-", "+")):
        k += 2 if args[k] in ("-o", "+o", "-O", "+O") else 1
    return k >= len(args)


def _simple_commands(line: str) -> list:
    """`line` cut at ; & | newlines, ( ) { } and backticks outside quotes,
    and at ( ) and backticks inside double quotes, where command substitution
    runs too; the & of a redirection (2>&1, &>) is no cut. A backslash-newline
    is removed, as the shell does; an opening backtick leaves a `$`, as `$(`
    does; a brace not followed by a blank (`{a,b}`, `${x}`) stays in its word."""
    parts, cur, quote, i, ticks, braces = [], [], None, 0, False, 0
    while i < len(line):
        ch = line[i]
        if quote == "'":
            if ch == "'":
                quote = None
        elif ch == "\\":
            if line[i + 1:i + 2] != "\n":
                cur.append(line[i:i + 2])
            i += 2
            continue
        elif ch == '"':
            quote = None if quote else '"'
        elif quote is None and ch == "'":
            quote = "'"
        elif quote is None and ch == "{" and line[i + 1:i + 2] not in ("", " ", "\t", "\n"):
            braces += 1
        elif quote is None and ch == "}" and braces:
            braces -= 1
        elif ch == "`":
            ticks = not ticks
            parts.append("".join(cur) + ("$" if ticks else ""))
            cur = []
            i += 1
            continue
        elif ch in "()" or (quote is None and (
                ch in ";|\n{}" or (ch == "&" and line[i - 1:i] not in ("<", ">")
                                   and line[i + 1:i + 2] != ">"))):
            parts.append("".join(cur))
            cur = []
            i += 1
            continue
        cur.append(ch)
        i += 1
    parts.append("".join(cur))
    return parts


def _words(part: str) -> list:
    try:
        words = shlex.split(part)
    except ValueError:  # a part cut inside a quote
        words = [w.strip("\"'\\") for w in part.split()]
    return [w for w in words if w]


def _commands(line: str, depth: int = 0) -> list:
    """The command word lists `line` may run, each with whether it is a
    simple command's own (True) or the argument tail of a wrapper (False):
    the words after assignments, redirections and keywords; for a wrapper
    (env, xargs, find, ...) also every tail of its arguments; for a shell or
    eval the commands of each argument."""
    if depth > 3:
        raise ValueError("the command nests shells too deeply to be checked")
    out = []
    for part in _simple_commands(line):
        words = _words(part)
        if any(_STARTUP.match(w) for w in words):
            raise ValueError("BASH_ENV / ENV make a shell run a file first, "
                             "which cannot be checked")
        while words and (words[0] in _KEYWORDS or _ASSIGNMENT.match(words[0])
                         or _REDIRECT.match(words[0])):
            skip = _REDIRECT_ALONE.fullmatch(words[0]) or words[:2] == ["time", "-p"]
            words = words[2:] if skip else words[1:]
        if not words:
            continue
        out.append((words, True))
        name = os.path.basename(words[0])
        if name in _SOURCES and _runs_input(words):
            raise ValueError(f"{name} would run code from its input, which cannot be checked")
        if name in _WRAPPERS:
            out += [(words[k:], False) for k in range(1, len(words))]
        if name in _SHELLS:
            for word in words[1:]:
                out += _commands(word, depth + 1)
    return out


class Files:
    """The file tools' confinement: a path counts by where it really is
    (symlinks resolved) and must be under one of `roots`."""

    def __init__(self, cwd: str, roots: list) -> None:
        self.cwd, self.roots = cwd, roots

    def inside(self, real: str) -> bool:
        return any(real == r or real.startswith(r + os.sep) for r in self.roots)

    def resolve(self, path) -> str:
        if not isinstance(path, str) or not path.strip() or "\0" in path:
            raise ToolError("a path is required")
        real = os.path.realpath(os.path.join(self.cwd, path))
        if not self.inside(real):
            raise ToolError(f"{path} is outside the allowed directories: {', '.join(self.roots)}")
        return real


_PATH = {"file_path": ("string", ("The file's absolute path, or a path relative to the working "
                                 "directory"))}
_SCHEMAS = {
    "Read": (("Read a file. Returns numbered lines; read a long file in parts with offset and "
             "limit."),
             {**_PATH, "offset": ("integer", "The 1-based line to start at"),
              "limit": ("integer", f"How many lines (default {_READ_LINES})")}, ["file_path"]),
    "Write": ("Write a file, replacing it if it exists.",
              {**_PATH, "content": ("string", "The whole new content")}, ["file_path", "content"]),
    "Edit": (("Replace text in a file. old_string must occur exactly once, unless replace_all is "
             "true."), {**_PATH, "old_string": ("string", "The exact text to replace"),
                       "new_string": ("string", "The text to put in its place"),
                       "replace_all": ("boolean", "Replace every occurrence")},
             ["file_path", "old_string", "new_string"]),
    "Glob": ("List the files matching a glob pattern such as **/*.py.",
             {"pattern": ("string", "The glob pattern"),
              "path": ("string", "The directory to search (default: the working directory)")},
             ["pattern"]),
    "Grep": ("Search file contents for a regular expression (ripgrep). Returns path:line:text.",
             {"pattern": ("string", "The regular expression"),
              "path": ("string", ("The file or directory to search (default: the working "
                                 "directory)")),
              "glob": ("string", "Search only files matching this glob, e.g. *.ts")}, ["pattern"]),
    "Bash": (("Run a bash command in the working directory; returns its output, and its exit code "
             "when it fails. Every call starts a new shell."),
             {"command": ("string", "The command"),
              "timeout": ("integer", f"Milliseconds (default {_BASH_MS}, at most {_BASH_MAX_MS})")},
             ["command"]),
}


def _schema(name: str, description: str, params: dict, required: list) -> dict:
    props = {k: {"type": t, "description": d} for k, (t, d) in params.items()}
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": props, "required": required}}}


def _arg(args: dict, key: str) -> str:
    value = args.get(key)
    if not isinstance(value, str):
        raise ToolError(f"{key} must be a string")
    return value


def _int(value, default: int) -> int:
    try:
        return int(value) if value is not None else default
    except (TypeError, ValueError):
        return default


def _kill(proc) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        pass


def _crlf(text: str) -> bool:
    """Whether most of `text`'s line ends are CRLF."""
    return text.count("\r\n") * 2 > text.count("\n")


class Toolbox:
    """The tools a run exposes: their schemas for the API and their handlers.
    A call to any other name is an error result; nothing runs."""

    def __init__(self, policy: Policy, files: Files, env: dict, servers: list) -> None:
        self.policy, self.files, self.env = policy, files, env
        self.handlers = {name: getattr(self, "_" + name.lower()) for name in policy.builtins}
        self.schemas = [_schema(name, *_SCHEMAS[name]) for name in policy.builtins]
        for server in servers:
            for tool in server.tools:
                name = tool["name"]
                full = f"mcp__{server.name}__{name}"
                if not policy.mcp_allowed(server.name, name) or not _TOOL_NAME.fullmatch(full):
                    continue
                params = tool.get("inputSchema")
                self.handlers[full] = (lambda args, s=server, t=name: s.call(t, args))
                self.schemas.append({"type": "function", "function": {
                    "name": full, "description": str(tool.get("description") or "")[:1024],
                    "parameters": params if isinstance(params, dict)
                    else {"type": "object", "properties": {}}}})

    def run(self, name: str, args: dict | None) -> tuple:
        """(the result text, whether it is an error)."""
        handler = self.handlers.get(name)
        if handler is None:
            return f"Error: {name} is not an available tool", True
        if args is None:
            return "Error: the arguments of this call are not a JSON object", True
        try:
            return handler(args), False
        except ToolError as exc:
            return f"Error: {exc}", True
        except Exception as exc:  # noqa: BLE001 - a tool's failure is the model's to read
            return f"Error: {name} failed: {type(exc).__name__}: {exc}", True

    def _load(self, shown: str) -> bytes:
        """A regular file's bytes, opened without following a last symlink
        (one swapped in after the check) and without blocking on a FIFO."""
        real = self.files.resolve(shown)
        try:
            fd = os.open(real, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            raise ToolError(f"{shown} does not exist") from None
        except OSError as exc:
            raise ToolError(f"{shown}: {exc.strerror}") from None
        with os.fdopen(fd, "rb") as f:
            mode = os.fstat(fd).st_mode
            if stat.S_ISDIR(mode):
                raise ToolError(f"{shown} is a directory; list it with Glob")
            if not stat.S_ISREG(mode):
                raise ToolError(f"{shown} is not a regular file")
            data = f.read(_FILE_MAX + 1)
        if len(data) > _FILE_MAX:
            raise ToolError(f"{shown} is over {_FILE_MAX} bytes; search it with Grep or Bash")
        return data

    def _store(self, shown: str, text: str) -> None:
        """`text` as the file's whole content, written to a new file next to
        it and renamed over it (its mode kept): a failed write leaves the old
        content."""
        try:
            data = text.encode()
        except UnicodeEncodeError:
            raise ToolError("the text is not valid Unicode (a lone surrogate?); nothing was "
                            "written") from None
        real = self.files.resolve(shown)
        if os.path.lexists(real) and not os.path.isfile(real):
            raise ToolError(f"{shown} is not a regular file")
        folder = os.path.dirname(real)
        tmp = os.path.join(folder, f".{os.path.basename(real)}.{uuid.uuid4().hex[:8]}.archbot-tmp")
        try:
            os.makedirs(folder, exist_ok=True)
            mode = stat.S_IMODE(os.stat(real).st_mode) if os.path.exists(real) else None
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
        except OSError as exc:
            raise ToolError(f"{shown}: {exc.strerror}") from None
        try:
            with os.fdopen(fd, "wb") as f:
                if mode is not None:
                    os.fchmod(f.fileno(), mode)
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, real)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def _file_crlf(self, shown: str) -> bool:
        """Whether an existing file's lines end in CRLF."""
        try:
            data = self._load(shown)
        except ToolError:
            return False
        return _crlf(data.decode("utf-8", "replace"))

    def _read(self, args: dict) -> str:
        shown = _arg(args, "file_path")
        data = self._load(shown)
        if b"\0" in data[:8192]:
            return "[binary file]"
        lines = data.decode("utf-8", "replace").splitlines()
        if not lines:
            return "(empty file)"
        start = max(_int(args.get("offset"), 1), 1)
        if start > len(lines):
            raise ToolError(f"{shown} has {len(lines)} lines")
        chunk = lines[start - 1:start - 1 + max(_int(args.get("limit"), _READ_LINES), 1)]
        text = "\n".join(f"{n:>6}\t{line[:_LINE_MAX]}" for n, line in enumerate(chunk, start))
        rest = len(lines) - (start - 1 + len(chunk))
        if rest > 0:
            text += f"\n({rest} more lines: read on with offset={start + len(chunk)})"
        return _cap(text, _READ_MAX)

    def _write(self, args: dict) -> str:
        shown, content = _arg(args, "file_path"), _arg(args, "content")
        # Read shows lines without their CR: a CRLF file keeps its endings.
        stored = content.replace("\n", "\r\n") if "\r" not in content and self._file_crlf(shown) \
            else content
        self._store(shown, stored)
        return f"Wrote {shown} ({len(content)} characters)"

    def _edit(self, args: dict) -> str:
        shown, old = _arg(args, "file_path"), _arg(args, "old_string")
        new = _arg(args, "new_string")
        every = args.get("replace_all") in (True, "true")
        if not old:
            raise ToolError("old_string is empty")
        if old == new:
            raise ToolError("old_string and new_string are the same")
        try:
            text = self._load(shown).decode("utf-8")
        except UnicodeDecodeError:
            raise ToolError(f"{shown} is not UTF-8 text") from None
        if "\r" not in old + new and _crlf(text):  # Read showed the lines without their CR
            old, new = old.replace("\n", "\r\n"), new.replace("\n", "\r\n")
        count = text.count(old)
        if count == 0:
            raise ToolError(f"old_string was not found in {shown}")
        if count > 1 and not every:
            raise ToolError(f"old_string occurs {count} times in {shown}: add context to make it "
                            "unique, or set replace_all")
        self._store(shown, text.replace(old, new) if every else text.replace(old, new, 1))
        return f"Edited {shown}: {count if every else 1} replaced"

    def _glob(self, args: dict) -> str:
        pattern, base = _arg(args, "pattern"), args.get("path") or self.files.cwd
        if os.path.isabs(pattern):  # its fixed leading directories are the base
            parts = pattern.split("/")
            k = next((i for i, p in enumerate(parts) if any(c in p for c in "*?[")), len(parts) - 1)
            base, pattern = "/".join(parts[:k]) or "/", "/".join(parts[k:])
        real = self.files.resolve(base)
        if not os.path.isdir(real):
            raise ToolError(f"{base} is not a directory")
        found = []
        try:
            for p in Path(real).glob(pattern):
                if self.files.inside(os.path.realpath(p)) and p.is_file():
                    found.append(str(p))
                    if len(found) > _GLOB_MAX:
                        break
        except (ValueError, NotImplementedError) as exc:
            raise ToolError(f"bad pattern {pattern!r}: {exc}") from None
        if not found:
            return "No files found"
        more = f"\n(more than {_GLOB_MAX}: narrow the pattern)" if len(found) > _GLOB_MAX else ""
        return "\n".join(sorted(found[:_GLOB_MAX])) + more

    def _grep(self, args: dict) -> str:
        pattern = _arg(args, "pattern")
        real = self.files.resolve(args.get("path") or self.files.cwd)
        cmd = ["rg", "--no-config", "--line-number", "--no-heading", "--color", "never",
               "--max-columns", "500"]
        if args.get("glob"):
            cmd += ["--glob", _arg(args, "glob")]
        try:
            proc = subprocess.run([*cmd, "-e", pattern, "--", real], cwd=self.files.cwd,
                                  env=self.env, stdin=subprocess.DEVNULL, capture_output=True,
                                  timeout=_SEARCH_SECONDS, check=False)
        except FileNotFoundError:
            raise ToolError("ripgrep (rg) is not installed") from None
        except subprocess.TimeoutExpired:
            raise ToolError(f"the search took over {_SEARCH_SECONDS} s: narrow path or glob") \
                from None
        if proc.returncode == 1:
            return "No matches found"
        if proc.returncode != 0:
            raise ToolError(proc.stderr.decode("utf-8", "replace").strip()[:2000]
                            or f"rg exited with {proc.returncode}")
        return _cap(proc.stdout.decode("utf-8", "replace").rstrip(), _OUTPUT_MAX)

    def _bash(self, args: dict) -> str:
        command = _arg(args, "command")
        why = self.policy.bash_refusal(command)
        if why:
            raise ToolError(f"Permission denied: {why}")
        ms = min(max(_int(args.get("timeout"), _BASH_MS), 1000), _BASH_MAX_MS)
        shell = "/bin/bash" if os.path.exists("/bin/bash") else "/bin/sh"
        proc = subprocess.Popen([shell, "-c", command], cwd=self.files.cwd, env=self.env,
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, start_new_session=True)
        _CHILDREN.add(proc)
        try:
            out = proc.communicate(timeout=ms / 1000)[0]
        except subprocess.TimeoutExpired:
            _kill(proc)
            try:
                out = proc.communicate(timeout=5)[0]
            except subprocess.TimeoutExpired:  # a detached process still holds the pipe
                out = b""
            raise ToolError(f"Command timed out after {ms} ms\n"
                            + _cap(out.decode("utf-8", "replace"), _OUTPUT_MAX)) from None
        finally:
            _CHILDREN.discard(proc)
        text = _cap(out.decode("utf-8", "replace").rstrip(), _OUTPUT_MAX)
        if proc.returncode != 0:
            raise ToolError(f"Exit code {proc.returncode}\n{text}".rstrip())
        return text or "(no output)"


class McpServer:
    """A stdio MCP server (newline-delimited JSON-RPC: initialize,
    tools/list, tools/call - assistant_tools.py, tools_relay.py) in its own
    process group. A failure to start or answer is a ToolError."""

    def __init__(self, name: str, spec, env: dict, cwd: str) -> None:
        self.name, self.tools, self._ids = name, [], 0
        spec = spec if isinstance(spec, dict) else {}
        command, args = spec.get("command"), spec.get("args", [])
        if spec.get("type", "stdio") != "stdio" or not isinstance(command, str) \
                or not isinstance(args, list):
            raise ToolError("only a stdio server with a command and its args is supported")
        self.proc = subprocess.Popen([command, *map(str, args)], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env,
                                     cwd=cwd, start_new_session=True)
        _CHILDREN.add(self.proc)
        self._lines: queue.Queue = queue.Queue()
        threading.Thread(target=self._pump, daemon=True).start()
        try:
            client = {"name": "archbot-agent", "version": VERSION}
            self._request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                         "clientInfo": client}, 60)
            self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            listed = self._request("tools/list", {}, 60).get("tools")
        except (ToolError, OSError):
            _kill(self.proc)
            _CHILDREN.discard(self.proc)
            raise
        self.tools = [t for t in listed if isinstance(t, dict) and isinstance(t.get("name"), str)] \
            if isinstance(listed, list) else []

    def _pump(self) -> None:
        for line in self.proc.stdout:
            self._lines.put(line)
        self._lines.put(None)

    def _send(self, message: dict) -> None:
        self.proc.stdin.write(json.dumps(message).encode() + b"\n")
        self.proc.stdin.flush()

    def _request(self, method: str, params: dict, seconds: float) -> dict:
        self._ids += 1
        mid = self._ids
        self._send({"jsonrpc": "2.0", "id": mid, "method": method, "params": params})
        deadline = time.monotonic() + seconds
        while True:
            try:
                line = self._lines.get(timeout=max(deadline - time.monotonic(), 0.01))
            except queue.Empty:
                raise ToolError(f"mcp__{self.name}: no answer to {method} in {seconds:g} s") \
                    from None
            if line is None:
                raise ToolError(f"mcp__{self.name}: the server exited")
            try:
                msg = json.loads(line)
            except (ValueError, RecursionError):  # not JSON, or nested past the parser's depth
                continue
            if not isinstance(msg, dict) or msg.get("id") != mid or "method" in msg:
                continue  # a notification, or a request of the server's
            if msg.get("error") is not None:
                error = msg["error"]
                raise ToolError(str(error.get("message") if isinstance(error, dict) else error))
            return msg["result"] if isinstance(msg.get("result"), dict) else {}

    def call(self, tool: str, args: dict) -> str:
        try:
            result = self._request("tools/call", {"name": tool, "arguments": args}, _MCP_SECONDS)
        except OSError as exc:  # the server is gone
            raise ToolError(f"mcp__{self.name}: {exc}") from None
        content = result.get("content") if isinstance(result.get("content"), list) else []
        text = "\n".join((b.get("text") or "") if b.get("type") == "text" else f"[{b.get('type')}]"
                         for b in content if isinstance(b, dict))
        if result.get("isError"):
            raise ToolError(text or "the tool failed")
        return text


def _mcp_configs(values: list) -> list:
    """(name, spec) of every server the inline --mcp-config values name."""
    out = []
    for value in values:
        try:
            servers = json.loads(value)["mcpServers"]
            if not isinstance(servers, dict):
                raise TypeError
        except (ValueError, KeyError, TypeError):
            raise UsageError('--mcp-config must be inline JSON {"mcpServers": {...}}') from None
        out += list(servers.items())
    return out


def _start_servers(configs: list, policy: Policy, env: dict, cwd: str) -> tuple:
    """The granted servers that started, and every granted one's status for
    the init event; one that fails is left out (its tools are not offered)."""
    servers, status = [], []
    for name, spec in configs:
        if not policy.mcp_allowed(name):
            continue
        try:
            servers.append(McpServer(name, spec, env, cwd))
            status.append({"name": name, "status": "connected"})
        except (ToolError, OSError) as exc:
            _warn(f"MCP server {name} failed: {exc}")
            status.append({"name": name, "status": "failed"})
    return servers, status


_OVERFLOW_RE = re.compile(r"context[_ ]length|context[_ ]window|maximum context|too many tokens"
                          r"|prompt is too long|input is too long|reduce the length", re.IGNORECASE)
_NO_TOOLS_RE = re.compile(
    r"(?:not|n't|that) supports? (?:tools|tool[ _-]?(?:use|calls?|calling)|function[ _-]?calling)"
    r"|(?:tools?|tool[ _-]?(?:use|calls?|calling)|function calling) (?:is |are )?not "
    r"(?:supported|enabled)|enable-auto-tool-choice", re.IGNORECASE)


def _message(text: str) -> str:
    """The provider's error message in a response body, on one line."""
    try:
        body = json.loads(text)
    except (ValueError, RecursionError):
        body = None
    error = body.get("error") if isinstance(body, dict) else None
    message = (error.get("message") if isinstance(error, dict) else error) or text
    return " ".join(str(message).split())[:300]


def _retry_seconds(value) -> float | None:
    """The seconds a Retry-After names; None for none or a date."""
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    return seconds if 0 <= seconds < 1e7 else None


def _retry_epoch(value) -> int | None:
    """The epoch a Retry-After of seconds names; None for none, a past one or
    a date (the pool's own cool-down applies)."""
    seconds = _retry_seconds(value)
    return int(time.time() + seconds) + 1 if seconds else None


def _api_error(status: int | None, text: str, retry_after=None) -> str:
    """The result text of a failed API call: the 429 the account pool cools
    down on (with the reset epoch), a context overflow, a model without tool
    calls, else the status and the provider's message."""
    if status == 429:
        epoch = _retry_epoch(retry_after)
        return f"{RATE_LIMIT}|{epoch}" if epoch else RATE_LIMIT
    message = _message(text)
    if status == 413 or _OVERFLOW_RE.search(text):
        fixed = OVERFLOW
    elif _NO_TOOLS_RE.search(text):
        fixed = NO_TOOLS
    else:
        return f"API Error: {status or 'unexpected response:'} {message}"
    _warn(f"API {status}: {message}")  # the provider's words stay out of the result text
    return fixed


def _complete(url: str, key: str, body: dict) -> dict:
    """One chat completion; a 5xx or connection error is retried twice, a
    429 with a short Retry-After is waited out (_RATE_WAITS times)."""
    data = json.dumps(body).encode()
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json",
               "Accept": "application/json", "User-Agent": f"archbot-agent/{VERSION}"}
    delays, waits = list(_RETRY_DELAYS), _RATE_WAITS
    while True:
        try:
            request = urllib.request.Request(url, data=data, headers=headers, method="POST")
            with urllib.request.urlopen(request, timeout=_HTTP_SECONDS) as resp:
                raw = resp.read().decode("utf-8", "replace").replace(key, "[the API key]")
        except urllib.error.HTTPError as exc:
            retry = exc.headers.get("Retry-After") if exc.headers else None
            # A provider may echo the key in its error; the text ends up in events and logs.
            text = exc.read().decode("utf-8", "replace").replace(key, "[the API key]")
            wait = _retry_seconds(retry) if exc.code == 429 and waits else None
            if wait is not None and wait <= _RATE_WAIT_MAX:
                waits -= 1
                _warn(f"API 429: waiting {wait:g} s")
                time.sleep(wait)
                continue
            if exc.code < 500 or not delays:
                raise ApiError(_api_error(exc.code, text, retry)) from None
            _warn(f"API {exc.code}: retrying in {delays[0]} s")
        except (urllib.error.URLError, http.client.HTTPException, OSError) as exc:
            reason = getattr(exc, "reason", None) or exc
            if not delays:
                raise ApiError(f"API Error: connection failed: {reason}") from None
            _warn(f"API connection failed ({reason}): retrying in {delays[0]} s")
        except ValueError as exc:
            # A request that cannot be built (a bad URL or header value): its
            # text may quote the key or the URL, so only its kind is named.
            raise ApiError(f"API Error: the request could not be sent ({type(exc).__name__}): "
                           "check OPENAI_BASE_URL") from None
        else:
            try:
                reply = json.loads(raw)
            except (ValueError, RecursionError):
                reply = None
            choices = reply.get("choices") if isinstance(reply, dict) else None
            if isinstance(choices, list) and choices:
                return reply
            raise ApiError(_api_error(None, raw))
        time.sleep(delays.pop(0))


def _usage(raw) -> dict:
    """An API call's usage in the stream's terms: cached prompt tokens are
    cache reads, the rest input."""
    raw = raw if isinstance(raw, dict) else {}
    details = raw.get("prompt_tokens_details")
    details = details if isinstance(details, dict) else {}
    prompt, output, cached = (v if type(v) is int and v > 0 else 0 for v in (
        raw.get("prompt_tokens"), raw.get("completion_tokens"), details.get("cached_tokens")))
    return {"input_tokens": max(prompt - cached, 0), "output_tokens": output,
            "cache_read_input_tokens": cached, "cache_creation_input_tokens": 0}


def _calls(raw) -> list:
    """(id, name, arguments or None when not a JSON object) of a reply's tool
    calls; a missing or repeated id is replaced."""
    out, seen = [], set()
    for call in raw if isinstance(raw, list) else []:
        fn = call.get("function") if isinstance(call, dict) else None
        if not isinstance(fn, dict):
            continue
        cid = call.get("id")
        if not isinstance(cid, str) or not cid or cid in seen:
            cid = "call_" + uuid.uuid4().hex[:24]
        seen.add(cid)
        args = fn.get("arguments")
        if isinstance(args, str):
            try:
                args = json.loads(args) if args.strip() else {}
            except (ValueError, RecursionError):
                args = None
        out.append((cid, str(fn.get("name") or ""), args if isinstance(args, dict) else None))
    return out


class Session:
    """A conversation file: <home>/agent-sessions/<id>.jsonl, one chat
    message per line. A new id may not exist yet, a resumed one must."""

    def __init__(self, home: str, sid: str, resume: bool) -> None:
        folder = os.path.join(home, SESSIONS)
        self.path, self.history = os.path.join(folder, sid + ".jsonl"), []
        if not resume:
            if os.path.exists(self.path):
                raise UsageError(f"session {sid} already exists: continue it with --resume")
            os.makedirs(folder, mode=0o700, exist_ok=True)
            return
        try:
            with open(self.path, encoding="utf-8") as f:
                raw = f.read()
        except FileNotFoundError:
            raise UsageError(f"no session {sid} to resume in {folder}") from None
        for line in raw.splitlines():
            try:
                msg = json.loads(line)
            except (ValueError, RecursionError):
                continue  # a line an interrupt cut short
            if isinstance(msg, dict) and msg.get("role") in ("user", "assistant", "tool"):
                self.history.append(msg)
        if raw and not raw.endswith("\n"):
            self._write("\n")

    def _write(self, text: str) -> None:
        fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write(text)

    def append(self, message: dict) -> None:
        self._write(json.dumps(message) + "\n")


def _interrupted_result(cid: str) -> dict:
    return {"role": "tool", "tool_call_id": cid, "content": INTERRUPTED}


def _close_dangling(history: list) -> list:
    """`history` with a synthetic result right after the results of every
    tool call that has none (an interrupt cut it short)."""
    out, open_ids = [], []
    for msg in history:
        if msg.get("role") == "tool" and msg.get("tool_call_id") in open_ids:
            open_ids.remove(msg["tool_call_id"])
        else:
            out += [_interrupted_result(cid) for cid in open_ids]
            open_ids = []
        out.append(msg)
        if msg.get("role") == "assistant":
            open_ids = [c.get("id") for c in msg.get("tool_calls") or [] if isinstance(c, dict)]
    return out + [_interrupted_result(cid) for cid in open_ids]


def _merge_users(history: list) -> list:
    """`history` with each run of user messages joined into one: a prompt an
    interrupt or a failed call left unanswered goes with the next (chat
    templates may require alternating turns)."""
    out = []
    for msg in history:
        last = out[-1] if out else {}
        if msg.get("role") == last.get("role") == "user" \
                and isinstance(msg.get("content"), str) and isinstance(last.get("content"), str):
            out[-1] = {**last, "content": f"{last['content']}\n\n{msg['content']}"}
        else:
            out.append(msg)
    return out


def _system(cwd: str, roots: list, appended: str) -> str:
    others = ", ".join(r for r in roots if r != cwd) or "none"
    base = (f"You are a coding agent running headless: nobody answers questions during the run. "
            f"Your working directory is {cwd}; other directories you may read: {others}. Use the "
            "tools you are given; file paths are absolute or relative to the working directory. "
            "When the work is done, answer with your final message and no tool call.")
    return f"{base}\n\n{appended}" if appended else base


def run(opts: dict, stdin: bytes) -> int:
    cwd = os.path.realpath(os.getcwd())
    roots = []
    for d in [cwd, *opts["--add-dir"]]:
        real = os.path.realpath(d)
        if real == os.sep:
            raise UsageError("refusing / as the working or an added directory")
        if real not in roots:
            roots.append(real)
    key = (os.environ.get("OPENAI_API_KEY") or "").strip()
    if not key:
        raise UsageError("OPENAI_API_KEY is not set")
    if not (key.isascii() and key.isprintable()) or any(c.isspace() for c in key):
        # Never echoed: this text becomes the run's error.
        raise UsageError("OPENAI_API_KEY holds a space or a control character; set it again")
    model = opts.get("--model") or os.environ.get("OPENAI_MODEL")
    if not model:
        raise UsageError("no model: pass --model or set OPENAI_MODEL")
    url = (os.environ.get("OPENAI_BASE_URL") or DEFAULT_BASE_URL).rstrip("/") + "/chat/completions"
    home = (os.environ.get("ARCHBOT_AGENT_HOME") or os.environ.get("CLAUDE_CONFIG_DIR")
            or os.path.expanduser("~/.archbot-agent"))
    policy = Policy(opts["--tools"], opts["--allowedTools"], opts["--disallowedTools"])
    configs = _mcp_configs(opts["--mcp-config"])
    prompt = stdin.decode("utf-8", "replace")
    if not prompt.strip():
        raise UsageError("no prompt on stdin")
    resume = "--resume" in opts
    sid = opts.get("--resume") or opts.get("--session-id") or str(uuid.uuid4())
    session = Session(home, sid, resume)

    # The agent's commands and servers never see this runtime's own settings.
    env = {k: v for k, v in os.environ.items() if not k.startswith("OPENAI_")}
    servers, status = _start_servers(configs, policy, env, cwd)
    tools = Toolbox(policy, Files(cwd, roots), env, servers)
    _emit({"type": "system", "subtype": "init", "session_id": sid, "cwd": cwd, "model": model,
           "tools": list(tools.handlers), "mcp_servers": status,
           "permissionMode": opts.get("--permission-mode", "default")})
    user = {"role": "user", "content": prompt}
    system = _system(cwd, roots, opts.get("--append-system-prompt"))
    history = _close_dangling(session.history)
    # The same prompt again, unanswered (a run repeated on another account
    # after a 429), is asked once.
    if not history or history[-1] != user:
        history.append(user)
        session.append(user)
    messages = [{"role": "system", "content": system}, *_merge_users(history)]
    turns = int(opts.get("--max-turns") or 0)
    return _converse(url, key, model, tools, session, sid, messages, turns)


def _converse(url: str, key: str, model: str, tools: Toolbox, session: Session, sid: str,
              messages: list, max_turns: int) -> int:
    """The tool loop: every reply is an assistant event, every tool result a
    user event; it ends with a reply without tool calls, at the turn cap or
    on an API error, with the result event."""
    started, turns = time.monotonic(), 0
    total = dict.fromkeys(("input_tokens", "output_tokens", "cache_read_input_tokens",
                           "cache_creation_input_tokens"), 0)

    def finish(subtype: str, text: str) -> int:
        failed = subtype != "success"
        # No total_cost_usd: an unknown cost is None downstream, not 0.
        _emit({"type": "result", "subtype": subtype, "is_error": failed, "result": text,
               "session_id": sid, "duration_ms": int((time.monotonic() - started) * 1000),
               "num_turns": turns, "usage": total})
        return 1 if failed else 0

    def turn() -> int | None:
        """One API call and its tool calls; the exit code once the run ends."""
        nonlocal turns
        if max_turns and turns >= max_turns:
            return finish("error_max_turns", f"Reached the maximum number of turns ({max_turns})")
        turns += 1
        body = {"model": model, "messages": messages}
        if tools.schemas:
            body["tools"] = tools.schemas
        try:
            reply = _complete(url, key, body)
        except ApiError as exc:
            return finish("error_during_execution", str(exc))
        choice = reply["choices"][0] if isinstance(reply["choices"][0], dict) else {}
        msg = choice.get("message") if isinstance(choice.get("message"), dict) else {}
        usage = _usage(reply.get("usage"))
        for k in total:
            total[k] += usage[k]
        text = msg.get("content") if isinstance(msg.get("content"), str) else ""
        calls = _calls(msg.get("tool_calls"))
        blocks = []
        thinking = msg.get("reasoning_content") or msg.get("reasoning")
        if isinstance(thinking, str) and thinking:
            blocks.append({"type": "thinking", "thinking": thinking})
        if text:
            blocks.append({"type": "text", "text": text})
        blocks += [{"type": "tool_use", "id": cid, "name": name, "input": args or {}}
                   for cid, name, args in calls]
        _emit({"type": "assistant", "session_id": sid, "message": {
            "id": "msg_" + uuid.uuid4().hex, "type": "message", "role": "assistant",
            "model": reply.get("model") or model, "content": blocks, "usage": usage}})
        stored = {"role": "assistant", "content": text or (None if calls else "")}
        if calls:
            stored["tool_calls"] = [
                {"id": cid, "type": "function",
                 "function": {"name": name, "arguments": json.dumps(args or {})}}
                for cid, name, args in calls]
        session.append(stored)
        messages.append(stored)
        if not calls:
            return finish("success", text)
        for cid, name, args in calls:
            result, failed = tools.run(name, args)
            block = {"type": "tool_result", "tool_use_id": cid, "content": result,
                     "is_error": failed}
            _emit({"type": "user", "session_id": sid,
                   "message": {"role": "user", "content": [block]}})
            answer = {"role": "tool", "tool_call_id": cid, "content": result}
            session.append(answer)
            messages.append(answer)
        return None

    while True:
        try:
            if (done := turn()) is not None:
                return done
        except Exception as exc:  # noqa: BLE001 - a traceback's text may quote the key
            return finish("error_during_execution", f"archbot-agent failed: {_kind(exc)}")


def _kind(exc: BaseException) -> str:
    """An exception named by its type and where it was raised, never by its
    text (it may quote the key)."""
    where = traceback.extract_tb(exc.__traceback__)[-1] if exc.__traceback__ else None
    return type(exc).__name__ + (f" at {os.path.basename(where.filename)}:{where.lineno}"
                                 if where else "")


def _interrupted(signum, frame) -> None:
    """SIGINT / SIGTERM: the running command's and the servers' process
    groups die, then the run ends (exit 130); the session keeps every
    message written so far."""
    for proc in list(_CHILDREN):
        _kill(proc)
    raise KeyboardInterrupt


def main(argv: list | None = None) -> int:
    signal.signal(signal.SIGINT, _interrupted)
    signal.signal(signal.SIGTERM, _interrupted)
    try:
        opts = parse_args(sys.argv[1:] if argv is None else argv)
        if opts.get("--version"):
            print(f"archbot-agent {VERSION} (OpenAI-compatible chat completions)")
            return 0
        return run(opts, sys.stdin.buffer.read())
    except UsageError as exc:
        _warn(str(exc))
        return 2
    except KeyboardInterrupt:
        return 130
    except Exception as exc:  # noqa: BLE001 - a setup failure; its text may quote the key
        _warn(f"failed: {_kind(exc)}")
        return 2
    finally:
        for proc in list(_CHILDREN):
            _kill(proc)


if __name__ == "__main__":
    sys.exit(main())
