"""Which agent role runs each phase, and the roles with an agent home of their own.
"""

from __future__ import annotations

# The roles with an agent home of their own next to the job's (`agent_home`).
ROLE_HOMES = {"tester": ".tester", "reviewer": ".reviewer", "screenshotter": ".shots"}


# Which agent role (harness `[agents.<role>]`) runs each phase (model, effort
# and harness).
PHASE_ROLES = {
    "planning": "planner", "replan": "planner", "reply": "planner", "ask": "planner",
    "technical_analysis": "technical_analyst", "tester": "tester",
    "implementing": "implementer", "fix": "implementer", "revise": "implementer",
    "review": "reviewer", "plan_critic": "reviewer", "screenshots": "screenshotter",
    "scan": "scanner", "deep_analysis": "deep_analyst", "insight": "insight",
    "rule_draft": "insight",
    "repo_map": "mapper",
}
