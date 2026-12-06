"""Verify table: every registered repo's verify commands, run in the sandbox
exactly as a job's verify runs them (verifier.run_verify →
container.container_run_argv: read-only root, tmpfs /tmp, the caps, the
egress proxy, the worktree's own package cache) on a fresh snapshot of the
repo's base branch. Prints the exit code, the seconds and the /tmp the command
left behind (against `sandbox_tmp_size`) per command, then two probes: the
Claude CLI starts on the read-only root, and uv refuses a read-only cache (why
no run gets a read-only view of the shared cache).

Inside the service container (same settings, data dir and
Docker socket as the service), outside the nightly window:

    docker compose exec archbot python /app/deploy/verify_table.py [--shared] [KEY ...]

Default: a cold per-job cache, as a job's verify after its agent has it,
removed afterwards. `--shared`: the shared cache, read-write, as the baseline
on the base commit uses it (warm installs). No flake retry.
"""

from __future__ import annotations

import argparse
import asyncio
import shutil
import tempfile
import time
import uuid
from pathlib import Path

from archbot import github_auth
from archbot.config import get_settings
from archbot.container import container_run_argv, scrubbed_env
from archbot.job_worktrees import WorktreeSandbox, job_cache_dir
from archbot.repos import RepoRegistry
from archbot.verifier import run_verify

# Appended to every command: the tmpfs /tmp in use when it ends (KiB).
TMP_USED = '; rc=$?; echo "tmp_used_kib=$(df -k /tmp | awk \'NR==2{print $3}\')"; exit $rc'


async def _docker(settings, workdir: str, cmd: str, extra: list[str] = ()) -> tuple[int, str]:
    """One sandbox container (`extra` docker flags before the image): rc and
    the last output line."""
    name = f"archbot-test-{uuid.uuid4().hex[:8]}"
    argv = container_run_argv(settings, ["bash", "-lc", cmd], workdir, name)
    i = argv.index(settings.docker_image)
    argv[i:i] = list(extra)
    proc = await asyncio.create_subprocess_exec(
        *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT, env=scrubbed_env(None))
    out, _ = await proc.communicate()
    lines = out.decode(errors="replace").strip().splitlines()
    return proc.returncode, lines[-1] if lines else ""


async def probes(settings) -> None:
    wd = tempfile.mkdtemp(prefix="verify-table-", dir=settings.workspaces_root)
    try:
        rc, last = await _docker(settings, wd, "claude --version")
        print(f"probe  claude --version on the read-only root: rc={rc}  {last}")
        uv = "UV_CACHE_DIR=/probe-cache uv venv -q /tmp/p --python /usr/bin/python3"
        cache = Path(wd) / "uv-cache"
        cache.mkdir()
        rc, last = await _docker(settings, wd, uv, ["-v", f"{cache}:/probe-cache:rw"])
        print(f"probe  uv, writable cache: rc={rc}  {last}")
        rc, last = await _docker(settings, wd, uv, ["-v", f"{cache}:/probe-cache:ro"])
        print(f"probe  uv, same cache read-only: rc={rc}  {last}")
    finally:
        shutil.rmtree(job_cache_dir(wd), ignore_errors=True)
        shutil.rmtree(wd, ignore_errors=True)


async def main(keys: list[str], shared: bool) -> None:
    settings = get_settings()
    github_auth.configure(settings)
    settings.verify_flake_retries = 0
    sandbox = WorktreeSandbox(settings)
    repos = [r for r in RepoRegistry.load(settings).repos
             if r.verify and (not keys or r.key in keys)]
    missing = [r.key for r in repos if not Path(r.local_path).is_dir()]
    if missing:  # not cloned (pool-sync could not reach them): nothing to run
        print(f"skipped, no clone: {', '.join(missing)}")
    repos = [r for r in repos if r.key not in missing]
    print(f"image {settings.docker_image}  read_only={settings.sandbox_read_only}  "
          f"tmp={settings.sandbox_tmp_size or 'default'}  memory={settings.sandbox_memory}  "
          f"cache={'shared' if shared else 'per-job (cold)'}")
    print(f"{'repo':32} {'#':>2} {'rc':>4} {'secs':>7} {'tmp MiB':>8}")
    for repo in repos:
        snap = await sandbox.prepare_snapshot(repo, "verify-table")
        try:
            for n, cmd in enumerate(repo.verify, 1):
                one = repo.model_copy(update={"verify": [cmd + TMP_USED]})
                t0 = time.monotonic()
                (res,) = await run_verify(settings, one, snap, keep_going=True, shared_cache=shared)
                lines = res.tail.splitlines()
                tmp = next((ln.split("=", 1)[1] for ln in lines if ln.startswith("tmp_used_kib=")), "")
                mib = f"{int(tmp) / 1024:.0f}" if tmp.isdigit() else "?"
                print(f"{repo.key:32} {n:>2} {res.rc:>4} {time.monotonic() - t0:>7.1f} {mib:>8}")
                if res.rc:
                    tail = [ln for ln in lines if not ln.startswith("tmp_used_kib=")]
                    print("\n".join(f"    | {ln}" for ln in tail[-8:]))
        finally:
            await sandbox.cleanup(snap)
    await probes(settings)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("keys", nargs="*",
                        help="only these repo keys (default: every repo with verify)")
    parser.add_argument("--shared", action="store_true",
                        help="use the shared cache, as the baseline does")
    args = parser.parse_args()
    asyncio.run(main(args.keys, args.shared))
