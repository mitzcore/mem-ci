"""Paired Before vs After A/B git-worktree benchmark engine for mem-ci."""

from __future__ import annotations

from pathlib import Path

from memci.apply import apply_to_file
from memci.db import MemDB
from memci.dream import create_worktree, remove_worktree
from memci.models import BenchResult, Skill, stable_id, utc_now_iso
from memci.runner import get_runner


def run_ab_benchmark(
    db: MemDB,
    repo_path: Path,
    task_prompt: str,
    verify_cmd: str,
    skills: list[Skill],
    runner_name: str = "auto",
    target_file: str = "CLAUDE.md",
    timeout_sec: int = 240,
    strip_existing_memory: bool = True,
) -> BenchResult:
    """Run a paired Control (cold) vs Treatment (with verified skills) benchmark.

    Creates two clean detached git worktrees from HEAD, runs the exact same task_prompt
    and verify_cmd in both, cleans up both worktrees unconditionally, persists the
    BenchResult via `db.save_bench`, and returns it.
    """
    repo_root = Path(repo_path).resolve()
    runner = get_runner(runner_name)

    control_wt: Path | None = None
    treatment_wt: Path | None = None

    try:
        control_wt = create_worktree(repo_root, "HEAD")
        treatment_wt = create_worktree(repo_root, "HEAD")

        # ── Control ("Before mem-ci") ────────────────────────────────────────
        if strip_existing_memory:
            for mem_file in {target_file, "CLAUDE.md", "AGENTS.md"}:
                candidate = control_wt / mem_file
                if candidate.exists() and candidate.is_file():
                    candidate.unlink()

        before = runner.run_agent_task(
            task_prompt=task_prompt,
            cwd=control_wt,
            verify_cmd=verify_cmd,
            timeout_sec=timeout_sec,
        )

        # ── Treatment ("After mem-ci") ───────────────────────────────────────
        apply_to_file(treatment_wt, skills, target_name=target_file)
        if runner.name == "codex" and target_file != "AGENTS.md":
            apply_to_file(treatment_wt, skills, target_name="AGENTS.md")
        after = runner.run_agent_task(
            task_prompt=task_prompt,
            cwd=treatment_wt,
            verify_cmd=verify_cmd,
            timeout_sec=timeout_sec,
        )
    finally:
        if control_wt is not None:
            remove_worktree(repo_root, control_wt)
        if treatment_wt is not None:
            remove_worktree(repo_root, treatment_wt)

    created_at = utc_now_iso()
    result = BenchResult(
        id=stable_id("bench", str(repo_root), task_prompt, verify_cmd, created_at),
        repo_path=str(repo_root),
        task_prompt=task_prompt,
        verify_cmd=verify_cmd,
        runner=runner.name,
        before_pass=before.passed,
        before_turns=before.turns,
        before_errors=before.errors,
        before_tokens=before.tokens,
        before_sec=before.elapsed_sec,
        after_pass=after.passed,
        after_turns=after.turns,
        after_errors=after.errors,
        after_tokens=after.tokens,
        after_sec=after.elapsed_sec,
        before_log=before.output_log,
        after_log=after.output_log,
        created_at=created_at,
    )
    db.save_bench(result)
    return result
