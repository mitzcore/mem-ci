---
name: mem-ci
description: Eval-gated CI for AI agent memory (CLAUDE.md & AGENTS.md). Audit git-stale rules and memory poisoning at $0, distill struggle episodes into verified atomic skills inside isolated git worktrees, apply bounded diffs with rollback, and run paired Before-vs-After A/B benchmarks.
---

# `mem-ci` — Eval-Gated CI for Agent Memory

Use `mem-ci` whenever you want to audit, clean, update, or benchmark repository agent memory (`CLAUDE.md` or `AGENTS.md`) without letting an LLM rewrite memory blindly.

## Quick Commands

Run from the `mem-ci` directory (or pass `--repo <path>` for any target git repository):

```bash
# 1. Fast $0 static check (git-stale paths, contradictions, poisoning) — non-zero exit on issues
python3 mem_ci.py check --repo .

# 2. Run the full 4-stage CI pipeline (Ingest -> Forget -> Firewall + Worktree Eval -> DB)
python3 mem_ci.py run --repo . --runner auto

# 3. Zero-cost deterministic run (no LLM calls)
python3 mem_ci.py run --repo . --no-llm

# 4. Open the local review Diff UI (http://127.0.0.1:7337)
python3 mem_ci.py ui --repo . --port 7337

# 5. Apply verified active skills inside <!-- MEM-CI:START --> ... <!-- MEM-CI:END -->
python3 mem_ci.py apply --repo . --target CLAUDE.md

# 6. Roll back the last apply from .memci/backups/
python3 mem_ci.py rollback --repo . --target CLAUDE.md

# 7. Run a paired Control vs Treatment A/B benchmark in isolated git worktrees
python3 mem_ci.py bench --repo . --task "Fix failing auth tests" --verify "python3 -m unittest -v"

# 8. Try the self-contained 10-second demo (shows PROMOTED, PRUNED, REJECTED, BLOCKED)
python3 mem_ci.py run --demo --ui
```

## Safety Guarantees

1. **Non-destructive by default:** `mem_ci.py run` never modifies `CLAUDE.md` or `AGENTS.md` until you explicitly run `apply` (via CLI or Web UI).
2. **Bounded block edits:** `apply` writes strictly inside `<!-- MEM-CI:START ... --> ... <!-- MEM-CI:END -->` and creates a timestamped backup in `.memci/backups/`.
3. **Poisoning Firewall:** Prompt-injection patterns, zero-width unicode, destructive shell commands, secret paths (`~/.ssh`, `.env`), and hallucinated non-existent repo paths are blocked before sandbox execution.
4. **Hard Token Cap:** Active skills are capped at `2,000` tokens by default (`--token-cap`) so agent context never bloats silently.
