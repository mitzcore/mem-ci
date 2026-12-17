"""Safe, bounded CLAUDE.md / AGENTS.md writer with timestamped backups and rollback."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import re
from typing import Any

from memci.models import (
    MANAGED_END,
    MANAGED_START,
    Skill,
    estimate_tokens,
    utc_now_iso,
)

_MANAGED_BLOCK_RE = re.compile(
    re.escape(MANAGED_START) + r"[^>]*-->.*?" + re.escape(MANAGED_END),
    re.DOTALL,
)


def _safe_backup_prefix(target_name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", target_name.strip("/"))


def _render_managed_block(skills: list[Skill]) -> tuple[str, int]:
    """Render the bounded MEM-CI markdown block and return (block_text, tokens)."""
    lines: list[str] = ["## Verified Repo Memory (managed by mem-ci)", ""]
    if skills:
        for skill in skills:
            lines.append(skill.render_markdown_line())
        tokens = sum(
            s.token_cost if s.token_cost > 0 else estimate_tokens(s.render_markdown_line())
            for s in skills
        )
    else:
        lines.append("_No active verified skills._")
        tokens = 0

    header = (
        f"{MANAGED_START} skills={len(skills)} tokens={tokens} updated={utc_now_iso()} -->"
    )
    body = "\n".join(lines)
    block = f"{header}\n{body}\n{MANAGED_END}"
    return block, tokens


def _prune_lines_outside_block(text: str, pruned_lines: list[str]) -> tuple[str, int]:
    """Remove exact matching lines only outside any managed MEM-CI block."""
    prune_set = {line.strip() for line in pruned_lines if line and line.strip()}
    if not prune_set:
        return text, 0

    removed = 0

    def _filter_segment(segment: str) -> str:
        nonlocal removed
        kept: list[str] = []
        for line in segment.splitlines(keepends=True):
            if line.strip() in prune_set:
                removed += 1
                continue
            kept.append(line)
        return "".join(kept)

    match = _MANAGED_BLOCK_RE.search(text)
    if not match:
        return _filter_segment(text), removed

    before = _filter_segment(text[: match.start()])
    managed = text[match.start() : match.end()]
    after = _filter_segment(text[match.end() :])
    return before + managed + after, removed


def apply_to_file(
    repo_path: Path,
    skills: list[Skill],
    target_name: str = "CLAUDE.md",
    pruned_lines: list[str] | None = None,
) -> dict[str, Any]:
    """Safely write verified skills inside a bounded MEM-CI block with backup.

    - Creates a timestamped backup in `<repo>/.memci/backups/` whenever the target exists.
    - Optionally removes exact `pruned_lines` outside the managed block.
    - Replaces an existing managed block in place (idempotent) or appends a new one.
    """
    repo_root = Path(repo_path).resolve()
    target_path = repo_root / target_name
    target_path.parent.mkdir(parents=True, exist_ok=True)

    backup_dir = repo_root / ".memci" / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    safe_prefix = _safe_backup_prefix(target_name)
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")

    backup_path = ""
    if target_path.exists():
        original_text = target_path.read_text(encoding="utf-8")
        bak_file = backup_dir / f"{safe_prefix}.{ts}.bak"
        bak_file.write_text(original_text, encoding="utf-8")
        backup_path = str(bak_file)
    else:
        original_text = ""

    pruned_removed = 0
    working_text = original_text
    if pruned_lines:
        working_text, pruned_removed = _prune_lines_outside_block(
            working_text, pruned_lines
        )

    skills_list = list(skills)
    managed_block, tokens = _render_managed_block(skills_list)

    if _MANAGED_BLOCK_RE.search(working_text):
        new_text = _MANAGED_BLOCK_RE.sub(lambda _m: managed_block, working_text, count=1)
    elif working_text.strip():
        new_text = working_text.rstrip() + "\n\n" + managed_block + "\n"
    else:
        new_text = managed_block + "\n"

    if not new_text.endswith("\n"):
        new_text += "\n"

    target_path.write_text(new_text, encoding="utf-8")

    return {
        "target": str(target_path),
        "backup_path": backup_path,
        "skills_written": len(skills_list),
        "pruned_removed": pruned_removed,
        "tokens": tokens,
    }


def rollback_file(repo_path: Path, target_name: str = "CLAUDE.md") -> dict[str, Any]:
    """Restore the latest backup for `target_name` or remove the managed block."""
    repo_root = Path(repo_path).resolve()
    target_path = repo_root / target_name
    backup_dir = repo_root / ".memci" / "backups"
    safe_prefix = _safe_backup_prefix(target_name)

    backups: list[Path] = []
    if backup_dir.exists():
        backups = sorted(
            backup_dir.glob(f"{safe_prefix}.*.bak"),
            key=lambda p: p.name,
            reverse=True,
        )

    if backups:
        latest = backups[0]
        restored_content = latest.read_text(encoding="utf-8")
        target_path.parent.mkdir(parents=True, exist_ok=True)
        target_path.write_text(restored_content, encoding="utf-8")
        return {
            "target": str(target_path),
            "restored_from": str(latest),
            "removed_managed_block": False,
            "status": "restored",
        }

    # No pre-existing backup: strip managed block if target exists
    if target_path.exists():
        content = target_path.read_text(encoding="utf-8")
        if _MANAGED_BLOCK_RE.search(content):
            stripped = _MANAGED_BLOCK_RE.sub("", content).strip()
            if stripped:
                target_path.write_text(stripped + "\n", encoding="utf-8")
            else:
                target_path.unlink()
            return {
                "target": str(target_path),
                "restored_from": "",
                "removed_managed_block": True,
                "status": "managed_block_removed",
            }

    return {
        "target": str(target_path),
        "restored_from": "",
        "removed_managed_block": False,
        "status": "noop",
    }
