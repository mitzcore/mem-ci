"""Zero-dependency stdlib HTTP server and dark-mode SPA for mem-ci."""

from __future__ import annotations

from dataclasses import asdict, is_dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import inspect
import json
from pathlib import Path
import subprocess
from typing import Any
from urllib.parse import urlparse
import webbrowser

from memci.models import DEFAULT_TOKEN_CAP, Skill, estimate_tokens


def _serialize(obj: Any) -> Any:
    if obj is None:
        return None
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return obj.to_dict()
    if is_dataclass(obj):
        return asdict(obj)
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, list):
        return [_serialize(x) for x in obj]
    if isinstance(obj, dict):
        return {k: _serialize(v) for k, v in obj.items()}
    return obj


def _call_compat(fn: Any, *pos_args: Any, **kwargs: Any) -> Any:
    """Invoke a sibling module function passing only accepted keyword args."""
    sig = inspect.signature(fn)
    params = sig.parameters
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    if has_var_kw:
        return fn(*pos_args, **kwargs)
    filtered = {k: v for k, v in kwargs.items() if k in params}
    return fn(*pos_args, **filtered)


def _git_info(repo_path: Path) -> dict[str, Any]:
    head_sha = "unknown"
    branch = "detached"
    try:
        r = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(repo_path),
            capture_output=True,
            text=True,
            timeout=5,
        )
        if r.returncode == 0 and r.stdout.strip():
            head_sha = r.stdout.strip()
        b = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=str(repo_path),
            capture_output=True,
            text=True,
            timeout=5,
        )
        if b.returncode == 0 and b.stdout.strip():
            branch = b.stdout.strip()
    except Exception:
        pass

    detected_runner = "heuristic"
    try:
        from memci.runner import detect_runner

        detected_runner = str(detect_runner("auto"))
    except Exception:
        pass

    return {
        "path": str(repo_path.resolve()),
        "name": repo_path.resolve().name,
        "head_sha": head_sha,
        "branch": branch,
        "claude_md_exists": (repo_path / "CLAUDE.md").exists(),
        "agents_md_exists": (repo_path / "AGENTS.md").exists(),
        "detected_runner": detected_runner,
    }


def _to_skill_obj(item: Any, repo_path: str) -> Skill:
    if isinstance(item, Skill):
        return item
    d = dict(item)
    return Skill(
        id=str(d.get("id", "")),
        repo_path=str(d.get("repo_path", repo_path)),
        trigger_text=str(d.get("trigger_text", "")),
        rule_text=str(d.get("rule_text", "")),
        verify_cmd=str(d.get("verify_cmd", "")),
        files=list(d.get("files") or []),
        token_cost=int(d.get("token_cost", 0) or 0),
        status=str(d.get("status", "active")),
        hit_count=int(d.get("hit_count", 0) or 0),
        pinned=bool(d.get("pinned", False)),
        created_run_id=str(d.get("created_run_id", "")),
        last_verified_sha=str(d.get("last_verified_sha", "")),
        created_at=str(d.get("created_at", "")),
    )


def _extract_pruned_line(action_dict: dict[str, Any]) -> str | None:
    proof = action_dict.get("proof") or {}
    if isinstance(proof, str):
        try:
            proof = json.loads(proof)
        except Exception:
            proof = {}
    if isinstance(proof, dict):
        for key in ("rule_text", "line_text", "line", "raw_line", "matched_line", "snippet"):
            val = proof.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        lines = proof.get("lines")
        if isinstance(lines, list) and lines:
            first = lines[0]
            if isinstance(first, str) and first.strip():
                return first.strip()
    return None


def _build_state_payload(db: Any, repo_path: Path) -> dict[str, Any]:
    repo_str = str(repo_path.resolve())
    repo_info = _git_info(repo_path)

    latest_run = _serialize(_call_compat(db.get_latest_run, repo_path=repo_str))
    runs = _serialize(_call_compat(db.list_runs, repo_path=repo_str, limit=25)) or []
    skills = _serialize(_call_compat(db.list_skills, repo_path=repo_str)) or []
    benches = _serialize(_call_compat(db.list_benches, repo_path=repo_str, limit=25)) or []

    latest_run_id = None
    if isinstance(latest_run, dict):
        latest_run_id = latest_run.get("id")

    if latest_run_id:
        actions = _serialize(_call_compat(db.list_actions, run_id=latest_run_id, repo_path=repo_str)) or []
        episodes = _serialize(_call_compat(db.list_episodes, run_id=latest_run_id, repo_path=repo_str)) or []
    else:
        actions = []
        episodes = []

    active_skills = [s for s in skills if isinstance(s, dict) and s.get("status") == "active"]
    used_tokens = sum(
        int(s.get("token_cost") or estimate_tokens(f"{s.get('trigger_text', '')}: {s.get('rule_text', '')}"))
        for s in active_skills
    )
    token_cap = DEFAULT_TOKEN_CAP
    if isinstance(latest_run, dict) and latest_run.get("token_cap"):
        token_cap = int(latest_run["token_cap"])

    counts = {
        "promoted": sum(1 for a in actions if a.get("action_type") == "learn"),
        "pruned": sum(1 for a in actions if a.get("action_type") == "prune"),
        "rejected": sum(1 for a in actions if a.get("action_type") == "reject"),
        "blocked": sum(1 for a in actions if a.get("action_type") == "block"),
        "episodes": len(episodes),
    }
    counts["blocked_or_rejected"] = counts["rejected"] + counts["blocked"]

    return {
        "repo": repo_info,
        "latest_run": latest_run,
        "runs": runs,
        "actions": actions,
        "skills": skills,
        "episodes": episodes,
        "benches": benches,
        "counts": counts,
        "budget": {
            "used_tokens": used_tokens,
            "token_cap": token_cap,
            "percent": round(min(100.0, (used_tokens / max(1, token_cap)) * 100.0), 1),
            "active_count": len(active_skills),
        },
    }


INDEX_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>mem-ci · Eval-Gated CI for Agent Memory</title>
<style>
  :root {
    --bg: #080a0f;
    --bg-elev: #0f131c;
    --bg-card: #131925;
    --bg-hover: #182030;
    --border: rgba(148, 163, 184, 0.14);
    --border-strong: rgba(148, 163, 184, 0.28);
    --text: #e6edf7;
    --muted: #8b9bb4;
    --dim: #5f6f89;
    --accent: #38bdf8;
    --accent-soft: rgba(56, 189, 248, 0.14);
    --green: #10b981;
    --green-soft: rgba(16, 185, 129, 0.14);
    --amber: #f59e0b;
    --amber-soft: rgba(245, 158, 11, 0.14);
    --red: #f43f5e;
    --red-soft: rgba(244, 63, 94, 0.14);
    --violet: #a855f7;
    --violet-soft: rgba(168, 85, 247, 0.16);
    --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    --sans: -apple-system, BlinkMacSystemFont, "Inter", "Segoe UI", Roboto, sans-serif;
    --radius: 12px;
  }
  * { box-sizing: border-box; }
  html, body {
    margin: 0;
    padding: 0;
    background: radial-gradient(1200px 600px at 15% -10%, rgba(56, 189, 248, 0.08), transparent 60%),
                radial-gradient(900px 500px at 85% -15%, rgba(168, 85, 247, 0.07), transparent 55%),
                var(--bg);
    color: var(--text);
    font-family: var(--sans);
    font-size: 14px;
    line-height: 1.5;
    -webkit-font-smoothing: antialiased;
    min-height: 100vh;
  }
  a { color: var(--accent); text-decoration: none; }
  code, pre { font-family: var(--mono); }

  /* Top Bar */
  .topbar {
    position: sticky;
    top: 0;
    z-index: 30;
    backdrop-filter: blur(14px);
    background: rgba(8, 10, 15, 0.82);
    border-bottom: 1px solid var(--border);
  }
  .topbar-inner {
    max-width: 1220px;
    margin: 0 auto;
    padding: 14px 24px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 16px;
    flex-wrap: wrap;
  }
  .brand {
    display: flex;
    align-items: center;
    gap: 12px;
  }
  .logo {
    width: 34px;
    height: 34px;
    border-radius: 10px;
    background: linear-gradient(135deg, #0ea5e9, #6366f1);
    display: grid;
    place-items: center;
    box-shadow: 0 0 24px rgba(56, 189, 248, 0.25);
    font-family: var(--mono);
    font-weight: 800;
    font-size: 13px;
    color: #fff;
  }
  .brand-title {
    font-weight: 700;
    font-size: 15px;
    letter-spacing: -0.01em;
  }
  .brand-sub {
    color: var(--muted);
    font-size: 12px;
  }
  .meta-pills {
    display: flex;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
  }
  .pill {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    padding: 5px 10px;
    border-radius: 999px;
    background: var(--bg-card);
    border: 1px solid var(--border);
    font-size: 12px;
    color: var(--muted);
    font-family: var(--mono);
  }
  .pill strong { color: var(--text); font-weight: 600; }
  .pill.runner { border-color: rgba(56, 189, 248, 0.35); color: #bae6fd; background: rgba(56, 189, 248, 0.08); }
  .dot {
    width: 7px;
    height: 7px;
    border-radius: 50%;
    background: var(--green);
    box-shadow: 0 0 8px var(--green);
  }

  /* Buttons */
  .btn {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 7px;
    padding: 8px 14px;
    border-radius: 9px;
    border: 1px solid var(--border-strong);
    background: var(--bg-card);
    color: var(--text);
    font-weight: 600;
    font-size: 13px;
    cursor: pointer;
    transition: all 0.15s ease;
  }
  .btn:hover:not(:disabled) { background: var(--bg-hover); border-color: rgba(255,255,255,0.28); }
  .btn:disabled { opacity: 0.5; cursor: not-allowed; }
  .btn-primary {
    background: linear-gradient(180deg, #0ea5e9, #0284c7);
    border-color: #38bdf8;
    color: #fff;
    box-shadow: 0 6px 20px rgba(14, 165, 233, 0.25);
  }
  .btn-primary:hover:not(:disabled) { filter: brightness(1.08); }
  .btn-success {
    background: linear-gradient(180deg, #10b981, #059669);
    border-color: #34d399;
    color: #fff;
  }
  .btn-success:hover:not(:disabled) { filter: brightness(1.08); }
  .btn-danger {
    background: rgba(244, 63, 94, 0.12);
    border-color: rgba(244, 63, 94, 0.35);
    color: #fda4af;
  }
  .btn-danger:hover:not(:disabled) { background: rgba(244, 63, 94, 0.22); }
  .btn-sm { padding: 5px 10px; font-size: 12px; border-radius: 7px; }

  /* Main Container */
  .container {
    max-width: 1220px;
    margin: 0 auto;
    padding: 24px;
  }

  /* KPI Strip */
  .kpi-grid {
    display: grid;
    grid-template-columns: repeat(4, minmax(0, 1fr));
    gap: 14px;
    margin-bottom: 24px;
  }
  @media (max-width: 900px) {
    .kpi-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  }
  @media (max-width: 540px) {
    .kpi-grid { grid-template-columns: 1fr; }
  }
  .kpi {
    background: var(--bg-card);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 16px 18px;
    position: relative;
    overflow: hidden;
  }
  .kpi-label {
    font-size: 12px;
    color: var(--muted);
    text-transform: uppercase;
    letter-spacing: 0.06em;
    font-weight: 600;
  }
  .kpi-value {
    margin-top: 6px;
    font-size: 28px;
    font-weight: 700;
    letter-spacing: -0.02em;
    font-variant-numeric: tabular-nums;
  }
  .kpi-sub {
    margin-top: 4px;
    font-size: 12px;
    color: var(--dim);
  }
  .kpi-green .kpi-value { color: #34d399; }
  .kpi-amber .kpi-value { color: #fbbf24; }
  .kpi-red .kpi-value { color: #fb7185; }
  .gauge-track {
    margin-top: 10px;
    height: 7px;
    border-radius: 999px;
    background: rgba(148, 163, 184, 0.14);
    overflow: hidden;
  }
  .gauge-fill {
    height: 100%;
    border-radius: 999px;
    background: linear-gradient(90deg, #10b981, #38bdf8);
    transition: width 0.35s ease;
  }
  .gauge-fill.warn { background: linear-gradient(90deg, #f59e0b, #fb923c); }
  .gauge-fill.crit { background: linear-gradient(90deg, #f43f5e, #ef4444); }

  /* Tabs */
  .tabs-bar {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    border-bottom: 1px solid var(--border);
    margin-bottom: 18px;
    flex-wrap: wrap;
  }
  .tabs {
    display: flex;
    gap: 4px;
  }
  .tab {
    background: transparent;
    border: none;
    border-bottom: 2px solid transparent;
    color: var(--muted);
    padding: 10px 16px;
    font-size: 14px;
    font-weight: 600;
    cursor: pointer;
    display: inline-flex;
    align-items: center;
    gap: 8px;
    transition: all 0.15s ease;
  }
  .tab:hover { color: var(--text); }
  .tab.active { color: #fff; border-bottom-color: var(--accent); }
  .tab-count {
    font-family: var(--mono);
    font-size: 11px;
    padding: 1px 7px;
    border-radius: 999px;
    background: rgba(148, 163, 184, 0.15);
    color: var(--text);
  }
  .panel { display: none; }
  .panel.active { display: block; }

  /* Action Toolbar */
  .toolbar {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    margin-bottom: 16px;
    flex-wrap: wrap;
    background: var(--bg-elev);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 12px 16px;
  }
  .toolbar-left, .toolbar-right {
    display: flex;
    align-items: center;
    gap: 10px;
    flex-wrap: wrap;
  }
  select, input[type="text"], textarea {
    background: var(--bg);
    color: var(--text);
    border: 1px solid var(--border-strong);
    border-radius: 8px;
    padding: 7px 11px;
    font-family: var(--sans);
    font-size: 13px;
    outline: none;
  }
  select:focus, input[type="text"]:focus, textarea:focus {
    border-color: var(--accent);
    box-shadow: 0 0 0 3px rgba(56, 189, 248, 0.15);
  }

  /* CI Diff Cards */
  .cards { display: flex; flex-direction: column; gap: 12px; }
  .card {
    background: var(--bg-card);
    border: 1px solid var(--border);
    border-left-width: 4px;
    border-radius: var(--radius);
    padding: 16px 18px;
    transition: border-color 0.15s ease;
  }
  .card.type-learn { border-left-color: var(--green); }
  .card.type-prune { border-left-color: var(--amber); }
  .card.type-reject { border-left-color: var(--red); }
  .card.type-block { border-left-color: var(--violet); }

  .card-head {
    display: flex;
    align-items: flex-start;
    justify-content: space-between;
    gap: 12px;
  }
  .card-title-row {
    display: flex;
    align-items: center;
    gap: 10px;
    flex-wrap: wrap;
  }
  .card-check {
    width: 17px;
    height: 17px;
    accent-color: var(--accent);
    cursor: pointer;
    margin-top: 2px;
  }
  .badge {
    display: inline-flex;
    align-items: center;
    gap: 5px;
    padding: 3px 9px;
    border-radius: 999px;
    font-size: 11px;
    font-weight: 700;
    letter-spacing: 0.05em;
    font-family: var(--mono);
    text-transform: uppercase;
  }
  .badge-learn { background: var(--green-soft); color: #34d399; border: 1px solid rgba(16,185,129,0.35); }
  .badge-prune { background: var(--amber-soft); color: #fbbf24; border: 1px solid rgba(245,158,11,0.35); }
  .badge-reject { background: var(--red-soft); color: #fb7185; border: 1px solid rgba(244,63,94,0.35); }
  .badge-block { background: var(--violet-soft); color: #d8b4fe; border: 1px solid rgba(168,85,247,0.4); }
  .badge-applied { background: rgba(56, 189, 248, 0.15); color: #7dd3fc; border: 1px solid rgba(56,189,248,0.35); }
  .badge-pin { background: rgba(250, 204, 21, 0.14); color: #fde047; border: 1px solid rgba(250,204,21,0.35); }

  .card-title { font-weight: 650; font-size: 15px; color: var(--text); }
  .card-reason { margin: 8px 0 0 27px; color: var(--muted); }
  .proof-box {
    margin: 12px 0 0 27px;
    background: var(--bg);
    border: 1px solid var(--border);
    border-radius: 9px;
    padding: 10px 12px;
    font-family: var(--mono);
    font-size: 12px;
    color: #cbd5e1;
    overflow-x: auto;
  }
  .proof-kv {
    display: grid;
    grid-template-columns: 140px 1fr;
    gap: 4px 12px;
  }
  .proof-k { color: var(--dim); }
  .proof-v { color: #e2e8f0; word-break: break-word; white-space: pre-wrap; }

  /* Bench Tab */
  .bench-form {
    background: var(--bg-card);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 18px;
    margin-bottom: 18px;
  }
  .bench-form h3 { margin: 0 0 12px 0; font-size: 15px; }
  .form-grid {
    display: grid;
    grid-template-columns: 2fr 1.5fr 180px auto;
    gap: 10px;
    align-items: end;
  }
  @media (max-width: 900px) {
    .form-grid { grid-template-columns: 1fr; }
  }
  .field label {
    display: block;
    font-size: 11px;
    text-transform: uppercase;
    letter-spacing: 0.05em;
    color: var(--muted);
    margin-bottom: 5px;
    font-weight: 600;
  }
  .field input, .field select { width: 100%; }

  .bench-card {
    background: var(--bg-card);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 18px;
    margin-bottom: 14px;
  }
  .bench-header {
    display: flex;
    justify-content: space-between;
    align-items: flex-start;
    gap: 12px;
    flex-wrap: wrap;
    margin-bottom: 14px;
  }
  .bench-metrics {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 14px;
    margin-bottom: 14px;
  }
  @media (max-width: 720px) {
    .bench-metrics { grid-template-columns: 1fr; }
  }
  .bar-group {
    background: var(--bg);
    border: 1px solid var(--border);
    border-radius: 9px;
    padding: 12px 14px;
  }
  .bar-title {
    display: flex;
    justify-content: space-between;
    font-size: 12px;
    color: var(--muted);
    margin-bottom: 8px;
  }
  .bar-row {
    display: grid;
    grid-template-columns: 58px 1fr 80px;
    align-items: center;
    gap: 8px;
    margin-bottom: 6px;
    font-family: var(--mono);
    font-size: 12px;
  }
  .bar-track {
    height: 10px;
    border-radius: 999px;
    background: rgba(148, 163, 184, 0.14);
    overflow: hidden;
  }
  .bar-before { height: 100%; background: linear-gradient(90deg, #64748b, #94a3b8); border-radius: 999px; }
  .bar-after { height: 100%; background: linear-gradient(90deg, #10b981, #38bdf8); border-radius: 999px; }
  .delta-strip {
    display: flex;
    gap: 10px;
    flex-wrap: wrap;
    margin-bottom: 12px;
  }
  .delta-chip {
    font-family: var(--mono);
    font-size: 12px;
    padding: 4px 10px;
    border-radius: 8px;
    background: var(--bg);
    border: 1px solid var(--border);
  }
  .delta-good { border-color: rgba(16, 185, 129, 0.4); color: #34d399; }
  .delta-bad { border-color: rgba(244, 63, 94, 0.4); color: #fb7185; }
  details {
    margin-top: 8px;
    background: var(--bg);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 8px 12px;
  }
  summary {
    cursor: pointer;
    color: var(--muted);
    font-size: 12px;
    font-weight: 600;
  }
  details pre {
    margin: 10px 0 0 0;
    font-size: 11.5px;
    max-height: 240px;
    overflow: auto;
    white-space: pre-wrap;
    color: #cbd5e1;
  }

  /* Active Brain Tab */
  .skill-card {
    background: var(--bg-card);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 15px 18px;
    display: flex;
    justify-content: space-between;
    align-items: flex-start;
    gap: 16px;
  }
  .skill-card.inactive { opacity: 0.62; }
  .skill-meta {
    display: flex;
    gap: 8px;
    align-items: center;
    flex-wrap: wrap;
    margin-top: 8px;
    font-family: var(--mono);
    font-size: 11.5px;
    color: var(--muted);
  }
  .skill-actions {
    display: flex;
    gap: 8px;
    flex-shrink: 0;
  }

  .empty {
    text-align: center;
    padding: 44px 20px;
    color: var(--muted);
    background: var(--bg-card);
    border: 1px dashed var(--border-strong);
    border-radius: var(--radius);
  }

  /* Toast */
  .toast-wrap {
    position: fixed;
    bottom: 20px;
    right: 20px;
    z-index: 60;
    display: flex;
    flex-direction: column;
    gap: 8px;
  }
  .toast {
    background: #161e2e;
    border: 1px solid var(--border-strong);
    color: var(--text);
    padding: 11px 16px;
    border-radius: 10px;
    box-shadow: 0 10px 30px rgba(0,0,0,0.45);
    font-size: 13px;
    max-width: 380px;
  }
  .toast.ok { border-left: 4px solid var(--green); }
  .toast.err { border-left: 4px solid var(--red); }
</style>
</head>
<body>
  <header class="topbar">
    <div class="topbar-inner">
      <div class="brand">
        <div class="logo">CI</div>
        <div>
          <div class="brand-title">mem-ci · Eval-Gated CI for Agent Memory</div>
          <div class="brand-sub" id="repo-path">Loading repository...</div>
        </div>
      </div>
      <div class="meta-pills">
        <span class="pill" title="Git HEAD"><span class="dot"></span> <strong id="git-head">HEAD</strong></span>
        <span class="pill runner" title="Detected Runner">runner: <strong id="runner-badge">auto</strong></span>
        <button class="btn btn-primary" id="btn-run-ci" onclick="runCINow()">Run CI Now</button>
      </div>
    </div>
  </header>

  <main class="container">
    <section class="kpi-grid">
      <div class="kpi kpi-green">
        <div class="kpi-label">Skills Verified</div>
        <div class="kpi-value" id="kpi-promoted">0</div>
        <div class="kpi-sub" id="kpi-episodes">0 struggle episodes ingested</div>
      </div>
      <div class="kpi kpi-amber">
        <div class="kpi-label">Git-Stale Pruned</div>
        <div class="kpi-value" id="kpi-pruned">0</div>
        <div class="kpi-sub">Deterministic git HEAD audit</div>
      </div>
      <div class="kpi kpi-red">
        <div class="kpi-label">Blocked / Rejected</div>
        <div class="kpi-value" id="kpi-blocked">0</div>
        <div class="kpi-sub" id="kpi-blocked-sub">Firewall shield + worktree gate</div>
      </div>
      <div class="kpi">
        <div class="kpi-label">Memory Token Budget</div>
        <div class="kpi-value" style="font-size:21px;" id="kpi-budget">0 / 2,000 tokens</div>
        <div class="gauge-track"><div class="gauge-fill" id="kpi-budget-bar" style="width:0%"></div></div>
        <div class="kpi-sub" id="kpi-budget-sub">0 active skills</div>
      </div>
    </section>

    <div class="tabs-bar">
      <div class="tabs">
        <button class="tab active" data-tab="diff" onclick="switchTab('diff')">
          CI Diff <span class="tab-count" id="count-diff">0</span>
        </button>
        <button class="tab" data-tab="bench" onclick="switchTab('bench')">
          Before vs After A/B Benchmark <span class="tab-count" id="count-bench">0</span>
        </button>
        <button class="tab" data-tab="brain" onclick="switchTab('brain')">
          Active Brain <span class="tab-count" id="count-brain">0</span>
        </button>
      </div>
      <div class="pill" id="run-meta">No runs yet</div>
    </div>

    <!-- Tab 1: CI Diff -->
    <section class="panel active" id="panel-diff">
      <div class="toolbar">
        <div class="toolbar-left">
          <label for="target-file" style="color:var(--muted);font-size:12px;">Target file:</label>
          <select id="target-file">
            <option value="CLAUDE.md">CLAUDE.md</option>
            <option value="AGENTS.md">AGENTS.md</option>
          </select>
          <button class="btn btn-sm" onclick="selectAllPending(true)">Select Pending</button>
          <button class="btn btn-sm" onclick="selectAllPending(false)">Clear</button>
        </div>
        <div class="toolbar-right">
          <button class="btn btn-danger" id="btn-rollback" onclick="rollbackMemory()">Rollback</button>
          <button class="btn btn-success" id="btn-apply" onclick="applySelected()">Apply Selected to CLAUDE.md</button>
        </div>
      </div>
      <div class="cards" id="diff-list"></div>
    </section>

    <!-- Tab 2: Before vs After A/B Benchmark -->
    <section class="panel" id="panel-bench">
      <div class="bench-form">
        <h3>Launch Paired Control vs Treatment A/B Benchmark</h3>
        <div class="form-grid">
          <div class="field">
            <label for="bench-task">Task Prompt</label>
            <input type="text" id="bench-task" placeholder="e.g. Fix failing auth tests in tests/test_app.py" />
          </div>
          <div class="field">
            <label for="bench-verify">Verify Command</label>
            <input type="text" id="bench-verify" placeholder="e.g. python3 -m unittest tests/test_app.py -v" />
          </div>
          <div class="field">
            <label for="bench-runner">Runner</label>
            <select id="bench-runner">
              <option value="auto">auto</option>
              <option value="heuristic">heuristic</option>
              <option value="claude">claude</option>
              <option value="codex">codex</option>
            </select>
          </div>
          <button class="btn btn-primary" id="btn-run-bench" onclick="runBenchmark()">Run A/B Bench</button>
        </div>
      </div>
      <div id="bench-list"></div>
    </section>

    <!-- Tab 3: Active Brain -->
    <section class="panel" id="panel-brain">
      <div class="toolbar">
        <div class="toolbar-left">
          <button class="btn btn-sm" onclick="setBrainFilter('active')" id="filter-active">Active</button>
          <button class="btn btn-sm" onclick="setBrainFilter('all')" id="filter-all">All Skills</button>
          <button class="btn btn-sm" onclick="setBrainFilter('pinned')" id="filter-pinned">Pinned</button>
        </div>
        <div class="toolbar-right">
          <span class="pill" id="brain-summary">0 skills</span>
        </div>
      </div>
      <div class="cards" id="brain-list"></div>
    </section>
  </main>

  <div class="toast-wrap" id="toasts"></div>

<script>
let STATE = null;
let BRAIN_FILTER = 'active';

function esc(val) {
  return String(val == null ? '' : val)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function toast(msg, kind = 'ok') {
  const wrap = document.getElementById('toasts');
  const el = document.createElement('div');
  el.className = 'toast ' + kind;
  el.textContent = msg;
  wrap.appendChild(el);
  setTimeout(() => { el.remove(); }, 4200);
}

function switchTab(name) {
  document.querySelectorAll('.tab').forEach(t => t.classList.toggle('active', t.dataset.tab === name));
  document.querySelectorAll('.panel').forEach(p => p.classList.toggle('active', p.id === 'panel-' + name));
}

function badgeForAction(type) {
  if (type === 'learn') return '<span class="badge badge-learn">&#10003; PROMOTED</span>';
  if (type === 'prune') return '<span class="badge badge-prune">&#9888; PRUNED</span>';
  if (type === 'reject') return '<span class="badge badge-reject">&#10005; REJECTED</span>';
  if (type === 'block') return '<span class="badge badge-block">&#128737; BLOCKED</span>';
  return '<span class="badge">' + esc(type) + '</span>';
}

function renderProof(proof) {
  if (!proof || (typeof proof === 'object' && Object.keys(proof).length === 0)) return '';
  let obj = proof;
  if (typeof proof === 'string') {
    try { obj = JSON.parse(proof); } catch (_) { return '<div class="proof-box">' + esc(proof) + '</div>'; }
  }
  const rows = Object.entries(obj).map(([k, v]) => {
    const valStr = typeof v === 'object' ? JSON.stringify(v, null, 2) : String(v);
    return '<div class="proof-k">' + esc(k) + '</div><div class="proof-v">' + esc(valStr) + '</div>';
  }).join('');
  return '<div class="proof-box"><div class="proof-kv">' + rows + '</div></div>';
}

function updateApplyButtonLabel() {
  const target = document.getElementById('target-file').value;
  document.getElementById('btn-apply').textContent = 'Apply Selected to ' + target;
}
document.getElementById('target-file').addEventListener('change', updateApplyButtonLabel);

function renderAll(state) {
  STATE = state;
  const repo = state.repo || {};
  document.getElementById('repo-path').textContent = repo.path || '';
  document.getElementById('git-head').textContent = (repo.branch || 'HEAD') + ' @ ' + (repo.head_sha || '---');
  document.getElementById('runner-badge').textContent = repo.detected_runner || 'heuristic';

  const counts = state.counts || {};
  document.getElementById('kpi-promoted').textContent = counts.promoted || 0;
  document.getElementById('kpi-episodes').textContent = (counts.episodes || 0) + ' struggle episodes ingested';
  document.getElementById('kpi-pruned').textContent = counts.pruned || 0;
  document.getElementById('kpi-blocked').textContent = counts.blocked_or_rejected || 0;
  document.getElementById('kpi-blocked-sub').textContent =
    (counts.blocked || 0) + ' shield blocked · ' + (counts.rejected || 0) + ' sandbox rejected';

  const budget = state.budget || { used_tokens: 0, token_cap: 2000, percent: 0, active_count: 0 };
  document.getElementById('kpi-budget').textContent =
    budget.used_tokens.toLocaleString() + ' / ' + budget.token_cap.toLocaleString() + ' tokens';
  const bar = document.getElementById('kpi-budget-bar');
  bar.style.width = Math.min(100, budget.percent) + '%';
  bar.className = 'gauge-fill' + (budget.percent >= 90 ? ' crit' : (budget.percent >= 75 ? ' warn' : ''));
  document.getElementById('kpi-budget-sub').textContent = budget.active_count + ' active skills in brain';

  const latest = state.latest_run;
  document.getElementById('run-meta').textContent = latest
    ? 'Latest run: ' + (latest.id || '') + ' (' + (latest.runner || 'auto') + ')'
    : 'No CI runs recorded yet';

  document.getElementById('count-diff').textContent = (state.actions || []).length;
  document.getElementById('count-bench').textContent = (state.benches || []).length;
  document.getElementById('count-brain').textContent = budget.active_count;

  renderDiff(state.actions || []);
  renderBenches(state.benches || []);
  renderBrain(state.skills || []);
}

function renderDiff(actions) {
  const el = document.getElementById('diff-list');
  if (!actions.length) {
    el.innerHTML = '<div class="empty">No CI actions yet. Click <strong>Run CI Now</strong> to audit memory and evaluate candidates.</div>';
    return;
  }
  const order = { learn: 0, prune: 1, block: 2, reject: 3 };
  const sorted = [...actions].sort((a, b) => (order[a.action_type] ?? 9) - (order[b.action_type] ?? 9));
  el.innerHTML = sorted.map(a => {
    const selectable = (a.action_type === 'learn' || a.action_type === 'prune') && !a.applied;
    const checked = selectable ? 'checked' : '';
    const disabled = selectable ? '' : 'disabled';
    return `
      <article class="card type-${esc(a.action_type)}">
        <div class="card-head">
          <div class="card-title-row">
            <input type="checkbox" class="card-check" data-action-id="${esc(a.id)}" data-skill-id="${esc(a.skill_id || '')}" data-action-type="${esc(a.action_type)}" ${checked} ${disabled} />
            ${badgeForAction(a.action_type)}
            ${a.applied ? '<span class="badge badge-applied">APPLIED</span>' : ''}
            <span class="card-title">${esc(a.title || a.id)}</span>
          </div>
          <span class="pill">${esc(a.id)}</span>
        </div>
        <div class="card-reason">${esc(a.reason || '')}</div>
        ${renderProof(a.proof)}
      </article>
    `;
  }).join('');
}

function selectAllPending(val) {
  document.querySelectorAll('.card-check:not(:disabled)').forEach(cb => { cb.checked = val; });
}

function renderBenches(benches) {
  const el = document.getElementById('bench-list');
  if (!benches.length) {
    el.innerHTML = '<div class="empty">No paired A/B benchmarks yet. Launch one above or run <code>python3 mem_ci.py bench</code>.</div>';
    return;
  }
  el.innerHTML = benches.map(b => {
    const maxSec = Math.max(0.01, Number(b.before_sec || 0), Number(b.after_sec || 0));
    const maxTok = Math.max(1, Number(b.before_tokens || 0), Number(b.after_tokens || 0));
    const bSecPct = Math.round((Number(b.before_sec || 0) / maxSec) * 100);
    const aSecPct = Math.round((Number(b.after_sec || 0) / maxSec) * 100);
    const bTokPct = Math.round((Number(b.before_tokens || 0) / maxTok) * 100);
    const aTokPct = Math.round((Number(b.after_tokens || 0) / maxTok) * 100);
    const errDelta = Number(b.after_errors || 0) - Number(b.before_errors || 0);
    const tokDelta = Number(b.after_tokens || 0) - Number(b.before_tokens || 0);
    const secDelta = Number(b.after_sec || 0) - Number(b.before_sec || 0);
    return `
      <article class="bench-card">
        <div class="bench-header">
          <div>
            <div class="card-title">${esc(b.task_prompt)}</div>
            <div class="brand-sub" style="margin-top:4px;">verify: <code>${esc(b.verify_cmd)}</code></div>
          </div>
          <div class="meta-pills">
            <span class="pill">runner: <strong>${esc(b.runner)}</strong></span>
            <span class="badge ${b.before_pass ? 'badge-learn' : 'badge-reject'}">Before: ${b.before_pass ? 'PASS' : 'FAIL'}</span>
            <span class="badge ${b.after_pass ? 'badge-learn' : 'badge-reject'}">After: ${b.after_pass ? 'PASS' : 'FAIL'}</span>
          </div>
        </div>
        <div class="delta-strip">
          <span class="delta-chip ${errDelta <= 0 ? 'delta-good' : 'delta-bad'}">Errors: ${esc(b.before_errors)} &rarr; ${esc(b.after_errors)} (${errDelta >= 0 ? '+' : ''}${errDelta})</span>
          <span class="delta-chip">Turns: ${esc(b.before_turns)} &rarr; ${esc(b.after_turns)}</span>
          <span class="delta-chip ${tokDelta <= 0 ? 'delta-good' : 'delta-bad'}">Tokens: ${tokDelta >= 0 ? '+' : ''}${tokDelta.toLocaleString()}</span>
          <span class="delta-chip ${secDelta <= 0 ? 'delta-good' : 'delta-bad'}">Time: ${secDelta >= 0 ? '+' : ''}${secDelta.toFixed(2)}s</span>
        </div>
        <div class="bench-metrics">
          <div class="bar-group">
            <div class="bar-title"><span>Wall-Clock Duration</span><span>seconds</span></div>
            <div class="bar-row">
              <span>Before</span>
              <div class="bar-track"><div class="bar-before" style="width:${bSecPct}%"></div></div>
              <span style="text-align:right">${Number(b.before_sec || 0).toFixed(2)}s</span>
            </div>
            <div class="bar-row">
              <span>After</span>
              <div class="bar-track"><div class="bar-after" style="width:${aSecPct}%"></div></div>
              <span style="text-align:right">${Number(b.after_sec || 0).toFixed(2)}s</span>
            </div>
          </div>
          <div class="bar-group">
            <div class="bar-title"><span>Token Usage</span><span>tokens</span></div>
            <div class="bar-row">
              <span>Before</span>
              <div class="bar-track"><div class="bar-before" style="width:${bTokPct}%"></div></div>
              <span style="text-align:right">${Number(b.before_tokens || 0).toLocaleString()}</span>
            </div>
            <div class="bar-row">
              <span>After</span>
              <div class="bar-track"><div class="bar-after" style="width:${aTokPct}%"></div></div>
              <span style="text-align:right">${Number(b.after_tokens || 0).toLocaleString()}</span>
            </div>
          </div>
        </div>
        <details>
          <summary>Before (Control) Log</summary>
          <pre>${esc(b.before_log || '(empty)')}</pre>
        </details>
        <details>
          <summary>After (Treatment with mem-ci) Log</summary>
          <pre>${esc(b.after_log || '(empty)')}</pre>
        </details>
      </article>
    `;
  }).join('');
}

function setBrainFilter(f) {
  BRAIN_FILTER = f;
  if (STATE) renderBrain(STATE.skills || []);
}

function renderBrain(skills) {
  const el = document.getElementById('brain-list');
  const filtered = skills.filter(s => {
    if (BRAIN_FILTER === 'active') return s.status === 'active';
    if (BRAIN_FILTER === 'pinned') return Boolean(s.pinned);
    return true;
  });
  document.getElementById('brain-summary').textContent = filtered.length + ' / ' + skills.length + ' skills';
  if (!filtered.length) {
    el.innerHTML = '<div class="empty">No skills match the current filter.</div>';
    return;
  }
  el.innerHTML = filtered.map(s => {
    const isActive = s.status === 'active';
    const nextStatus = isActive ? 'pruned' : 'active';
    return `
      <article class="skill-card ${isActive ? '' : 'inactive'}">
        <div style="flex:1;min-width:0;">
          <div class="card-title-row">
            <span class="badge ${isActive ? 'badge-learn' : 'badge-prune'}">${esc(s.status)}</span>
            ${s.pinned ? '<span class="badge badge-pin">PINNED</span>' : ''}
            <span class="card-title">${esc(s.trigger_text)}</span>
          </div>
          <div style="margin-top:8px;color:#cbd5e1;">${esc(s.rule_text)}</div>
          <div class="skill-meta">
            <span>${esc(s.token_cost)} tokens</span>
            ${s.verify_cmd ? '<span>verify: <code>' + esc(s.verify_cmd) + '</code></span>' : ''}
            ${s.last_verified_sha ? '<span>sha: ' + esc(String(s.last_verified_sha).slice(0, 8)) + '</span>' : ''}
            ${(s.files && s.files.length) ? '<span>files: ' + esc(s.files.join(', ')) + '</span>' : ''}
          </div>
        </div>
        <div class="skill-actions">
          <button class="btn btn-sm" onclick="toggleSkill('${esc(s.id)}', '${esc(s.status)}', ${!s.pinned})">
            ${s.pinned ? 'Unpin' : 'Pin'}
          </button>
          <button class="btn btn-sm ${isActive ? 'btn-danger' : 'btn-success'}" onclick="toggleSkill('${esc(s.id)}', '${nextStatus}', ${Boolean(s.pinned)})">
            ${isActive ? 'Archive' : 'Restore'}
          </button>
        </div>
      </article>
    `;
  }).join('');
}

async function api(method, path, body) {
  const opts = { method, headers: { 'Content-Type': 'application/json' } };
  if (body !== undefined) opts.body = JSON.stringify(body);
  const res = await fetch(path, opts);
  const data = await res.json();
  if (!res.ok || data.ok === false) {
    throw new Error(data.error || ('HTTP ' + res.status));
  }
  return data;
}

async function loadState() {
  try {
    const state = await api('GET', '/api/state');
    renderAll(state);
  } catch (err) {
    toast('Failed to load state: ' + err.message, 'err');
  }
}

async function runCINow() {
  const btn = document.getElementById('btn-run-ci');
  btn.disabled = true;
  btn.textContent = 'Running CI...';
  try {
    const res = await api('POST', '/api/run', { runner: 'auto' });
    if (res.state) renderAll(res.state); else await loadState();
    toast('CI pipeline completed.', 'ok');
  } catch (err) {
    toast('CI run failed: ' + err.message, 'err');
  } finally {
    btn.disabled = false;
    btn.textContent = 'Run CI Now';
  }
}

async function applySelected() {
  const target = document.getElementById('target-file').value;
  const checked = [...document.querySelectorAll('.card-check:checked')];
  const actionIds = checked.map(c => c.dataset.actionId).filter(Boolean);
  const skillIds = checked.filter(c => c.dataset.actionType === 'learn').map(c => c.dataset.skillId).filter(Boolean);
  const btn = document.getElementById('btn-apply');
  btn.disabled = true;
  try {
    const res = await api('POST', '/api/apply', {
      target,
      action_ids: actionIds,
      skill_ids: skillIds.length ? skillIds : null,
    });
    if (res.state) renderAll(res.state); else await loadState();
    toast('Applied selected memory updates to ' + target, 'ok');
  } catch (err) {
    toast('Apply failed: ' + err.message, 'err');
  } finally {
    btn.disabled = false;
  }
}

async function rollbackMemory() {
  const target = document.getElementById('target-file').value;
  try {
    const res = await api('POST', '/api/rollback', { target });
    if (res.state) renderAll(res.state); else await loadState();
    toast('Rolled back ' + target + ' from backup.', 'ok');
  } catch (err) {
    toast('Rollback failed: ' + err.message, 'err');
  }
}

async function toggleSkill(skillId, status, pinned) {
  try {
    const res = await api('POST', '/api/skill/toggle', { skill_id: skillId, status, pinned });
    if (res.state) renderAll(res.state); else await loadState();
    toast('Updated skill ' + skillId, 'ok');
  } catch (err) {
    toast('Update failed: ' + err.message, 'err');
  }
}

async function runBenchmark() {
  const task = document.getElementById('bench-task').value.trim();
  const verify = document.getElementById('bench-verify').value.trim();
  const runner = document.getElementById('bench-runner').value;
  const target = document.getElementById('target-file').value;
  if (!task || !verify) {
    toast('Provide both Task Prompt and Verify Command.', 'err');
    return;
  }
  const btn = document.getElementById('btn-run-bench');
  btn.disabled = true;
  btn.textContent = 'Benchmarking...';
  try {
    const res = await api('POST', '/api/bench', {
      task_prompt: task,
      verify_cmd: verify,
      runner,
      target_file: target,
    });
    if (res.state) renderAll(res.state); else await loadState();
    toast('Paired A/B benchmark finished.', 'ok');
  } catch (err) {
    toast('Benchmark failed: ' + err.message, 'err');
  } finally {
    btn.disabled = false;
    btn.textContent = 'Run A/B Bench';
  }
}

loadState();
</script>
</body>
</html>
"""


class MemCIHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], handler_cls: type[BaseHTTPRequestHandler], db: Any, repo_path: Path):
        self.db = db
        self.repo_path = Path(repo_path).resolve()
        super().__init__(server_address, handler_cls)


class MemCIRequestHandler(BaseHTTPRequestHandler):
    server: MemCIHTTPServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # Keep stdout/stderr clean during CLI & test runs.
        return

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, indent=2, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _send_html(self, status: int, html: str) -> None:
        raw = html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        if not raw:
            return {}
        try:
            parsed = json.loads(raw.decode("utf-8"))
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON body: {exc}") from exc

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        try:
            if path in ("/", "/index.html"):
                self._send_html(HTTPStatus.OK, INDEX_HTML)
                return
            if path == "/api/state":
                payload = _build_state_payload(self.server.db, self.server.repo_path)
                self._send_json(HTTPStatus.OK, payload)
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Not found: {path}"})
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)})

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        try:
            body = self._read_json_body()
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            return

        try:
            if path == "/api/run":
                self._handle_run(body)
            elif path == "/api/apply":
                self._handle_apply(body)
            elif path == "/api/rollback":
                self._handle_rollback(body)
            elif path == "/api/skill/toggle":
                self._handle_skill_toggle(body)
            elif path == "/api/bench":
                self._handle_bench(body)
            else:
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Not found: {path}"})
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)})

    def _handle_run(self, body: dict[str, Any]) -> None:
        from memci.dream import run_ci_pipeline

        summary = _call_compat(
            run_ci_pipeline,
            db=self.server.db,
            repo_path=self.server.repo_path,
            runner_name=str(body.get("runner", "auto")),
            max_episodes=int(body.get("max_episodes", 5)),
            token_cap=int(body.get("token_cap", DEFAULT_TOKEN_CAP)),
            run_replay=bool(body.get("run_replay", False)),
        )
        state = _build_state_payload(self.server.db, self.server.repo_path)
        self._send_json(HTTPStatus.OK, {"ok": True, "summary": _serialize(summary), "state": state})

    def _handle_apply(self, body: dict[str, Any]) -> None:
        from memci.apply import apply_to_file

        repo_path = self.server.repo_path
        repo_str = str(repo_path)
        target_name = str(body.get("target") or body.get("target_name") or "CLAUDE.md")
        raw_skills = _call_compat(self.server.db.list_skills, repo_path=repo_str) or []
        all_skills = [_to_skill_obj(s, repo_str) for s in raw_skills]
        active_skills = [s for s in all_skills if s.status == "active"]

        req_skill_ids = body.get("skill_ids")
        req_action_ids = body.get("action_ids")

        latest_run = _serialize(_call_compat(self.server.db.get_latest_run, repo_path=repo_str))
        latest_run_id = latest_run.get("id") if isinstance(latest_run, dict) else None
        raw_actions = (
            _serialize(_call_compat(self.server.db.list_actions, run_id=latest_run_id, repo_path=repo_str))
            if latest_run_id
            else _serialize(_call_compat(self.server.db.list_actions, repo_path=repo_str))
        ) or []

        if isinstance(req_skill_ids, list) and len(req_skill_ids) > 0:
            wanted = set(str(x) for x in req_skill_ids)
            selected_skills = [s for s in active_skills if s.id in wanted]
            # Keep pinned active skills too so pinned rules are never accidentally dropped
            for s in active_skills:
                if s.pinned and s.id not in wanted:
                    selected_skills.append(s)
        else:
            selected_skills = active_skills

        pruned_lines: list[str] = []
        if isinstance(body.get("pruned_lines"), list):
            pruned_lines = [str(x) for x in body["pruned_lines"] if str(x).strip()]
        else:
            action_id_set = set(str(x) for x in req_action_ids) if isinstance(req_action_ids, list) else None
            for act in raw_actions:
                if act.get("action_type") == "prune":
                    if action_id_set is None or str(act.get("id")) in action_id_set:
                        line = _extract_pruned_line(act)
                        if line:
                            pruned_lines.append(line)

        result = _call_compat(
            apply_to_file,
            repo_path=repo_path,
            skills=selected_skills,
            target_name=target_name,
            pruned_lines=pruned_lines or None,
        )

        if isinstance(req_action_ids, list):
            applied_ids = [str(x) for x in req_action_ids if str(x)]
        else:
            applied_ids = [
                str(a["id"])
                for a in raw_actions
                if a.get("action_type") in ("learn", "prune") and not a.get("applied")
            ]

        if applied_ids and hasattr(self.server.db, "mark_actions_applied"):
            self.server.db.mark_actions_applied(applied_ids)

        state = _build_state_payload(self.server.db, repo_path)
        self._send_json(
            HTTPStatus.OK,
            {
                "ok": True,
                "result": _serialize(result),
                "applied_actions": applied_ids,
                "state": state,
            },
        )

    def _handle_rollback(self, body: dict[str, Any]) -> None:
        from memci.apply import rollback_file

        target_name = str(body.get("target") or body.get("target_name") or "CLAUDE.md")
        result = _call_compat(
            rollback_file,
            repo_path=self.server.repo_path,
            target_name=target_name,
        )
        res_dict = _serialize(result)
        ok = True
        if isinstance(res_dict, dict) and res_dict.get("ok") is False:
            ok = False
        if isinstance(res_dict, dict) and res_dict.get("restored") is False:
            ok = False
        state = _build_state_payload(self.server.db, self.server.repo_path)
        status_code = HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST
        self._send_json(
            status_code,
            {
                "ok": ok,
                "error": (res_dict.get("error") or res_dict.get("message")) if not ok and isinstance(res_dict, dict) else None,
                "result": res_dict,
                "state": state,
            },
        )

    def _handle_skill_toggle(self, body: dict[str, Any]) -> None:
        skill_id = str(body.get("skill_id") or "").strip()
        if not skill_id:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "skill_id is required"})
            return
        status = body.get("status")
        pinned = body.get("pinned")
        if status is None:
            # Preserve existing status if caller only toggled pinned
            existing = _call_compat(self.server.db.list_skills, repo_path=str(self.server.repo_path)) or []
            status = "active"
            for item in existing:
                item_dict = _serialize(item)
                if isinstance(item_dict, dict) and str(item_dict.get("id")) == skill_id:
                    status = str(item_dict.get("status") or "active")
                    break

        kwargs: dict[str, Any] = {"status": str(status)}
        if pinned is not None:
            kwargs["pinned"] = bool(pinned)

        sig = inspect.signature(self.server.db.update_skill_status)
        if "skill_id" in sig.parameters:
            _call_compat(self.server.db.update_skill_status, skill_id=skill_id, **kwargs)
        else:
            pos: list[Any] = [skill_id, str(status)]
            _call_compat(
                self.server.db.update_skill_status,
                *pos,
                **({"pinned": bool(pinned)} if pinned is not None else {}),
            )

        state = _build_state_payload(self.server.db, self.server.repo_path)
        self._send_json(HTTPStatus.OK, {"ok": True, "skill_id": skill_id, "state": state})

    def _handle_bench(self, body: dict[str, Any]) -> None:
        from memci.bench import run_ab_benchmark

        task_prompt = str(body.get("task_prompt") or body.get("task") or "").strip()
        verify_cmd = str(body.get("verify_cmd") or body.get("verify") or "").strip()
        if not task_prompt or not verify_cmd:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "error": "task_prompt and verify_cmd are required"},
            )
            return

        runner_name = str(body.get("runner") or body.get("runner_name") or "auto")
        target_file = str(body.get("target_file") or body.get("target") or "CLAUDE.md")
        repo_str = str(self.server.repo_path)
        raw_skills = _call_compat(self.server.db.list_skills, repo_path=repo_str) or []
        active_skills = [
            s for s in (_to_skill_obj(item, repo_str) for item in raw_skills) if s.status == "active"
        ]

        bench = _call_compat(
            run_ab_benchmark,
            db=self.server.db,
            repo_path=self.server.repo_path,
            task_prompt=task_prompt,
            verify_cmd=verify_cmd,
            skills=active_skills,
            runner_name=runner_name,
            target_file=target_file,
        )
        state = _build_state_payload(self.server.db, self.server.repo_path)
        self._send_json(HTTPStatus.OK, {"ok": True, "bench": _serialize(bench), "state": state})


def create_server(
    db: Any,
    repo_path: Path,
    host: str = "127.0.0.1",
    port: int = 7337,
) -> ThreadingHTTPServer:
    """Create and bind a ThreadingHTTPServer for the mem-ci Web UI."""
    return MemCIHTTPServer((host, int(port)), MemCIRequestHandler, db=db, repo_path=Path(repo_path))


def serve_ui(
    db: Any,
    repo_path: Path,
    host: str = "127.0.0.1",
    port: int = 7337,
    open_browser: bool = False,
) -> None:
    """Start the mem-ci Web UI server and block until interrupted."""
    server = create_server(db=db, repo_path=repo_path, host=host, port=port)
    actual_host, actual_port = server.server_address[:2]
    url = f"http://{actual_host}:{actual_port}"
    print(f"mem-ci Web UI listening at {url}  (repo: {Path(repo_path).resolve()})")
    print("Press Ctrl+C to stop.")
    if open_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping mem-ci Web UI...")
    finally:
        server.server_close()
