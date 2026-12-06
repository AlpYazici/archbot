"""Deploy verification: after a successful deploy the repo's smoke commands run and the
result is reported on the issue.
"""

from __future__ import annotations

import asyncio
import logging

from .. import project_scope
from ..config import RepoConfig
from ..container import scrubbed_env
from ..github import repo_slug
from ..models import DeployEvent
from .tracker_io import TrackerPart

log = logging.getLogger(__name__)


class DeployPart(TrackerPart):
    """The deploy event and its smoke check."""

    async def handle_deploy(self, event: DeployEvent) -> None:
        """After a successful deploy: run the repo's smoke commands on the
        host against the deployed URL (scrubbed env + DEPLOY_*), record the
        verdict, and tell the shipped issues — in the repo's project."""
        repo = next((r for r in self.registry.repos
                     if event.repo in (r.key, repo_slug(r.remote))), None)
        if repo is None or not repo.smoke:
            return
        with project_scope.scope(repo.project):
            await self._smoke(event, repo)

    async def _smoke(self, event: DeployEvent, repo: RepoConfig) -> None:
        env = {**scrubbed_env(None), "DEPLOY_URL": event.url or "", "DEPLOY_ENV": event.environment,
               "DEPLOY_SHA": event.sha or ""}
        failed: list[str] = []
        for cmd in repo.smoke:
            proc = await asyncio.create_subprocess_shell(
                cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, env=env,
            )
            try:
                out, _ = await asyncio.wait_for(proc.communicate(), timeout=self.settings.verify_cmd_timeout_seconds)
            except TimeoutError:
                proc.kill()
                failed.append(f"`{cmd}`: timeout")
                continue
            if proc.returncode:
                failed.append(f"`{cmd}` (rc {proc.returncode}): {out.decode(errors='replace')[-500:]}")
        ok = not failed
        await self.record(self.events.record_event(
            "archbot", "deploy.verified" if ok else "deploy.smoke_failed", origin="agent",
            repo=repo.key, payload={"environment": event.environment, "sha": event.sha,
                                    "failed": failed, "delivery": event.delivery_id},
        ))
        m = self.profile.messages
        msg = (f"✅ {m.deploy_ok.format(environment=event.environment)}"
               if ok else f"❌ {m.deploy_failed.format(environment=event.environment)}\n"
               + "\n".join(f"- {f}" for f in failed))
        if not ok:
            alert = m.smoke_alert.format(repo=repo.key, environment=event.environment,
                                         sha=(event.sha or "")[:7])
            await self.slack.alert("smoke_failed", f"❌ {alert}\n" + "\n".join(f"• {f}" for f in failed))
        for key in event.issues:
            try:
                async with self.tracker_factory() as tr:
                    issue = await tr.get_issue(key)
                await self.comment(issue.id, msg)
            except Exception as exc:  # noqa: BLE001
                log.warning("deploy comment on %s failed: %s", key, exc)
