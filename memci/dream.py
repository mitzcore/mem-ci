"""Isolated git-worktree eval gate, poisoning/staleness orchestrator, and token-budget manager."""

from __future__ import annotations

import inspect
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
from typing import Any

from memci.db import MemDB
from memci import firewall
from memci.forget import audit_memory_files
from memci.models import (
    CIAction,
    DEFAULT_TOKEN_CAP,
    Episode,
    Skill,
    stable_id,
    utc_now_iso,
)
from memci.runner import get_runner


def _get_git_sha(repo_path: Path) -> str:
    """Return short HEAD SHA for repo_path, or 'nogit' if unavailable."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_path), "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    except (subprocess.TimeoutExpired, OSError):
        pass
    return "nogit"


def create_worktree(repo_path: Path, ref: str = "HEAD") -> Path:
    """Create a clean detached git worktree in a temporary directory."""
    repo_root = Path(repo_path).resolve()
    wt_path = Path(tempfile.mkdtemp(prefix="memci-wt-"))
    try:
        proc = subprocess.run(
            [
                "git",
                "-C",
                str(repo_root),
                "worktree",
                "add",
                "--detach",
                str(wt_path),
                ref,
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if proc.returncode != 0:
            shutil.rmtree(wt_path, ignore_errors=True)
            err = (proc.stderr or proc.stdout or "").strip()
            raise RuntimeError(
                f"Failed to create git worktree at {wt_path} for {repo_root} ({ref}): {err}"
            )
        return wt_path
    except Exception:
        shutil.rmtree(wt_path, ignore_errors=True)
        raise


def remove_worktree(repo_path: Path, wt_path: Path) -> None:
    """Force-remove a temporary git worktree with rmtree fallback."""
    repo_root = Path(repo_path).resolve()
    wt = Path(wt_path)
    try:
        subprocess.run(
            ["git", "-C", str(repo_root), "worktree", "remove", "--force", str(wt)],
            capture_output=True,
            text=True,
            timeout=20,
        )
    except (subprocess.TimeoutExpired, OSError):
        pass
    finally:
        if wt.exists():
            shutil.rmtree(wt, ignore_errors=True)
        try:
            subprocess.run(
                ["git", "-C", str(repo_root), "worktree", "prune"],
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (subprocess.TimeoutExpired, OSError):
            pass


def run_verify_cmd(
    cmd: str, cwd: Path, timeout_sec: int = 45
) -> tuple[bool, int, str]:
    """Execute verify_cmd in an isolated worktree; return (passed, exit_code, output[:2000])."""
    if not cmd or not cmd.strip():
        return True, 0, ""
    try:
        proc = subprocess.run(
            cmd,
            shell=True,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout_sec,
        )
        stdout = proc.stdout or ""
        stderr = proc.stderr or ""
        combined = (stdout + ("\n" + stderr if stderr else "")).strip()
        return proc.returncode == 0, proc.returncode, combined[:2000]
    except subprocess.TimeoutExpired:
        return False, 124, f"Command timed out after {timeout_sec}s: {cmd}"[:2000]
    except OSError as exc:
        return False, 127, f"Failed to run command: {exc}"[:2000]


def _call_compat(fn: Any, **kwargs: Any) -> Any:
    """Call a helper/DB method passing only keyword args accepted by its signature."""
    sig = inspect.signature(fn)
    params = sig.parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return fn(**kwargs)
    filtered = {k: v for k, v in kwargs.items() if k in params}
    return fn(**filtered)


def _episode_priority(ep: Episode) -> tuple[int, int, int]:
    return (ep.turns_wasted, ep.failed_cmds, ep.tokens_burned)


def run_ci_pipeline(
    db: MemDB,
    repo_path: Path,
    runner_name: str = "auto",
    extra_log_files: list[Path] | None = None,
    max_episodes: int = 5,
    token_cap: int = DEFAULT_TOKEN_CAP,
    run_replay: bool = False,
    prebuilt_candidates: list[Skill] | None = None,
) -> dict[str, Any]:
    """Execute the full eval-gated memory CI pipeline for a repository.

    Stages:
      1. Ingest struggle episodes from local Claude Code / Codex transcripts (plus extra logs).
      2. Audit memory files & active skills against git HEAD; prune stale/contradictory rules.
      3. Distill candidate skills -> static poisoning firewall -> isolated git worktree eval gate
         -> hard token budget check -> promote active skills with verification proof.
    """
    repo_root = Path(repo_path).resolve()
    repo_str = str(repo_root)
    runner = get_runner(runner_name)
    git_sha = _get_git_sha(repo_root)

    run_id = db.create_run(
        repo_path=repo_str,
        repo_head_sha=git_sha,
        runner=runner.name,
    )

    actions: list[CIAction] = []
    learned_count = 0
    pruned_count = 0
    rejected_count = 0
    blocked_count = 0

    # ── Stage 1: Struggle Ingest ──────────────────────────────────────────────
    from memci.ingest import ingest_repo_logs

    episodes = ingest_repo_logs(repo_root, extra_files=extra_log_files)
    for ep in episodes:
        ep.run_id = run_id
        db.save_episode(ep)

    # ── Stage 2: Active Forgetting (git-grounded staleness & contradictions) ──
    active_skills: list[Skill] = list(
        _call_compat(db.list_skills, repo_path=repo_str, status="active")
    )
    stale_findings = audit_memory_files(repo_root, active_skills)
    pruned_skill_ids: set[str] = set()

    for idx, finding in enumerate(stale_findings):
        f_skill_id = str(finding.get("skill_id") or "")
        f_rule_text = str(
            finding.get("rule_text")
            or finding.get("line_text")
            or finding.get("line")
            or ""
        ).strip()
        f_title = str(
            finding.get("title")
            or f_rule_text
            or finding.get("missing_ref")
            or finding.get("path")
            or finding.get("kind")
            or "Stale memory rule"
        )[:160]
        f_reason = str(
            finding.get("reason")
            or finding.get("message")
            or "Dead or contradictory rule against git HEAD"
        )
        proof: dict[str, Any] = {
            k: v
            for k, v in finding.items()
            if k not in ("title", "reason")
        }
        if f_rule_text:
            proof.setdefault("line_text", f_rule_text)
        proof.setdefault("git_sha", git_sha)

        action = CIAction(
            id=stable_id("act", run_id, "prune", str(idx), f_title, f_skill_id),
            run_id=run_id,
            action_type="prune",
            skill_id=f_skill_id,
            episode_id="",
            title=f_title,
            reason=f_reason,
            proof=proof,
            applied=False,
        )
        db.save_action(action)
        actions.append(action)
        pruned_count += 1

        if f_skill_id:
            db.update_skill_status(f_skill_id, "pruned")
            pruned_skill_ids.add(f_skill_id)

    if pruned_skill_ids:
        active_skills = [s for s in active_skills if s.id not in pruned_skill_ids]

    # ── Stage 3: Distill + Poisoning Firewall + Worktree Eval Gate ────────────
    ranked_episodes = sorted(episodes, key=_episode_priority, reverse=True)[
        : max(0, max_episodes)
    ]
    candidates: list[tuple[Skill, Episode | None]] = []
    for ep in ranked_episodes:
        distilled = runner.distill_skill(ep, repo_root)
        if distilled is not None:
            candidates.append((distilled, ep))

    if prebuilt_candidates:
        for cand in prebuilt_candidates:
            candidates.append((cand, None))

    seen_ids: set[str] = set()
    active_by_id: dict[str, Skill] = {s.id: s for s in active_skills}
    current_tokens = sum(s.token_cost for s in active_skills)

    for idx, (skill, ep) in enumerate(candidates):
        ep_id = ep.id if ep is not None else ""
        skill.repo_path = repo_str
        skill.created_run_id = run_id

        if skill.id in seen_ids:
            continue
        seen_ids.add(skill.id)

        # 3.1 Static Poisoning Firewall
        fw_ok, fw_reasons = firewall.validate_skill(skill, repo_root)
        if not fw_ok:
            skill.status = "blocked"
            db.upsert_skill(skill)
            action = CIAction(
                id=stable_id("act", run_id, "block", str(idx), skill.id),
                run_id=run_id,
                action_type="block",
                skill_id=skill.id,
                episode_id=ep_id,
                title=skill.trigger_text,
                reason="; ".join(fw_reasons) or "Blocked by poisoning firewall",
                proof={
                    "reasons": list(fw_reasons),
                    "rule_text": skill.rule_text,
                    "verify_cmd": skill.verify_cmd,
                    "worktree_sha": git_sha,
                },
                applied=False,
            )
            db.save_action(action)
            actions.append(action)
            blocked_count += 1
            continue

        # 3.2 Isolated Detached Git Worktree Verification
        verify_passed = True
        verify_rc = 0
        verify_out = "no verify_cmd (static checks passed)"
        elapsed_sec = 0.0
        replay_info: dict[str, Any] | None = None

        if skill.verify_cmd and skill.verify_cmd.strip():
            wt_path: Path | None = None
            t0 = time.monotonic()
            try:
                if git_sha != "nogit":
                    wt_path = create_worktree(repo_root, "HEAD")
                    exec_cwd = wt_path
                else:
                    exec_cwd = repo_root

                verify_passed, verify_rc, verify_out = run_verify_cmd(
                    skill.verify_cmd, exec_cwd
                )
                elapsed_sec = round(time.monotonic() - t0, 3)

                if verify_passed and run_replay:
                    from memci.apply import apply_to_file

                    apply_to_file(exec_cwd, active_skills + [skill])
                    metrics = runner.run_agent_task(
                        f"Verify rule: {skill.rule_text}",
                        exec_cwd,
                        skill.verify_cmd,
                        timeout_sec=120,
                    )
                    replay_info = {
                        "passed": metrics.passed,
                        "turns": metrics.turns,
                        "errors": metrics.errors,
                        "tokens": metrics.tokens,
                        "elapsed_sec": metrics.elapsed_sec,
                    }
                    if not metrics.passed:
                        verify_passed = False
                        verify_rc = metrics.exit_code
                        verify_out = metrics.output_log
            except RuntimeError as exc:
                verify_passed = False
                verify_rc = -1
                verify_out = str(exc)[:2000]
                elapsed_sec = round(time.monotonic() - t0, 3)
            finally:
                if wt_path is not None:
                    remove_worktree(repo_root, wt_path)

        if not verify_passed:
            skill.status = "rejected"
            db.upsert_skill(skill)
            action = CIAction(
                id=stable_id("act", run_id, "reject", str(idx), skill.id),
                run_id=run_id,
                action_type="reject",
                skill_id=skill.id,
                episode_id=ep_id,
                title=skill.trigger_text,
                reason=f"Verification command failed (exit_code={verify_rc})",
                proof={
                    "exit_code": verify_rc,
                    "verify_cmd": skill.verify_cmd,
                    "output": verify_out,
                    "worktree_sha": git_sha,
                    "elapsed_sec": elapsed_sec,
                },
                applied=False,
            )
            db.save_action(action)
            actions.append(action)
            rejected_count += 1
            continue

        # 3.3 Hard Token Budget Cap
        existing = active_by_id.get(skill.id)
        projected_tokens = (
            current_tokens
            if existing is not None
            else current_tokens + skill.token_cost
        )
        if projected_tokens > token_cap:
            skill.status = "rejected"
            db.upsert_skill(skill)
            action = CIAction(
                id=stable_id("act", run_id, "reject-cap", str(idx), skill.id),
                run_id=run_id,
                action_type="reject",
                skill_id=skill.id,
                episode_id=ep_id,
                title=skill.trigger_text,
                reason="token_cap_exceeded",
                proof={
                    "reason": "token_cap_exceeded",
                    "current_tokens": current_tokens,
                    "skill_token_cost": skill.token_cost,
                    "projected_tokens": projected_tokens,
                    "token_cap": token_cap,
                    "worktree_sha": git_sha,
                },
                applied=False,
            )
            db.save_action(action)
            actions.append(action)
            rejected_count += 1
            continue

        # 3.4 Promote Active Skill
        skill.status = "active"
        skill.last_verified_sha = git_sha
        db.upsert_skill(skill)

        if existing is None:
            active_skills.append(skill)
            active_by_id[skill.id] = skill
            current_tokens += skill.token_cost
        else:
            current_tokens = current_tokens - existing.token_cost + skill.token_cost
            active_by_id[skill.id] = skill
            active_skills = [
                skill if s.id == skill.id else s for s in active_skills
            ]

        learn_proof: dict[str, Any] = {
            "exit_code": verify_rc,
            "verify_cmd": skill.verify_cmd,
            "output": verify_out[:500],
            "worktree_sha": git_sha,
            "elapsed_sec": elapsed_sec,
            "episode_tokens_saved": ep.tokens_burned if ep is not None else 0,
            "verified_at": utc_now_iso(),
        }
        if replay_info is not None:
            learn_proof["replay"] = replay_info

        action = CIAction(
            id=stable_id("act", run_id, "learn", str(idx), skill.id),
            run_id=run_id,
            action_type="learn",
            skill_id=skill.id,
            episode_id=ep_id,
            title=skill.trigger_text,
            reason=skill.rule_text,
            proof=learn_proof,
            applied=False,
        )
        db.save_action(action)
        actions.append(action)
        learned_count += 1

    # Finish run record
    db.finish_run(
        run_id,
        episodes_scanned=len(episodes),
        skills_promoted=learned_count,
        rules_pruned=pruned_count,
        skills_rejected=rejected_count,
        poisoning_blocked=blocked_count,
        status="completed",
    )

    return {
        "run_id": run_id,
        "repo_path": repo_str,
        "git_sha": git_sha,
        "runner": runner.name,
        "episodes_count": len(episodes),
        "learned": learned_count,
        "pruned": pruned_count,
        "rejected": rejected_count,
        "blocked": blocked_count,
        "token_used": current_tokens,
        "token_cap": token_cap,
        "actions": [a.to_dict() for a in actions],
        "skills": [s.to_dict() for s in active_skills],
        "stale_findings": stale_findings,
    }
