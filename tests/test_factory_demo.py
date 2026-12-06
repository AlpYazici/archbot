"""The whole factory end to end, offline (`archbot simulate --factory`):
every loop leaves its event, and the sub-task reaches a draft PR with the
implementer's criterion-named tests and a per-criterion verdict."""

from archbot.factory_demo import run_factory_demo


async def test_factory_end_to_end(tmp_path):
    r = await run_factory_demo(tmp_path)
    kinds = [e["kind"] for e in r["events"]]
    for k in ("archbot.gate_closed", "archbot.analysis.technical",
              "archbot.pr_opened", "archbot.pr_review", "archbot.ci_fix",
              "archbot.merge_proposed"):
        assert k in kinds, k
    assert kinds.index("archbot.analysis.technical") < kinds.index("archbot.pr_opened")
    job = r["job"]
    assert job.pr_url and job.criteria_verdict == "pass"
    assert len(job.criteria_covered) == len(job.criteria_ids) == 2
    assert "Failure classes" in r["observer"] and "| 2 | First-attempt verify pass" in r["metrics"]
    # every step of the job is in its conversation, the dashboard ask too
    seen = {(m["role"], m["kind"], m["data"].get("phase")) for m in r["conversation"]}
    for step in (("agent", "text", "technical_analysis"), ("agent", "thinking", "planning"),
                 ("agent", "tool_use", "implementing"), ("tool", "tool_result", "implementing"),
                 ("agent", "text", "review"), ("human", "text", None), ("human", "ask", None),
                 ("agent", "answer", "ask")):
        assert step in seen, step
    assert any(s.startswith("asked from the dashboard") and "0 Jira comment(s)" in s
               for s in r["steps"])
    # after the PR the worktree is gone: the pushed branch answers, then goes again
    assert ("asked from the CLI after the PR → answered from the pushed branch "
            "(worktree removed again: True)") in r["steps"]
