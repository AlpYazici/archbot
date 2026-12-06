"""The agent runtimes: the executable that runs an agent, per installation.

Every runtime honours the contract the bot has with the claude CLI
(agent_command: the argv of `AgentCommand.build_command`, stream-json on
stdout, `--session-id` / `--resume`, SIGINT to interrupt); an entry holds only
what differs between them. The installation picks one with
`ARCHBOT_AGENT_RUNTIME` (`config.Settings.runtime`).
"""

from __future__ import annotations

from dataclasses import dataclass

# The account pool's labels (accounts.py), in selection order.
LABELS = ("a1", "a2", "a3")


@dataclass(frozen=True)
class Runtime:
    name: str
    # How texts name its accounts ("all Claude accounts are at their limit").
    title: str
    # The executable inside the sandbox image.
    exe: str
    # Credential kind -> the variable the executable reads it from, in
    # selection order (a label with several kinds set uses the first).
    credentials: dict[str, str]
    # Non-secret variables passed to the container by name; their values
    # come from the settings (config.Settings.runtime_env).
    env: tuple[str, ...]
    # A session's transcript, a glob relative to the runtime home; {sid} is
    # the session id.
    sessions: str
    # The models the Assistant offers.
    models: tuple[str, ...]
    # Runs only in the sandbox container: its commands run in process groups
    # of their own, out of reach of a host-side kill (agent_execution refuses
    # a host run).
    container_only: bool
    # No default model of its own: every run passes --model (the role's,
    # else Settings.agent_model) or is refused.
    model_required: bool

    def label_vars(self, kind: str) -> dict[str, str]:
        """label -> the variable holding that account's credential of `kind`:
        the executable's own name for a1, the same with _2 / _3 for a2 / a3."""
        var = self.credentials[kind]
        return {label: var + (f"_{n}" if n > 1 else "") for n, label in enumerate(LABELS, 1)}

    def model_error(self, model: str | None) -> str | None:
        """Why a person's Assistant model pick is refused (None: fine or
        absent): only the runtime's own list is offered, none = no choice."""
        if model is None or model in self.models:
            return None
        return (f"the {self.name} runtime offers {' | '.join(self.models)}" if self.models
                else f"the {self.name} runtime has no model choice")


# The claude CLI (Claude Code): a subscription OAuth token (`claude
# setup-token`) is preferred over an Anthropic API key.
CLAUDE = Runtime(
    name="claude",
    title="Claude",
    exe="claude",
    credentials={"oauth": "CLAUDE_CODE_OAUTH_TOKEN", "api-key": "ANTHROPIC_API_KEY"},
    env=(),
    sessions="projects/*/{sid}.jsonl",
    models=("fable", "opus", "sonnet"),
    container_only=False,
    model_required=False,
)

# archbot-agent (agent_cli.py) on any OpenAI-compatible chat-completions API:
# its key, base URL (ARCHBOT_OPENAI_BASE_URL) and default model
# (ARCHBOT_OPENAI_MODEL). Experimental. The Assistant offers no model choice.
OPENAI = Runtime(
    name="openai",
    title="OpenAI-compatible",
    exe="archbot-agent",
    credentials={"openai": "OPENAI_API_KEY"},
    env=("OPENAI_BASE_URL", "OPENAI_MODEL"),
    sessions="agent-sessions/{sid}.jsonl",
    models=(),
    container_only=True,
    model_required=True,
)

RUNTIMES = {r.name: r for r in (CLAUDE, OPENAI)}


def get(name: str) -> Runtime:
    """The runtime called `name`; an unknown name is a ValueError naming the
    known ones (a configuration error when settings load)."""
    try:
        return RUNTIMES[name]
    except KeyError:
        raise ValueError(f"unknown agent runtime {name!r}; known: {', '.join(RUNTIMES)}") from None
