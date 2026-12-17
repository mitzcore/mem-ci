"""Shared dataclasses, token estimator, and constants for mem-ci."""

from __future__ import annotations

from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
import hashlib
import math
from typing import Any

DEFAULT_TOKEN_CAP = 2000
MAX_SKILL_TOKENS = 140
MANAGED_START = "<!-- MEM-CI:START"
MANAGED_END = "<!-- MEM-CI:END -->"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def estimate_tokens(text: str) -> int:
    """Fast deterministic token estimate (~3.8 chars/token for mixed prose+code)."""
    if not text:
        return 0
    return max(1, math.ceil(len(text) / 3.8))


def stable_id(prefix: str, *parts: str) -> str:
    h = hashlib.sha1("::".join(parts).encode("utf-8", errors="ignore")).hexdigest()[:10]
    return f"{prefix}_{h}"


@dataclass
class Episode:
    id: str
    run_id: str
    source: str  # "claude" | "codex" | "demo"
    session_id: str
    kind: str  # "cmd_fail_chain" | "file_thrash" | "user_correction" | "high_waste"
    summary: str
    turns_wasted: int = 0
    failed_cmds: int = 0
    tokens_burned: int = 0
    files: list[str] = field(default_factory=list)
    failed_command: str = ""
    working_command: str = ""
    trace_excerpt: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Skill:
    id: str
    repo_path: str
    trigger_text: str
    rule_text: str
    verify_cmd: str = ""
    files: list[str] = field(default_factory=list)
    token_cost: int = 0
    status: str = "active"  # "active" | "pruned" | "rejected" | "blocked" | "candidate"
    hit_count: int = 0
    pinned: bool = False
    created_run_id: str = ""
    last_verified_sha: str = ""
    created_at: str = field(default_factory=utc_now_iso)

    def __post_init__(self) -> None:
        if self.token_cost <= 0:
            self.token_cost = estimate_tokens(f"{self.trigger_text}: {self.rule_text}")

    def render_markdown_line(self) -> str:
        line = f"- **{self.trigger_text}:** {self.rule_text}"
        if self.verify_cmd:
            line += f" *(verified: `{self.verify_cmd}`)*"
        return line

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class CIAction:
    id: str
    run_id: str
    action_type: str  # "learn" | "prune" | "reject" | "block"
    skill_id: str
    episode_id: str
    title: str
    reason: str
    proof: dict[str, Any] = field(default_factory=dict)
    applied: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class BenchResult:
    id: str
    repo_path: str
    task_prompt: str
    verify_cmd: str
    runner: str
    before_pass: bool
    before_turns: int
    before_errors: int
    before_tokens: int
    before_sec: float
    after_pass: bool
    after_turns: int
    after_errors: int
    after_tokens: int
    after_sec: float
    before_log: str = ""
    after_log: str = ""
    created_at: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
