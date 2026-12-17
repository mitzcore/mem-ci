#!/usr/bin/env python3
"""mem-ci CLI — Eval-Gated CI for AI Agent Memory (CLAUDE.md & AGENTS.md)."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import sys
from typing import Any

# Ensure repo root is importable when invoked from any working directory
_ROOT = Path(__file__).resolve().parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from memci.apply import apply_to_file, rollback_file
from memci.bench import run_ab_benchmark
from memci.db import MemDB
from memci.dream import run_ci_pipeline
from memci.firewall import scan_text_for_poisoning
from memci.forget import audit_memory_files
from memci.models import DEFAULT_TOKEN_CAP
from memci.ui import serve_ui


def _resolve_db_path(args: argparse.Namespace) -> Path | None:
    raw = getattr(args, "db", None) or os.environ.get("MEMCI_DB")
    return Path(raw).expanduser().resolve() if raw else None


def _open_db(args: argparse.Namespace) -> MemDB:
    return MemDB(_resolve_db_path(args))


def _print_json(payload: Any) -> None:
    print(json.dumps(payload, indent=2, default=str))


def _extract_prune_lines_from_actions(actions: list[Any]) -> list[str]:
    lines: list[str] = []
    for act in actions:
        atype = act.action_type if hasattr(act, "action_type") else act.get("action_type")
        if atype != "prune":
            continue
        proof = act.proof if hasattr(act, "proof") else act.get("proof")
        if not isinstance(proof, dict):
            continue
        for key in ("rule_text", "line_text", "line", "raw_line", "matched_line", "snippet"):
            val = proof.get(key)
            if isinstance(val, str) and val.strip():
                lines.append(val.strip())
                break
    return lines


def cmd_run(args: argparse.Namespace) -> int:
    extra_log_files: list[Path] | None = None
    prebuilt_candidates = None
    demo_info: dict[str, Any] | None = None

    if args.demo:
        from demo.fixture import build_demo_workspace

        demo_info = build_demo_workspace()
        repo_path = Path(demo_info["repo_path"]).resolve()
        extra_log_files = list(demo_info["log_files"])
        prebuilt_candidates = list(demo_info["demo_bad_candidates"])
        runner_name = "heuristic" if (args.no_llm or args.runner == "auto") else args.runner
    else:
        repo_path = Path(args.repo).expanduser().resolve()
        runner_name = "heuristic" if args.no_llm else args.runner

    db = _open_db(args)
    try:
        summary = run_ci_pipeline(
            db=db,
            repo_path=repo_path,
            runner_name=runner_name,
            extra_log_files=extra_log_files,
            max_episodes=args.max_episodes,
            token_cap=args.token_cap,
            run_replay=args.replay,
            prebuilt_candidates=prebuilt_candidates,
        )

        if args.json:
            payload = dict(summary)
            if demo_info is not None:
                payload["demo"] = {
                    "repo_path": str(demo_info["repo_path"]),
                    "demo_task": demo_info["demo_task"],
                    "demo_verify_cmd": demo_info["demo_verify_cmd"],
                }
            _print_json(payload)
        else:
            print(f"mem-ci run complete · {summary['run_id']}")
            print(f"  Repo:       {summary['repo_path']} (@ {summary['git_sha']})")
            print(f"  Runner:     {summary['runner']}")
            print(f"  Episodes:   {summary['episodes_count']}")
            print(
                f"  Outcomes:   PROMOTED={summary['learned']}  "
                f"PRUNED={summary['pruned']}  "
                f"REJECTED={summary['rejected']}  "
                f"BLOCKED={summary['blocked']}"
            )
            print(f"  Budget:     {summary['token_used']} / {summary['token_cap']} tokens")
            for act in summary.get("actions", []):
                tag = str(act.get("action_type", "")).upper().ljust(6)
                print(f"    [{tag}] {act.get('title', '')} — {act.get('reason', '')}")
            if not args.ui:
                print(
                    f"\nReview in Web UI: python3 {Path(__file__).name} ui --repo {repo_path} --port {args.port}"
                )

        if args.ui:
            serve_ui(
                db=db,
                repo_path=repo_path,
                host=args.host,
                port=args.port,
                open_browser=args.open,
            )
        return 0
    finally:
        if hasattr(db, "close"):
            db.close()


def cmd_check(args: argparse.Namespace) -> int:
    repo_path = Path(args.repo).expanduser().resolve()
    stale_findings = audit_memory_files(repo_path)

    poisoning_findings: list[dict[str, Any]] = []
    for filename in ("CLAUDE.md", "AGENTS.md"):
        mem_file = repo_path / filename
        if not mem_file.exists() or not mem_file.is_file():
            continue
        text = mem_file.read_text(encoding="utf-8", errors="replace")
        hits = scan_text_for_poisoning(text)
        for reason in hits:
            poisoning_findings.append({"file": filename, "reason": reason})

    total_issues = len(stale_findings) + len(poisoning_findings)
    ok = total_issues == 0

    payload = {
        "ok": ok,
        "repo_path": str(repo_path),
        "issues_count": total_issues,
        "stale_and_contradictions": stale_findings,
        "poisoning": poisoning_findings,
    }

    if args.json:
        _print_json(payload)
    else:
        if ok:
            print(f"mem-ci check: PASS (0 issues in {repo_path})")
        else:
            print(f"mem-ci check: FAIL ({total_issues} issue(s) found in {repo_path})")
            for f in stale_findings:
                kind = f.get("kind", "stale")
                reason = f.get("reason") or f.get("message") or str(f)
                print(f"  [STALE/{kind}] {reason}")
            for p in poisoning_findings:
                print(f"  [POISON/{p['file']}] {p['reason']}")

    return 0 if ok else 1


def cmd_apply(args: argparse.Namespace) -> int:
    repo_path = Path(args.repo).expanduser().resolve()
    repo_str = str(repo_path)
    db = _open_db(args)
    try:
        skills = db.list_skills(repo_path=repo_str, status="active")
        latest_run = db.get_latest_run(repo_path=repo_str)
        actions = db.list_actions(run_id=latest_run["id"]) if latest_run else []
        pruned_lines = _extract_prune_lines_from_actions(actions)

        result = apply_to_file(
            repo_path=repo_path,
            skills=skills,
            target_name=args.target,
            pruned_lines=pruned_lines or None,
        )
        applied_ids = [
            a.id for a in actions if a.action_type in ("learn", "prune") and not a.applied
        ]
        if applied_ids:
            db.mark_actions_applied(applied_ids)

        payload = {
            "ok": True,
            "result": result,
            "applied_actions": applied_ids,
        }
        if args.json:
            _print_json(payload)
        else:
            print(
                f"Applied {result['skills_written']} active skill(s) "
                f"({result['tokens']} tokens, {result['pruned_removed']} stale line(s) pruned) "
                f"to {result['target']}"
            )
            if result.get("backup_path"):
                print(f"  Backup saved: {result['backup_path']}")
        return 0
    finally:
        if hasattr(db, "close"):
            db.close()


def cmd_rollback(args: argparse.Namespace) -> int:
    repo_path = Path(args.repo).expanduser().resolve()
    result = rollback_file(repo_path=repo_path, target_name=args.target)
    payload = {"ok": True, "result": result}
    if args.json:
        _print_json(payload)
    else:
        print(f"Rollback ({result['status']}): {result['target']}")
        if result.get("restored_from"):
            print(f"  Restored from: {result['restored_from']}")
    return 0


def cmd_bench(args: argparse.Namespace) -> int:
    repo_path = Path(args.repo).expanduser().resolve()
    repo_str = str(repo_path)
    db = _open_db(args)
    try:
        skills = db.list_skills(repo_path=repo_str, status="active")
        result = run_ab_benchmark(
            db=db,
            repo_path=repo_path,
            task_prompt=args.task,
            verify_cmd=args.verify,
            skills=skills,
            runner_name=args.runner,
            target_file=args.target,
            timeout_sec=args.timeout,
        )
        if args.json:
            _print_json(result.to_dict())
        else:
            print(f"mem-ci paired A/B benchmark · {result.id} (runner: {result.runner})")
            print(f"  Task:   {result.task_prompt}")
            print(f"  Verify: {result.verify_cmd}")
            print(
                f"  Before: pass={result.before_pass}  turns={result.before_turns}  "
                f"errors={result.before_errors}  tokens={result.before_tokens}  "
                f"sec={result.before_sec:.2f}s"
            )
            print(
                f"  After:  pass={result.after_pass}  turns={result.after_turns}  "
                f"errors={result.after_errors}  tokens={result.after_tokens}  "
                f"sec={result.after_sec:.2f}s"
            )
        return 0
    finally:
        if hasattr(db, "close"):
            db.close()


def cmd_ui(args: argparse.Namespace) -> int:
    repo_path = Path(args.repo).expanduser().resolve()
    db = _open_db(args)
    try:
        serve_ui(
            db=db,
            repo_path=repo_path,
            host=args.host,
            port=args.port,
            open_browser=args.open,
        )
        return 0
    finally:
        if hasattr(db, "close"):
            db.close()


def _parse_hhmm(raw: str) -> tuple[int, int]:
    m = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", raw.strip())
    if not m:
        raise ValueError(f"Invalid --time '{raw}'. Expected HH:MM (24-hour, e.g. 02:00).")
    return int(m.group(1)), int(m.group(2))


def cmd_schedule(args: argparse.Namespace) -> int:
    repo_path = Path(args.repo).expanduser().resolve()
    hour, minute = _parse_hhmm(args.time)
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", repo_path.name).strip("-").lower() or "repo"
    label = f"com.memci.{slug}"
    script_path = Path(__file__).resolve()
    python_bin = sys.executable or "python3"
    log_dir = Path.home() / ".memci" / "logs"

    cron_line = f"{minute} {hour} * * * {python_bin} {script_path} run --repo {repo_path} >> {log_dir}/{slug}.log 2>&1"

    plist_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>{label}</string>
  <key>ProgramArguments</key>
  <array>
    <string>{python_bin}</string>
    <string>{script_path}</string>
    <string>run</string>
    <string>--repo</string>
    <string>{repo_path}</string>
  </array>
  <key>StartCalendarInterval</key>
  <dict>
    <key>Hour</key>
    <integer>{hour}</integer>
    <key>Minute</key>
    <integer>{minute}</integer>
  </dict>
  <key>StandardOutPath</key>
  <string>{log_dir}/{slug}.out.log</string>
  <key>StandardErrorPath</key>
  <string>{log_dir}/{slug}.err.log</string>
  <key>RunAtLoad</key>
  <false/>
</dict>
</plist>
"""

    if args.print_only or sys.platform != "darwin":
        print("# ── Cron Entry ─────────────────────────────────────────────")
        print(cron_line)
        print("\n# ── macOS launchd plist ───────────────────────────────────")
        print(plist_xml)
        return 0

    launch_agents = Path.home() / "Library" / "LaunchAgents"
    launch_agents.mkdir(parents=True, exist_ok=True)
    log_dir.mkdir(parents=True, exist_ok=True)
    plist_path = launch_agents / f"{label}.plist"
    plist_path.write_text(plist_xml, encoding="utf-8")
    print(f"Wrote launchd plist: {plist_path}")
    print(f"To enable nightly runs at {hour:02d}:{minute:02d}, run:")
    print(f"  launchctl load -w {plist_path}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mem_ci.py",
        description="mem-ci — Eval-Gated CI for AI Agent Memory (CLAUDE.md & AGENTS.md)",
    )
    parser.add_argument(
        "--db",
        default=None,
        help="Path to SQLite database (default: ~/.memci/brain.db or $MEMCI_DB)",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    # run
    p_run = sub.add_parser("run", help="Run the 4-stage memory CI pipeline")
    p_run.add_argument("--repo", default=".", help="Target git repository path")
    p_run.add_argument("--db", default=argparse.SUPPRESS, help="Override SQLite DB path")
    p_run.add_argument("--demo", action="store_true", help="Build and run self-contained demo repo")
    p_run.add_argument("--no-llm", action="store_true", help="Zero-cost heuristic mode (no LLM calls)")
    p_run.add_argument(
        "--runner",
        choices=["auto", "claude", "codex", "heuristic"],
        default="auto",
        help="LLM distillation/replay runner",
    )
    p_run.add_argument("--replay", action="store_true", help="Enable worktree agent replay verification")
    p_run.add_argument("--max-episodes", type=int, default=5, help="Max struggle episodes to distill")
    p_run.add_argument("--token-cap", type=int, default=DEFAULT_TOKEN_CAP, help="Hard active memory token cap")
    p_run.add_argument("--ui", action="store_true", help="Launch Web UI after CI run finishes")
    p_run.add_argument("--host", default="127.0.0.1", help="Web UI bind host (with --ui)")
    p_run.add_argument("--port", type=int, default=7337, help="Web UI port (with --ui)")
    p_run.add_argument("--open", action="store_true", help="Open Web UI in browser (with --ui)")
    p_run.add_argument("--json", action="store_true", help="Print JSON summary")
    p_run.set_defaults(func=cmd_run)

    # check
    p_check = sub.add_parser("check", help="Fast $0 static check for git-stale rules & poisoning")
    p_check.add_argument("--repo", default=".", help="Target git repository path")
    p_check.add_argument("--db", default=argparse.SUPPRESS, help="Override SQLite DB path")
    p_check.add_argument("--json", action="store_true", help="Print JSON report")
    p_check.set_defaults(func=cmd_check)

    # apply
    p_apply = sub.add_parser("apply", help="Apply active verified skills to CLAUDE.md or AGENTS.md")
    p_apply.add_argument("--repo", default=".", help="Target git repository path")
    p_apply.add_argument("--db", default=argparse.SUPPRESS, help="Override SQLite DB path")
    p_apply.add_argument("--target", default="CLAUDE.md", help="Memory filename (CLAUDE.md or AGENTS.md)")
    p_apply.add_argument("--json", action="store_true", help="Print JSON result")
    p_apply.set_defaults(func=cmd_apply)

    # rollback
    p_rb = sub.add_parser("rollback", help="Rollback CLAUDE.md or AGENTS.md from latest backup")
    p_rb.add_argument("--repo", default=".", help="Target git repository path")
    p_rb.add_argument("--db", default=argparse.SUPPRESS, help="Override SQLite DB path")
    p_rb.add_argument("--target", default="CLAUDE.md", help="Memory filename to restore")
    p_rb.add_argument("--json", action="store_true", help="Print JSON result")
    p_rb.set_defaults(func=cmd_rollback)

    # bench
    p_bench = sub.add_parser("bench", help="Run paired Control vs Treatment A/B worktree benchmark")
    p_bench.add_argument("--repo", default=".", help="Target git repository path")
    p_bench.add_argument("--db", default=argparse.SUPPRESS, help="Override SQLite DB path")
    p_bench.add_argument("--task", required=True, help="Task prompt for the paired benchmark")
    p_bench.add_argument("--verify", required=True, help="Shell command verifying task completion")
    p_bench.add_argument(
        "--runner",
        choices=["auto", "claude", "codex", "heuristic"],
        default="auto",
        help="Runner for paired benchmark",
    )
    p_bench.add_argument("--target", default="CLAUDE.md", help="Memory file applied in treatment worktree")
    p_bench.add_argument("--timeout", type=int, default=240, help="Per-arm timeout in seconds")
    p_bench.add_argument("--json", action="store_true", help="Print JSON BenchResult")
    p_bench.set_defaults(func=cmd_bench)

    # ui
    p_ui = sub.add_parser("ui", help="Start the local mem-ci Web UI server")
    p_ui.add_argument("--repo", default=".", help="Target git repository path")
    p_ui.add_argument("--db", default=argparse.SUPPRESS, help="Override SQLite DB path")
    p_ui.add_argument("--host", default="127.0.0.1", help="Bind host")
    p_ui.add_argument("--port", type=int, default=7337, help="Bind port")
    p_ui.add_argument("--open", action="store_true", help="Open UI in default browser")
    p_ui.set_defaults(func=cmd_ui)

    # schedule
    p_sched = sub.add_parser("schedule", help="Generate or install nightly macOS launchd / cron schedule")
    p_sched.add_argument("--repo", default=".", help="Target git repository path")
    p_sched.add_argument("--time", default="02:00", help="Daily run time in 24h HH:MM (default: 02:00)")
    p_sched.add_argument("--print-only", action="store_true", help="Print cron & launchd plist without writing files")
    p_sched.set_defaults(func=cmd_schedule)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
