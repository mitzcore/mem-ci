"""SQLite persistence layer for mem-ci (~/.memci/brain.db)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import threading
from typing import Any
import uuid

from memci.models import BenchResult, CIAction, Episode, Skill, utc_now_iso

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS sleep_runs (
    id TEXT PRIMARY KEY,
    repo_path TEXT NOT NULL,
    repo_head_sha TEXT NOT NULL,
    runner TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'running',
    episodes_scanned INTEGER NOT NULL DEFAULT 0,
    skills_promoted INTEGER NOT NULL DEFAULT 0,
    rules_pruned INTEGER NOT NULL DEFAULT 0,
    skills_rejected INTEGER NOT NULL DEFAULT 0,
    poisoning_blocked INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS episodes (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    source TEXT NOT NULL,
    session_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    summary TEXT NOT NULL,
    turns_wasted INTEGER NOT NULL DEFAULT 0,
    failed_cmds INTEGER NOT NULL DEFAULT 0,
    tokens_burned INTEGER NOT NULL DEFAULT 0,
    files_json TEXT NOT NULL DEFAULT '[]',
    failed_command TEXT NOT NULL DEFAULT '',
    working_command TEXT NOT NULL DEFAULT '',
    trace_excerpt TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS skills (
    id TEXT PRIMARY KEY,
    repo_path TEXT NOT NULL,
    trigger_text TEXT NOT NULL,
    rule_text TEXT NOT NULL,
    verify_cmd TEXT NOT NULL DEFAULT '',
    files_json TEXT NOT NULL DEFAULT '[]',
    token_cost INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'active',
    hit_count INTEGER NOT NULL DEFAULT 0,
    pinned INTEGER NOT NULL DEFAULT 0,
    created_run_id TEXT NOT NULL DEFAULT '',
    last_verified_sha TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ci_actions (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    action_type TEXT NOT NULL,
    skill_id TEXT NOT NULL DEFAULT '',
    episode_id TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL,
    reason TEXT NOT NULL,
    proof_json TEXT NOT NULL DEFAULT '{}',
    applied INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS bench_runs (
    id TEXT PRIMARY KEY,
    repo_path TEXT NOT NULL,
    task_prompt TEXT NOT NULL,
    verify_cmd TEXT NOT NULL,
    runner TEXT NOT NULL,
    before_pass INTEGER NOT NULL,
    before_turns INTEGER NOT NULL,
    before_errors INTEGER NOT NULL,
    before_tokens INTEGER NOT NULL,
    before_sec REAL NOT NULL,
    after_pass INTEGER NOT NULL,
    after_turns INTEGER NOT NULL,
    after_errors INTEGER NOT NULL,
    after_tokens INTEGER NOT NULL,
    after_sec REAL NOT NULL,
    before_log TEXT NOT NULL DEFAULT '',
    after_log TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_sleep_runs_repo ON sleep_runs (repo_path, started_at);
CREATE INDEX IF NOT EXISTS idx_episodes_run ON episodes (run_id);
CREATE INDEX IF NOT EXISTS idx_skills_repo_status ON skills (repo_path, status);
CREATE INDEX IF NOT EXISTS idx_ci_actions_run ON ci_actions (run_id);
CREATE INDEX IF NOT EXISTS idx_bench_runs_repo ON bench_runs (repo_path, created_at);
"""


def _load_json_list(raw: str | None) -> list[str]:
    if not raw:
        return []
    try:
        data = json.loads(raw)
        if isinstance(data, list):
            return [str(item) for item in data]
    except (ValueError, TypeError):
        pass
    return []


def _load_json_dict(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            return data
    except (ValueError, TypeError):
        pass
    return {}


class MemDB:
    """Thread-safe local SQLite store for mem-ci runs, episodes, skills, actions, and benchmarks."""

    def __init__(self, db_path: Path | None = None) -> None:
        if db_path is None:
            raw = os.environ.get("MEMCI_DB", os.path.expanduser("~/.memci/brain.db"))
            resolved = Path(raw).expanduser()
        else:
            resolved = Path(db_path).expanduser()

        self.db_path: Path = resolved
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)

        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._closed = False

        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.executescript(_SCHEMA_SQL)
            self._conn.commit()

    def __enter__(self) -> "MemDB":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    # ------------------------------------------------------------------
    # Sleep / CI runs
    # ------------------------------------------------------------------

    def create_run(self, repo_path: str, repo_head_sha: str, runner: str) -> str:
        run_id = f"run_{uuid.uuid4().hex[:10]}"
        started_at = utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO sleep_runs (
                    id, repo_path, repo_head_sha, runner, started_at, finished_at, status
                ) VALUES (?, ?, ?, ?, ?, '', 'running')
                """,
                (run_id, str(repo_path), str(repo_head_sha), str(runner), started_at),
            )
            self._conn.commit()
        return run_id

    def finish_run(
        self,
        run_id: str,
        *,
        episodes_scanned: int,
        skills_promoted: int,
        rules_pruned: int,
        skills_rejected: int,
        poisoning_blocked: int,
        status: str = "completed",
    ) -> None:
        finished_at = utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                UPDATE sleep_runs
                SET finished_at = ?,
                    status = ?,
                    episodes_scanned = ?,
                    skills_promoted = ?,
                    rules_pruned = ?,
                    skills_rejected = ?,
                    poisoning_blocked = ?
                WHERE id = ?
                """,
                (
                    finished_at,
                    status,
                    int(episodes_scanned),
                    int(skills_promoted),
                    int(rules_pruned),
                    int(skills_rejected),
                    int(poisoning_blocked),
                    run_id,
                ),
            )
            self._conn.commit()

    def get_latest_run(self, repo_path: str | None = None) -> dict[str, Any] | None:
        with self._lock:
            if repo_path is not None:
                row = self._conn.execute(
                    """
                    SELECT * FROM sleep_runs
                    WHERE repo_path = ?
                    ORDER BY started_at DESC, rowid DESC
                    LIMIT 1
                    """,
                    (str(repo_path),),
                ).fetchone()
            else:
                row = self._conn.execute(
                    """
                    SELECT * FROM sleep_runs
                    ORDER BY started_at DESC, rowid DESC
                    LIMIT 1
                    """
                ).fetchone()
        return dict(row) if row is not None else None

    def list_runs(self, repo_path: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            if repo_path is not None:
                rows = self._conn.execute(
                    """
                    SELECT * FROM sleep_runs
                    WHERE repo_path = ?
                    ORDER BY started_at DESC, rowid DESC
                    LIMIT ?
                    """,
                    (str(repo_path), int(limit)),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT * FROM sleep_runs
                    ORDER BY started_at DESC, rowid DESC
                    LIMIT ?
                    """,
                    (int(limit),),
                ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Episodes
    # ------------------------------------------------------------------

    def save_episode(self, ep: Episode) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO episodes (
                    id, run_id, source, session_id, kind, summary,
                    turns_wasted, failed_cmds, tokens_burned, files_json,
                    failed_command, working_command, trace_excerpt
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ep.id,
                    ep.run_id,
                    ep.source,
                    ep.session_id,
                    ep.kind,
                    ep.summary,
                    int(ep.turns_wasted),
                    int(ep.failed_cmds),
                    int(ep.tokens_burned),
                    json.dumps(list(ep.files)),
                    ep.failed_command,
                    ep.working_command,
                    ep.trace_excerpt,
                ),
            )
            self._conn.commit()

    def list_episodes(self, run_id: str | None = None, limit: int = 50) -> list[Episode]:
        with self._lock:
            if run_id is not None:
                rows = self._conn.execute(
                    """
                    SELECT * FROM episodes
                    WHERE run_id = ?
                    ORDER BY (failed_cmds * 10000 + turns_wasted * 2000 + tokens_burned) DESC, rowid DESC
                    LIMIT ?
                    """,
                    (run_id, int(limit)),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT * FROM episodes
                    ORDER BY (failed_cmds * 10000 + turns_wasted * 2000 + tokens_burned) DESC, rowid DESC
                    LIMIT ?
                    """,
                    (int(limit),),
                ).fetchall()

        return [
            Episode(
                id=row["id"],
                run_id=row["run_id"],
                source=row["source"],
                session_id=row["session_id"],
                kind=row["kind"],
                summary=row["summary"],
                turns_wasted=int(row["turns_wasted"]),
                failed_cmds=int(row["failed_cmds"]),
                tokens_burned=int(row["tokens_burned"]),
                files=_load_json_list(row["files_json"]),
                failed_command=row["failed_command"],
                working_command=row["working_command"],
                trace_excerpt=row["trace_excerpt"],
            )
            for row in rows
        ]

    # ------------------------------------------------------------------
    # Skills
    # ------------------------------------------------------------------

    def upsert_skill(self, skill: Skill) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO skills (
                    id, repo_path, trigger_text, rule_text, verify_cmd,
                    files_json, token_cost, status, hit_count, pinned,
                    created_run_id, last_verified_sha, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    skill.id,
                    str(skill.repo_path),
                    skill.trigger_text,
                    skill.rule_text,
                    skill.verify_cmd,
                    json.dumps(list(skill.files)),
                    int(skill.token_cost),
                    skill.status,
                    int(skill.hit_count),
                    1 if skill.pinned else 0,
                    skill.created_run_id,
                    skill.last_verified_sha,
                    skill.created_at,
                ),
            )
            self._conn.commit()

    def list_skills(
        self, repo_path: str | None = None, status: str | None = None
    ) -> list[Skill]:
        clauses: list[str] = []
        params: list[Any] = []
        if repo_path is not None:
            clauses.append("repo_path = ?")
            params.append(str(repo_path))
        if status is not None:
            clauses.append("status = ?")
            params.append(status)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT * FROM skills
            {where_sql}
            ORDER BY pinned DESC, hit_count DESC, created_at DESC, rowid DESC
        """
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()

        return [
            Skill(
                id=row["id"],
                repo_path=row["repo_path"],
                trigger_text=row["trigger_text"],
                rule_text=row["rule_text"],
                verify_cmd=row["verify_cmd"],
                files=_load_json_list(row["files_json"]),
                token_cost=int(row["token_cost"]),
                status=row["status"],
                hit_count=int(row["hit_count"]),
                pinned=bool(row["pinned"]),
                created_run_id=row["created_run_id"],
                last_verified_sha=row["last_verified_sha"],
                created_at=row["created_at"],
            )
            for row in rows
        ]

    def update_skill_status(
        self, skill_id: str, status: str, pinned: bool | None = None
    ) -> None:
        with self._lock:
            if pinned is None:
                self._conn.execute(
                    "UPDATE skills SET status = ? WHERE id = ?",
                    (status, skill_id),
                )
            else:
                self._conn.execute(
                    "UPDATE skills SET status = ?, pinned = ? WHERE id = ?",
                    (status, 1 if pinned else 0, skill_id),
                )
            self._conn.commit()

    # ------------------------------------------------------------------
    # CI Actions
    # ------------------------------------------------------------------

    def save_action(self, action: CIAction) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO ci_actions (
                    id, run_id, action_type, skill_id, episode_id,
                    title, reason, proof_json, applied
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    action.id,
                    action.run_id,
                    action.action_type,
                    action.skill_id,
                    action.episode_id,
                    action.title,
                    action.reason,
                    json.dumps(action.proof if isinstance(action.proof, dict) else {}),
                    1 if action.applied else 0,
                ),
            )
            self._conn.commit()

    def list_actions(self, run_id: str | None = None) -> list[CIAction]:
        with self._lock:
            if run_id is not None:
                rows = self._conn.execute(
                    "SELECT * FROM ci_actions WHERE run_id = ? ORDER BY rowid ASC",
                    (run_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM ci_actions ORDER BY rowid ASC"
                ).fetchall()

        return [
            CIAction(
                id=row["id"],
                run_id=row["run_id"],
                action_type=row["action_type"],
                skill_id=row["skill_id"],
                episode_id=row["episode_id"],
                title=row["title"],
                reason=row["reason"],
                proof=_load_json_dict(row["proof_json"]),
                applied=bool(row["applied"]),
            )
            for row in rows
        ]

    def mark_actions_applied(self, action_ids: list[str]) -> None:
        if not action_ids:
            return
        placeholders = ",".join("?" for _ in action_ids)
        with self._lock:
            self._conn.execute(
                f"UPDATE ci_actions SET applied = 1 WHERE id IN ({placeholders})",
                list(action_ids),
            )
            self._conn.commit()

    # ------------------------------------------------------------------
    # Benchmarks
    # ------------------------------------------------------------------

    def save_bench(self, bench: BenchResult) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO bench_runs (
                    id, repo_path, task_prompt, verify_cmd, runner,
                    before_pass, before_turns, before_errors, before_tokens, before_sec,
                    after_pass, after_turns, after_errors, after_tokens, after_sec,
                    before_log, after_log, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    bench.id,
                    str(bench.repo_path),
                    bench.task_prompt,
                    bench.verify_cmd,
                    bench.runner,
                    1 if bench.before_pass else 0,
                    int(bench.before_turns),
                    int(bench.before_errors),
                    int(bench.before_tokens),
                    float(bench.before_sec),
                    1 if bench.after_pass else 0,
                    int(bench.after_turns),
                    int(bench.after_errors),
                    int(bench.after_tokens),
                    float(bench.after_sec),
                    bench.before_log,
                    bench.after_log,
                    bench.created_at,
                ),
            )
            self._conn.commit()

    def list_benches(
        self, repo_path: str | None = None, limit: int = 20
    ) -> list[BenchResult]:
        with self._lock:
            if repo_path is not None:
                rows = self._conn.execute(
                    """
                    SELECT * FROM bench_runs
                    WHERE repo_path = ?
                    ORDER BY created_at DESC, rowid DESC
                    LIMIT ?
                    """,
                    (str(repo_path), int(limit)),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT * FROM bench_runs
                    ORDER BY created_at DESC, rowid DESC
                    LIMIT ?
                    """,
                    (int(limit),),
                ).fetchall()

        return [
            BenchResult(
                id=row["id"],
                repo_path=row["repo_path"],
                task_prompt=row["task_prompt"],
                verify_cmd=row["verify_cmd"],
                runner=row["runner"],
                before_pass=bool(row["before_pass"]),
                before_turns=int(row["before_turns"]),
                before_errors=int(row["before_errors"]),
                before_tokens=int(row["before_tokens"]),
                before_sec=float(row["before_sec"]),
                after_pass=bool(row["after_pass"]),
                after_turns=int(row["after_turns"]),
                after_errors=int(row["after_errors"]),
                after_tokens=int(row["after_tokens"]),
                after_sec=float(row["after_sec"]),
                before_log=row["before_log"],
                after_log=row["after_log"],
                created_at=row["created_at"],
            )
            for row in rows
        ]

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._conn.close()
                self._closed = True
