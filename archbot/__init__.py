"""archbot — self-hosted Jira -> Claude Code agent.

Runs Claude Code headlessly on a Claude subscription or an API key, or
experimentally any OpenAI-compatible model through archbot-agent, in an
isolated sandbox, triggered by Jira sub-tasks. Always branches from the latest base
branch, never touches protected branches, opens draft PRs, and links them back
to Jira. Two-phase: plan -> human approval -> implement. Conversational
steering via @mentions in Jira comments.
"""

__version__ = "0.1.0"
