"""Whether new agent work may start: the pause switch, the brakes (token ceiling, low
disk), the work caps per repo and for the installation, and the limits view.
"""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path

from .. import limits
from .. import policy as pol
from ..models import utcnow
from .core import EngineCore

# Below this many free bytes on the data or the root disk no new agent work
# starts (`Engine.brakes`): it would fail on the full disk instead.
DISK_BRAKE = 1 << 30


def disk_paths(settings) -> dict[str, Path]:
    """The disks the factory needs room on: its data (database, pool,
    worktrees) and the root — in a container, the host disk under its
    image store, which a deploy's image pull fills."""
    return {"data": Path(settings.db_path).parent, "root": Path("/")}


class CapacityPart(EngineCore):
    """Pause, brakes and work caps."""

    async def paused(self) -> bool:
        return bool(await self.store.get_setting("paused"))

    def _repo_keys(self) -> list[str]:
        return [r.key for r in self.registry.repos]

    def _repo_limits(self) -> dict[str, pol.RepoLimits]:
        """Every project's `[limits.repo.*]`, each for its own repos — the
        work queue spans the projects, so no scope is needed."""
        p, out = self.projects, {}
        for key in p:
            own = {r.key for r in self.registry.for_project(key)}
            out.update({k: v for k, v in p.get(key).active().policy.limits.repo.items() if k in own})
        return out

    async def _caps(self) -> tuple[dict[str, int], dict[str, dict[str, int | None]]]:
        """Effective (global, per-repo) work caps: runtime overrides over the
        instance's and the projects' files (limits.py)."""
        return limits.effective(self.instance.limits, self._repo_limits(),
                                await limits.read_overrides(self.store), self._repo_keys())

    async def global_caps(self) -> dict[str, int]:
        """The effective global caps alone (the instance's file + overrides)."""
        return limits.global_caps(self.instance.limits, await limits.read_overrides(self.store))

    async def _usage(self) -> dict:
        return await limits.usage(self.store, self.events, self._repo_keys(), self.instance.tz)

    async def brakes(self) -> str | None:
        """The global brakes every agent entry point honors: the pause switch,
        the daily token ceiling (the instance's calendar day), a nearly full
        disk (a `disk_low` alert once per shortage) and no agent account
        being available. Returns the reason, or None."""
        if await self.paused():
            return limits.PAUSED
        ceiling = (await self.global_caps())["max_tokens_per_day"]
        if ceiling:
            day, _ = limits.windows(self.instance.tz, utcnow())
            used = await self.events.tokens_since(day)
            if used >= ceiling:
                return f"{limits.TOKEN_CEILING} ({used} ≥ {ceiling})."
        if low := await asyncio.to_thread(self._low_disk):
            disk, mb = low
            if not self._disk_alerted:
                self._disk_alerted = True
                self.spawn(self.installation_alert(
                    "disk_low", lambda m: "💾 " + m.disk_full.format(mb=mb, disk=disk)))
            return (f"The disk is nearly full ({mb} MB free on the {disk} disk); new work waits "
                    "until there is room.")
        self._disk_alerted = False
        return await self.accounts.blocked()

    def _low_disk(self) -> tuple[str, int] | None:
        """The data or root disk below `DISK_BRAKE` free — a run, its
        worktree or its container would fail there — as (its name, the MB
        free), else None."""
        for name, path in disk_paths(self.settings).items():
            try:
                free = shutil.disk_usage(path).free
            except OSError:
                continue
            if free < DISK_BRAKE:
                return name, free // 2**20
        return None

    async def _job_blocked(self, repo_keys: list[str]) -> str | None:
        """Why new work (one job per repository) must wait: the brakes, then
        the agent-PR caps — global and per repository, reservations included."""
        reason = await self.brakes()
        if reason:
            return reason
        glob, repos = await self._caps()
        return limits.job_blocked(glob, repos, await self._usage(), repo_keys)

    async def limits_view(self, project: str | None = None) -> dict:
        """`GET /api/limits` (limits.view): the global caps and every repo's
        — or only `project`'s repos."""
        keys = [r.key for r in (self.registry.repos if project is None
                                else self.registry.for_project(project))]
        use = await self._usage()
        use["repos"] = {k: v for k, v in use["repos"].items() if k in keys}
        return limits.view(self.instance.limits, self._repo_limits(),
                           await limits.read_overrides(self.store), keys, use,
                           self.instance.timezone)
