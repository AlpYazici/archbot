"""`python -m archbot.cli` (Dockerfile CMD, compose `scheduler`, deploy/run.sh, ci.yml, and the
scheduler's one-subprocess-per-step): runs the typer app.
"""

from __future__ import annotations

from . import app

if __name__ == "__main__":
    app()
