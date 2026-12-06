# The factory pipeline

End-to-end flow of the software factory around archbot. Every box that
decides something is code; every box that produces something is an agent in
a sandbox; every arrow leaves a row in the event store. The letters in
parentheses name the factory's packages: E event store, P policy, W work
package, R mandatory reviewer, S PR shepherd, O night observer, M metrics
(see [ARCHITECTURE.md](ARCHITECTURE.md)).

## 1. From an idea to a merged PR

Switches (as in `examples/acme`): in `policy.toml` gate 0, the technical analyst, the
plan critic and the test writer (`[flow]`), the diff caps, the risk classes by
path and by content (`[[risk.high_content]]`) and the forbidden paths
(`[limits]`, `[risk]`, `[implementer]`); the global work caps, the accounts
and the nightly agent steps are the instance's (`instance.toml` `[limits]`,
`[accounts]`, `[schedule] agents`), the screenshots of a UI change the
profile's (`[pr] screenshots`); chore and hotfix tiers skip the approval gate unless the
plan names a high-risk path or asks a question, and the hotfix tier skips
admission. A sub-task no component places gets its repo picked by the bot
(the repo keys its text names, else a read-only repo picker over the clones
and the repo maps); its plan says which repo and why and always waits at the
gate — nothing picked, it asks for a component. Each agent role has its own
model, escalation model and harness (`agents.toml` in the harness, `[agents.<role>]`); each run picks an account of the agent runtime from the
pool (`CLAUDE_CODE_OAUTH_TOKEN` or `ANTHROPIC_API_KEY`, `_2`, `_3`; `OPENAI_API_KEY`, `_2`, `_3` on
the experimental `openai` runtime, whose runs use `archbot-agent` in place of `claude`).

```mermaid
flowchart TD
    %% ---------- sensing ----------
    subgraph S["Sensing (E)"]
        JW["Jira poll (poller)<br/>webhook optional, HMAC"]
        GW["GitHub poll (poller)<br/>webhook optional, HMAC + delivery id"]
        CI["CI / deploy events"]
        ES[("Event store<br/>archbot.db")]
        JW --> ES
        GW --> ES
        CI --> ES
    end

    %% ---------- work production ----------
    subgraph WP["Work production — people"]
        BA(["Business analysis (human, Confluence)"])
        H2(["DRI creates sub-tasks, assigns the bot"])
        BA --> H2
    end

    subgraph CP["Code production — one job per sub-task × repo"]
        A0["Sub-task assigned to bot"]
        POL{"Admission (P)<br/>pause · daily token ceiling · pool account free<br/>agent-PR caps (global + per repo, reservations)"}
        QUE["QUEUED<br/>reason shown · FIFO · starts by itself<br/>when capacity returns"]
        WPK["Work package compiler (W)<br/>repo CLAUDE.md + harness rules<br/>sub-task + parent + BA/TA pages<br/>recent merged PRs · recent failures<br/>latest deploy · open incidents<br/>related work: siblings · open PRs + files · findings · Slack"]
        POOL[("Repo pool<br/>local clones")]
        WT["git worktree from latest base<br/>+ harness injected as .claude/"]
        PLAN["PLAN agent<br/>new session, read-only sandbox<br/>high-risk plans: plan critic<br/>(fresh session) → one revision"]
        GATE{"Approval gate<br/>tier + risk of paths named in the plan"}
        H3(["Human: approve / feedback → re-plan"])
        TW["TEST WRITER (high-risk plans)<br/>fresh session · part of its tests<br/>held back from the implementer"]
        IMP["IMPLEMENTER agent<br/>planning session · focused tests<br/>when the repo has a test suite<br/>may answer &lt;blocked&gt; instead"]
        VER{"VERIFY (code)<br/>repo verify commands in Docker<br/>base-commit baseline · one flake retry<br/>held-back tests · test-integrity stamp"}
        FIX["fix turn<br/>same session · ≤ 3 verify rounds"]
        REV["REVIEWER agent<br/>fresh session · 3 lenses<br/>+ verdict per acceptance criterion<br/>refute pass on its own high findings"]
        RFIX["review fix turn + re-verify"]
        SHOT["SCREENSHOTTER (UI change, [pr] screenshots)<br/>fresh session · scratch snapshot<br/>PNGs to the sub-task · never a gate"]
        PG{"Policy gate (P)<br/>forbidden paths · diff ≤ max_diff_lines / max_files<br/>(default 400 / 15; a project sets its own)<br/>risk class from touched paths<br/>+ added lines ([[risk.high_content]])"}
        PARK["High risk, plan not human-approved:<br/>parked at the gate, not pushed"]
        PR["Draft PR<br/>arch-bot/… branch only"]
        WL["worklog + Review transition"]
        A0 --> POL
        POL -- blocked --> QUE
        QUE -. "capacity returns" .-> G0
        POL -- ok --> G0{"Gate 0 (code)<br/>business analysis: criteria,<br/>no open question"}
        G0 -- missing --> STOP0["Comment: not starting, problems listed,<br/>parent's reporter mentioned;<br/>next human comment re-checks"]
        G0 -- ok --> TAQ{"Technical analysis exists?"}
        TAQ -- no --> TAA["TECHNICAL ANALYST<br/>own session; main + related repos (read-only)<br/>validated in code → Confluence"]
        TAQ -- yes --> WPK
        TAA --> WPK
        WPK --> WT
        POOL --> WT
        WT --> PLAN --> GATE
        PLAN -. "questions block" .-> RQ(["Parent's reporter answers<br/>(mentioned in the plan comment)"])
        RQ --> H3
        GATE -- needs approval --> H3 --> GATE
        GATE -- approved --> TW --> IMP --> VER
        IMP -. "&lt;blocked&gt;" .-> H3
        VER -- red --> FIX --> VER
        VER -- red after cap --> FAIL1["Job fails, no PR"]
        VER -- green --> REV
        REV -- "FIX / criterion not met" --> RFIX --> REV
        REV -- OK / unresolved findings --> SHOT --> PG
        PG -- violation --> FAIL1
        PG -- needs approval --> PARK --> H3
        PG -- ok --> PR --> WL
    end

    %% ---------- delivery ----------
    subgraph DL["Delivery"]
        RQU["Review queue<br/>one at a time · per-day / week caps"]
        RG{"Review rules (code, policy [review])<br/>base filter · sync PR skipped<br/>size · important paths"}
        MR["Mandatory reviewer (R)<br/>every PR incl. human + Cursor, every push<br/>security score · criteria table<br/>clean → APPROVE · else COMMENT"]
        HR(["Human: the repo's reviewer is requested<br/>one note with the reasons"])
        EX["Author's explanation of a finding<br/>one fresh read-only check<br/>accepted → closed · security → a person"]
        SH["pr-shepherd (S)<br/>red CI → fix in same session<br/>review comments → revise<br/>green + criteria met → merge proposal"]
        H4(["Human: module owner reviews + merges"])
        DV["deploy-verification<br/>smoke commands on deploy notification"]
        PR --> SH
        GW --> RQU --> RG
        RG -- "size / important" --> HR
        RG -- ok --> MR
        MR -- "security score ≥ threshold / failed run" --> HR
        MR -- "author answers a finding" --> EX
        EX -- "all closed → APPROVE" --> H4
        EX -- security --> HR
        MR --> H4
        HR --> H4
        SH --> H4
        H4 --> DV
    end

    %% ---------- learning ----------
    subgraph LN["Learning (O, M)"]
        MET["Metrics (M)<br/>factory + field metrics by origin × risk × size × tier"]
        OBS["Night observer (O, code only)<br/>failure classes → learnings,<br/>work candidates, report"]
        INS["Insight loops<br/>nightly scan · deep dive · weekly insights"]
        INB(["Human: suggestion inbox<br/>accept → issue / page · dismiss"])
        SLK["Slack<br/>alerts · threads · digest"]
        H5(["Human: applies a drafted rule<br/>(after a regression replay) as a harness revision"])
        ES --> MET
        ES --> OBS --> H5
        ES --> INS --> INB
        ES --> SLK
    end

    H2 --> A0
    DV --> ES
    H5 -. "harness revision" .-> WPK
```

## 2. Where things run

```mermaid
flowchart LR
    subgraph HOST["Docker host (data dir ARCHBOT_DATA)"]
        API["archbot container<br/>FastAPI · queue · engine · dashboard"]
        SCH["scheduler container<br/>nightly routine"]
        DB[("archbot.db<br/>jobs · settings · repos · events<br/>instance + project file sets")]
        POOL[("Repo pool<br/>pool/&lt;repo&gt;")]
        WTS[("Worktrees<br/>workspaces/&lt;repo&gt;/&lt;branch&gt;")]
        GIT["host git / gh<br/>(only place with the GitHub App token)"]
        API --> DB
        SCH --> DB
        API --> GIT
        GIT --> POOL --> WTS
        DB -- "active harness revision → .claude/" --> WTS
    end
    subgraph SBX["Docker sandbox (per run, internal network)"]
        CL["claude -p (or archbot-agent)<br/>scrubbed env: only the one agent credential"]
        VC["verify commands<br/>npm / uv / pytest"]
        CACHE[("/sandbox-cache: the job's own<br/>(the shared one: baseline verify only)<br/>npm · pip · uv")]
    end
    EGR["egress container<br/>allow-list proxy"]
    CL -- "only way out" --> EGR
    VC --> EGR
    WTS -- "mounted as /workspace" --> CL
    WTS -- "mounted as /workspace" --> VC
    CACHE --- CL
    CACHE --- VC
    API -- "docker run (socket)" --> CL
    API -- "docker run (socket)" --> VC
    JIRA["Jira / Confluence"] <--> API
    GH["GitHub"] <--> GIT
    SL["Slack"] <--> API
    ACC["Agent runtime accounts a1 · a2 · a3<br/>one credential per run"] -.-> CL
```

## 3. One job, step by step

```mermaid
sequenceDiagram
    autonumber
    participant J as Jira
    participant E as Engine (code)
    participant P as Policy (code)
    participant W as Work package (code)
    participant S as Sandbox agent
    participant V as Verifier (code)
    participant R as Reviewer (fresh)
    participant G as GitHub
    participant DB as Event store

    J->>E: sub-task assigned to bot (polled)
    E->>DB: event: tracker.assigned
    E->>P: may start? (pause, tokens, account, PR caps)
    P-->>E: ok (else job QUEUED, starts when capacity returns)
    E->>E: gate 0 (business analysis) · technical analysis (written if missing, own session)
    E->>W: compile package (pages, criteria, recent PRs)
    W-->>E: prompt blocks + manifest
    E->>DB: run.context = manifest
    E->>S: PLAN (new session, read-only)
    S-->>E: plan
    E->>S: high-risk plan: plan critic (fresh, read-only) → gaps → one revision
    E->>J: plan comment (questions mention the reporter), wait for approval
    J->>E: "go"
    E->>S: high-risk plan: TEST WRITER (fresh) → tests, a share held back
    E->>S: IMPLEMENT (focused tests if the repo has a suite)
    J-->>E: comment while a run is live → interrupt, same session resumes
    E->>V: verify commands (+ the held-back tests)
    V-->>E: red → fix turn → green
    E->>R: review diff (3 lenses)
    R-->>E: OK / findings + verdict per criterion
    E->>R: refute check per own high finding (fresh, low effort)
    E->>S: UI change: SCREENSHOTTER in a scratch snapshot → PNGs
    E->>P: forbidden paths, diff size, risk class (paths + added lines)
    E->>G: push arch-bot/… + draft PR
    E->>J: screenshots (replacing earlier ones) · worklog + Review transition
    E->>DB: run + job_outcome rows
```
