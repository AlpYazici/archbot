"""AgentRunner: the engine's face to the agent, one method per role / phase,
the top of the runner's chain of classes on the same `self`:
agent_command.AgentCommand builds a run's command and
agent_execution.AgentExecution runs it and accounts for it.

Each phase builds its command (system prompt, tools, permission mode, effort,
model, turn cap, session) and runs it on the pool's account, in the sandbox
container or on the host.

"Adaptive effort": the `claude` CLI has no `adaptive` value, so this module
picks one of {low, medium, high, xhigh, max} per task based on phase and issue
signals. A fixed `agent_effort` in settings overrides the heuristic.
"""

from __future__ import annotations

from . import project_scope
from .agent_execution import AgentExecution
from .agent_process import RunHandle
from .config import Settings
from .container import FACTORY_MOUNT, KNOWLEDGE_MOUNT, SHOTS_MOUNT
from .models import AgentResult, IssueContext, Phase
from .project_scope import INSTANCE
from .projects import Projects
from .prompts import (
    build_ask_prompt,
    build_explanation_prompt,
    build_fix_prompt,
    build_implement_prompt,
    build_plan_critic_prompt,
    build_plan_prompt,
    build_plan_revise_prompt,
    build_refute_prompt,
    build_replan_prompt,
    build_reply_prompt,
    build_review_prompt,
    build_revise_prompt,
    build_screenshots_prompt,
    build_steer_prompt,
    build_technical_analysis_prompt,
    build_tester_prompt,
    build_tighten_prompt,
)
from .system_prompts import (
    LIVE_TOOLS_NOTE,
    SYSTEM_IMPLEMENT,
    SYSTEM_PLAN_CRITIC,
    SYSTEM_REFUTE,
    SYSTEM_REPLY,
    SYSTEM_REVISE,
    SYSTEM_TESTER,
    system_assistant,
    system_explanation,
    system_plan,
    system_replan,
    system_review_diff,
    system_screenshots,
    system_technical_analysis,
)

VALID_EFFORTS = ("low", "medium", "high", "xhigh", "max")

# Tools allowed per phase. Planning/reply/review are read-only by construction.
_PLAN_TOOLS = "Read,Glob,Grep"
_REPLY_TOOLS = "Read,Glob,Grep"
# The reviewer may open surrounding files to judge consistency — nothing more.
_REVIEW_TOOLS = "Read,Glob,Grep"
# Read-only phases run in a mode that cannot silently grant write tools.
_READONLY_MODE = "dontAsk"
# An ask (a question to a job that is not running) is a small read-only run,
# and a fix turn a mechanical one: both stay under the role's turn cap.
_ASK_TURNS = 20
_FIX_TURNS = 40


_HARD_SIGNALS = (
    "refactor", "migrate", "migration", "architecture", "redesign",
    "concurrency", "race condition", "deadlock", "security", "auth",
)
_TRIVIAL_SIGNALS = ("typo", "readme", "docs", "comment", "rename", "bump version", "changelog")


def choose_effort(settings: Settings, projects: Projects, phase: Phase, issue: IssueContext) -> str:
    """Adaptive effort selection. Honors a fixed override in settings."""
    fixed = (settings.agent_effort or "").lower()
    if fixed in VALID_EFFORTS:
        return fixed

    labels = {lbl.lower() for lbl in issue.labels}
    text = f"{issue.title}\n{issue.description}".lower()
    size = len(issue.description or "")

    if "critical" in labels or "security" in labels \
            or projects.profile.tracker.has_security_label(issue.labels):
        return "xhigh"
    if any(sig in text for sig in _HARD_SIGNALS) or size > 2000:
        return "high"
    if phase == Phase.PLANNING:
        return "medium"
    if any(sig in text for sig in _TRIVIAL_SIGNALS) and size < 300:
        return "low"
    return "medium"


class AgentRunner(AgentExecution):
    # ---------------- phase entry points ----------------

    def _system(self, phase_prompt: str) -> str:
        # Prepend the harness guidance (the agent's "CLAUDE.md", the active
        # revision) to the phase-specific prompt.
        return f"{self.projects.current().active().guidance}\n\n{phase_prompt}"

    async def plan(
        self, issue: IssueContext, workdir: str,
        session_id: str | None = None, agent_home: str | None = None, on_step=None,
        handle: RunHandle | None = None, effort_override: str | None = None,
        tools: str | None = None,
    ) -> AgentResult:
        """`tools`: the run's read-only live tools socket (`_live_tools`)."""
        # A tier's fixed effort (chore=low, hotfix=high) wins over the heuristic.
        effort = effort_override or self._effort("planner", choose_effort(self.settings, self.projects, Phase.PLANNING, issue))
        # Fixed safe mode — never inherit agent_permission_mode, which an
        # operator could set to bypassPermissions and defeat the read-only
        # allow-list.
        prompt = build_plan_prompt(issue)
        cmd, tools_dir = self._planner_command(effort, workdir, session_id, tools)
        return await self._run(cmd, workdir, prompt, agent_home=agent_home, on_step=on_step, handle=handle,
                               role="planner", tools_dir=tools_dir)

    def _planner_command(self, effort: str, workdir: str, session_id: str | None,
                         tools: str | None) -> tuple[list[str], str | None]:
        """The planner's command and its tools dir, the same for the plan and
        the turns that resume it (tighten, revise): one system prompt and one
        tool set per session, so a resume never rewrites its cache."""
        return self._live_tools(self.build_command(
            self._system(system_plan(self.projects.policy.limits, self.projects.profile.language)
                         + (LIVE_TOOLS_NOTE if tools else "")), _PLAN_TOOLS, effort,
            self._add_dir(workdir), _READONLY_MODE, resume_session=session_id, readonly=True,
            role="planner", model=self._model("planner"),
        ), tools)

    async def tighten_plan(
        self, issue: IssueContext, lines: int, workdir: str, session_id: str,
        agent_home: str | None = None, on_step=None, handle: RunHandle | None = None,
        tools: str | None = None,
    ) -> AgentResult:
        """One read-only turn on the planner's session when its plan is over
        the length cap: the same plan, shorter. Mechanical: low effort."""
        cmd, tools_dir = self._planner_command("low", workdir, session_id, tools)
        return await self._run(cmd, workdir, build_tighten_prompt(lines), agent_home=agent_home,
                               on_step=on_step, handle=handle, tools_dir=tools_dir)

    async def critique_plan(
        self, issue: IssueContext, plan_text: str, workdir: str,
        agent_home: str | None = None, on_step=None, handle: RunHandle | None = None,
        tools: str | None = None,
    ) -> AgentResult:
        """The plan critic: the reviewer role in a FRESH session with the
        reviewer's read-only tools (and `tools`, the live ones), medium effort
        and few turns, checks a plan against the task and the code; the
        engine parses its gaps."""
        cmd, tools_dir = self._live_tools(self.build_command(
            self._system(SYSTEM_PLAN_CRITIC + (LIVE_TOOLS_NOTE if tools else "")), _REVIEW_TOOLS,
            "medium", self._add_dir(workdir),
            _READONLY_MODE, resume_session=None, max_turns=15, readonly=True,
            role="reviewer", model=self._model("reviewer"),
        ), tools)
        return await self._run(cmd, workdir, build_plan_critic_prompt(issue, plan_text),
                               agent_home=agent_home, on_step=on_step, handle=handle,
                               tools_dir=tools_dir)

    async def revise_plan(
        self, issue: IssueContext, gaps: list[str], workdir: str, session_id: str,
        agent_home: str | None = None, on_step=None, handle: RunHandle | None = None,
        tools: str | None = None,
    ) -> AgentResult:
        """One read-only turn on the planner's session with the plan critic's
        gaps: the plan again, revised where a gap is right."""
        cmd, tools_dir = self._planner_command(self._effort("planner", "medium"), workdir, session_id, tools)
        return await self._run(cmd, workdir, build_plan_revise_prompt(gaps), agent_home=agent_home,
                               on_step=on_step, handle=handle, role="planner", tools_dir=tools_dir)

    async def implement(
        self, issue: IssueContext, plan_text: str | None, workdir: str,
        session_id: str | None = None, agent_home: str | None = None, on_step=None,
        handle: RunHandle | None = None, effort_override: str | None = None,
        model_override: str | None = None, tests: list[str] | None = None,
    ) -> AgentResult:
        """`tests`: the separate test writer's files in the worktree, named in
        the prompt as read-only."""
        effort = effort_override or self._effort("implementer", choose_effort(self.settings, self.projects, Phase.IMPLEMENTING, issue))
        prompt = build_implement_prompt(issue, plan_text, self.projects.profile.language, tests)
        cmd = self.build_command(
            self._system(SYSTEM_IMPLEMENT),
            self.settings.agent_allowed_tools,
            effort,
            self._add_dir(workdir),
            self.settings.agent_permission_mode,
            disallowed_tools=self.settings.agent_disallowed_tools,
            resume_session=session_id,
            role="implementer", model=self._model("implementer", model_override),
        )
        return await self._run(
            cmd, workdir, prompt, agent_home=agent_home, on_step=on_step, handle=handle,
            require_container=True, role="implementer",
        )

    async def write_tests(
        self, issue: IssueContext, interfaces: str | None, workdir: str,
        agent_home: str | None = None, on_step=None, handle: RunHandle | None = None,
    ) -> AgentResult:
        """The separate test writer: a FRESH session (never the build session)
        with write tools, in the container only, given the issue and the
        plan's interfaces section. The orchestrator, not this prompt, enforces
        that it wrote test files only (engine._test_writer)."""
        effort = self._effort("tester", choose_effort(self.settings, self.projects,
                                                      Phase.IMPLEMENTING, issue))
        cmd = self.build_command(
            self._system(SYSTEM_TESTER),
            self.settings.agent_allowed_tools,
            effort,
            self._add_dir(workdir),
            self.settings.agent_permission_mode,
            disallowed_tools=self.settings.agent_disallowed_tools,
            resume_session=None,
            role="tester", model=self._model("tester"),
        )
        return await self._run(
            cmd, workdir, build_tester_prompt(issue, interfaces), agent_home=agent_home,
            on_step=on_step, handle=handle, require_container=True, role="tester",
        )

    async def screenshots(
        self, issue: IssueContext, plan_text: str | None, changed: list[str], workdir: str,
        shots_dir: str, cache_dir: str, agent_home: str | None = None, on_step=None,
        handle: RunHandle | None = None,
    ) -> AgentResult:
        """The screenshotter: a FRESH session with write tools, in the
        container only, in a scratch snapshot of the change (`workdir`) on
        the job's package cache (`cache_dir`), the job's shots dir mounted
        writable at /shots. The orchestrator, not this prompt, decides which
        of the files there count (engine._screenshots)."""
        cmd = self.build_command(
            self._system(system_screenshots(self.projects.profile.language)),
            self.settings.agent_allowed_tools,
            self._effort("screenshotter", "medium"),
            self._add_dir(workdir),
            self.settings.agent_permission_mode,
            disallowed_tools=self.settings.agent_disallowed_tools,
            resume_session=None,
            role="screenshotter", model=self._model("screenshotter"),
        )
        # Its tools may open the PNGs it took (Read) to check them. A write
        # phase: it never runs on the host, so the path is the container's.
        cmd += ["--add-dir", SHOTS_MOUNT]
        return await self._run(
            cmd, workdir, build_screenshots_prompt(issue, plan_text, changed),
            agent_home=agent_home, on_step=on_step, handle=handle, require_container=True,
            role="screenshotter", cache_dir=cache_dir, shots_dir=shots_dir,
        )

    async def technical_analysis(
        self, issue: IssueContext, workdir: str, *, title: str, headings: list[str],
        tables: list[str], business_text: str | None, related: dict[str, str],
        feedback: list[str] | None = None, session_id: str | None = None,
        agent_home: str | None = None, on_step=None, handle: RunHandle | None = None,
        model_override: str | None = None, tools: str | None = None,
    ) -> AgentResult:
        """The technical analyst: read-only tools on the main repository plus
        the related repositories (`related`: key -> host path of a read-only
        snapshot, mounted at /repos/<key> in a container) and `tools`, the
        live ones. A correction turn resumes the same session with the
        validator's problems."""
        if self.settings.run_agent_in_container:
            shown = {"(this repository)": "/workspace", **{k: f"/repos/{k}" for k in related}}
        else:
            shown = {"(this repository)": workdir, **related}
        cmd = self.build_command(
            self._system(system_technical_analysis(self.projects.profile.language)
                         + (LIVE_TOOLS_NOTE if tools else "")),
            _PLAN_TOOLS, self._effort("technical_analyst", "high"), self._add_dir(workdir),
            _READONLY_MODE, resume_session=session_id, readonly=True,
            role="technical_analyst", model=self._model("technical_analyst", model_override),
        )
        for k, host in related.items():
            cmd += ["--add-dir", f"/repos/{k}" if self.settings.run_agent_in_container else host]
        cmd, tools_dir = self._live_tools(cmd, tools)
        prompt = build_technical_analysis_prompt(
            issue, title, headings, tables, business_text, shown, feedback)
        return await self._run(cmd, workdir, prompt, agent_home=agent_home, on_step=on_step,
                               handle=handle, extra_mounts=related, role="technical_analyst",
                               tools_dir=tools_dir)

    async def analyst(
        self, role: str, system: str, prompt: str, workdir: str, *,
        related: dict[str, str] | None = None, effort: str = "medium",
        agent_home: str | None = None, on_step=None, handle: RunHandle | None = None,
        knowledge: bool = True, tools: str | None = None,
    ) -> AgentResult:
        """A read-only analyst run for the intelligence loops (scanner, deep
        analyst, insight, the repo mapper, the Slack role, the night
        overseer): fresh session, read-only tools, the role's model and turn
        cap; optional repositories mounted read-only at /repos/<key>;
        `knowledge=False` keeps the knowledge folder out (the mapper
        describes the code alone); `tools`: the live read-only tools socket."""
        related = related or {}
        cmd = self.build_command(
            self._system(system + (LIVE_TOOLS_NOTE if tools else "")), _PLAN_TOOLS,
            self._effort(role, effort), self._add_dir(workdir),
            _READONLY_MODE, resume_session=None, readonly=True, role=role, model=self._model(role),
            knowledge=knowledge,
        )
        for k, host in related.items():
            cmd += ["--add-dir", f"/repos/{k}" if self.settings.run_agent_in_container else host]
        cmd, tools_dir = self._live_tools(cmd, tools)
        return await self._run(cmd, workdir, prompt, agent_home=agent_home, on_step=on_step,
                               handle=handle, extra_mounts=related, role=role, tools_dir=tools_dir)

    async def assistant(
        self, prompt: str, workdir: str, *, repos: dict[str, str], session_id: str | None = None,
        agent_home: str | None = None, handle: RunHandle | None = None, model: str | None = None,
        tools: str | None = None,
    ) -> AgentResult:
        """The Assistant (assistant.py): read-only tools in the dontAsk mode,
        the role's model (unless the person picked `model`), effort and turn
        cap, on its thread's session (`session_id`
        resumed, else a new one). It reads the
        knowledge folder, its private factory folder (`assistant_dir`, at
        /factory in a container — no other role is given it) and the
        repository clones (`repos`: key -> host path, at /repos/<key>), all
        read-only; on the host it names the absolute paths. `tools`: the
        run's tools socket (assistant_tools.ToolServer) — its live Jira /
        Confluence tools and issue proposals, as the `archbot` MCP server (the
        relay, allowed as `mcp__archbot`). It works in the
        instance's file set: its guidance and role, the knowledge folder's
        root with every project's."""
        with project_scope.scope(INSTANCE):
            container = self.settings.run_agent_in_container
            mode = self._knowledge_mode("assistant")
            kdir = self._knowledge_dir() if mode != "off" else None
            knowledge = (KNOWLEDGE_MOUNT if container else kdir) if kdir else None
            index = self._knowledge_index() if knowledge and mode == "index" else None
            factory = FACTORY_MOUNT if container else self._factory_dir()
            shown = {k: f"/repos/{k}" if container else host for k, host in repos.items()}
            cmd = self.build_command(
                self._system(system_assistant(knowledge, factory, shown, index, tools=bool(tools))), _PLAN_TOOLS,
                self._effort("assistant", "medium"), self._add_dir(workdir), _READONLY_MODE,
                resume_session=session_id, readonly=True,
                role="assistant", model=self._model("assistant", model), knowledge=False,
            )
            for path in (knowledge, factory, *shown.values()):
                if path:
                    cmd += ["--add-dir", path]
            cmd, tools_dir = self._live_tools(cmd, tools)
            return await self._run(cmd, workdir, prompt, agent_home=agent_home, handle=handle,
                                   extra_mounts=repos, role="assistant", tools_dir=tools_dir)

    async def reply(
        self, issue: IssueContext, comment_body: str | None, workdir: str,
        session_id: str | None = None, agent_home: str | None = None, on_step=None,
        handle: RunHandle | None = None,
    ) -> AgentResult:
        effort = self._effort("planner", choose_effort(self.settings, self.projects,
                                                       Phase.PLANNING, issue))
        prompt = build_reply_prompt(issue, comment_body)
        cmd = self.build_command(
            self._system(SYSTEM_REPLY), _REPLY_TOOLS, effort,
            self._add_dir(workdir), _READONLY_MODE, resume_session=session_id, readonly=True,
            role="planner", model=self._model("planner"),
        )
        return await self._run(cmd, workdir, prompt, agent_home=agent_home, on_step=on_step, handle=handle,
                               role="planner")

    async def ask(
        self, issue: IssueContext, question: str, workdir: str, session_id: str,
        agent_home: str | None = None, handle: RunHandle | None = None,
    ) -> AgentResult:
        """Ask mode: a human's question to a job that is not running. Resumes
        its build session with the plan phase's read-only tools and mode, the
        planner's model and effort, and a bounded number of turns — the
        answer changes nothing."""
        effort = self._effort("planner", choose_effort(self.settings, self.projects,
                                                       Phase.PLANNING, issue))
        cmd = self.build_command(
            self._system(SYSTEM_REPLY), _REPLY_TOOLS, effort, self._add_dir(workdir), _READONLY_MODE,
            resume_session=session_id, max_turns=_ASK_TURNS, readonly=True, role="planner", model=self._model("planner"),
        )
        prompt = build_ask_prompt(question, self.projects.profile.language)
        return await self._run(cmd, workdir, prompt, agent_home=agent_home, handle=handle, role="planner")

    async def replan(
        self, issue: IssueContext, comment_body: str | None, workdir: str,
        session_id: str | None = None, agent_home: str | None = None, on_step=None,
        handle: RunHandle | None = None, effort_override: str | None = None,
    ) -> AgentResult:
        """Read-only turn on the BUILD session while the plan awaits approval:
        fold the user's gate comment into an updated plan, or answer it."""
        effort = effort_override or self._effort("planner", choose_effort(self.settings, self.projects, Phase.PLANNING, issue))
        prompt = build_replan_prompt(issue, comment_body)
        cmd = self.build_command(
            self._system(system_replan(self.projects.profile.language)),
            _PLAN_TOOLS, effort, self._add_dir(workdir), _READONLY_MODE,
            resume_session=session_id, readonly=True, role="planner", model=self._model("planner"),
        )
        return await self._run(cmd, workdir, prompt, agent_home=agent_home, on_step=on_step, handle=handle,
                               role="planner")

    async def revise(
        self, issue: IssueContext, comment_body: str | None, workdir: str,
        session_id: str | None = None, agent_home: str | None = None, on_step=None,
        handle: RunHandle | None = None, effort_override: str | None = None,
    ) -> AgentResult:
        """Write-capable pass to apply review feedback to the open PR's branch."""
        effort = effort_override or self._effort("implementer", choose_effort(self.settings, self.projects, Phase.IMPLEMENTING, issue))
        prompt = build_revise_prompt(issue, comment_body, self.projects.profile.language)
        cmd = self.build_command(
            self._system(SYSTEM_REVISE),
            self.settings.agent_allowed_tools,
            effort,
            self._add_dir(workdir),
            self.settings.agent_permission_mode,
            disallowed_tools=self.settings.agent_disallowed_tools,
            resume_session=session_id,
            role="implementer", model=self._model("implementer"),
        )
        return await self._run(
            cmd, workdir, prompt, agent_home=agent_home, on_step=on_step, handle=handle,
            require_container=True, role="implementer",
        )

    async def fix(
        self, issue: IssueContext, failures_text: str, workdir: str,
        session_id: str | None = None, agent_home: str | None = None, on_step=None,
        handle: RunHandle | None = None, model_override: str | None = None,
    ) -> AgentResult:
        """Write-capable turn that fixes verification failures the ORCHESTRATOR
        observed (verifier exit codes — never the agent's claim). Resumes the
        build session; mechanical by design: fixed low effort, bounded turns."""
        prompt = build_fix_prompt(failures_text, self.projects.profile.language)
        cmd = self.build_command(
            self._system(SYSTEM_IMPLEMENT),
            self.settings.agent_allowed_tools,
            "low",
            self._add_dir(workdir),
            self.settings.agent_permission_mode,
            disallowed_tools=self.settings.agent_disallowed_tools,
            resume_session=session_id,
            max_turns=_FIX_TURNS,
            role="implementer", model=self._model("implementer", model_override),
        )
        return await self._run(
            cmd, workdir, prompt, agent_home=agent_home, on_step=on_step, handle=handle,
            require_container=True, role="implementer",
        )

    async def review_diff(
        self, issue: IssueContext, plan_text: str | None, diff_text: str, workdir: str,
        agent_home: str | None = None, on_step=None, handle: RunHandle | None = None,
        effort_override: str | None = None, integrity: str | None = None,
        tools: str | None = None, model_override: str | None = None,
        previous: str | None = None, guidance_ref: str | None = None,
        closed: list[str] | None = None,
    ) -> AgentResult:
        """Independent review of the orchestrator-computed diff (and its
        test-integrity report, `integrity`; `tools`: the live read-only
        tools; `previous` / `closed`: the bot's earlier findings on a
        person's PR and those its author's explanation closed;
        `guidance_ref`: the PR's base, where its conventions are read). Runs in a
        FRESH session (never the build session — independent eyes, no builder
        bias) with read-only tools and high effort by default (the engine
        raises it to xhigh for the profile's high-priority/security-labeled issues); the
        verdict is parsed by the engine, never trusted as a claim of the diff's
        quality."""
        prompt = build_review_prompt(issue, plan_text, diff_text, integrity, previous, closed)
        cmd, tools_dir = self._live_tools(self.build_command(
            self._system(system_review_diff(self.projects.profile.language)
                         + (LIVE_TOOLS_NOTE if tools else "")),
            _REVIEW_TOOLS,
            effort_override or self._effort("reviewer", "high"),
            self._add_dir(workdir),
            _READONLY_MODE,
            resume_session=None,
            readonly=True,
            role="reviewer", model=self._model("reviewer", model_override),
        ), tools)
        return await self._run(cmd, workdir, prompt, agent_home=agent_home, on_step=on_step, handle=handle,
                               role="reviewer", tools_dir=tools_dir, guidance_ref=guidance_ref)

    async def refute_finding(
        self, issue: IssueContext, finding: str, diff_text: str, workdir: str,
        agent_home: str | None = None, on_step=None, handle: RunHandle | None = None,
        guidance_ref: str | None = None,
    ) -> AgentResult:
        """The refute check of ONE high review finding (`_second_check`).
        `guidance_ref`: as for `review_diff`."""
        return await self._second_check(SYSTEM_REFUTE, build_refute_prompt(issue, finding, diff_text),
                                        workdir, agent_home, on_step, handle, guidance_ref)

    async def check_explanation(
        self, issue: IssueContext, finding: str, explanation: str, diff_text: str, workdir: str,
        agent_home: str | None = None, on_step=None, handle: RunHandle | None = None,
        guidance_ref: str | None = None,
    ) -> AgentResult:
        """The check of a PR author's explanation of ONE finding of the
        factory review (`_second_check`), its reason in the profile's
        language."""
        return await self._second_check(
            system_explanation(self.projects.profile.language),
            build_explanation_prompt(issue, finding, explanation, diff_text),
            workdir, agent_home, on_step, handle, guidance_ref)

    async def _second_check(
        self, system: str, prompt: str, workdir: str, agent_home: str | None, on_step,
        handle: RunHandle | None, guidance_ref: str | None,
    ) -> AgentResult:
        """A second check of one finding: the reviewer role in a FRESH
        session with the reviewer's read-only tools, low effort and few
        turns; the verdict is parsed by the engine."""
        cmd = self.build_command(
            self._system(system), _REVIEW_TOOLS, "low", self._add_dir(workdir),
            _READONLY_MODE, resume_session=None, max_turns=10, readonly=True,
            role="reviewer", model=self._model("reviewer"),
        )
        return await self._run(cmd, workdir, prompt, agent_home=agent_home, on_step=on_step,
                               handle=handle, guidance_ref=guidance_ref)

    async def steer(
        self, issue: IssueContext, phase: Phase, comments: list[str], workdir: str,
        session_id: str | None, agent_home: str | None = None, on_step=None,
        handle: RunHandle | None = None, origin: str = "jira",
    ) -> AgentResult:
        """Resume an interrupted run's session with the user's mid-run comment(s):
        answer them, then continue the original task. Tooling MUST match the
        phase being resumed — a plan-phase steer stays strictly read-only.
        `origin` (jira | dashboard | cli) tells the agent where its answer goes."""
        effort = choose_effort(self.settings, self.projects, phase, issue)
        prompt = build_steer_prompt(comments, self.projects.profile.language, origin)
        if phase == Phase.PLANNING:
            cmd = self.build_command(
                self._system(system_plan(self.projects.policy.limits, self.projects.profile.language)), _PLAN_TOOLS, effort,
                self._add_dir(workdir), _READONLY_MODE, resume_session=session_id, readonly=True,
                role="planner", model=self._model("planner"),
            )
            return await self._run(
                cmd, workdir, prompt, agent_home=agent_home, on_step=on_step, handle=handle,
                role="planner",
            )
        cmd = self.build_command(
            self._system(SYSTEM_IMPLEMENT),
            self.settings.agent_allowed_tools,
            effort,
            self._add_dir(workdir),
            self.settings.agent_permission_mode,
            disallowed_tools=self.settings.agent_disallowed_tools,
            resume_session=session_id,
            role="implementer", model=self._model("implementer"),
        )
        return await self._run(
            cmd, workdir, prompt, agent_home=agent_home, on_step=on_step, handle=handle,
            require_container=True, role="implementer",
        )
