# `mem-ci` — Eval-Gated CI for AI Agent Memory

> **Blind memory consolidation (like `/dream`) lets an LLM rewrite its own rules in the dark.**
> `mem-ci` puts a deterministic **CI pipeline + isolated `git worktree` eval gate** in front of `CLAUDE.md` and `AGENTS.md` — pruning git-stale rules with exact commit SHAs, blocking poisoning and regressions in a sandbox, enforcing a hard token budget, and proving speed & token savings with paired A/B replay.

- **Zero `pip install`** — pure Python 3.10+ standard library only.
- **Zero external infra** — single local SQLite DB (`~/.memci/brain.db`).
- **Zero frontend build step** — dark-mode interactive Diff & A/B Benchmark Web UI served straight from Python at `http://127.0.0.1:7337`.
- **Cross-agent** — ingests **Claude Code** (`~/.claude/projects/**/*.jsonl`) and **Codex** (`~/.codex/sessions/**/*.jsonl`) logs; writes cleanly to `CLAUDE.md` and/or `AGENTS.md`.
- **Zero extra API keys** — auto-detects logged-in `claude` or `codex` CLIs, falls back to API keys if configured, and supports `$0` deterministic `--no-llm` / `check` modes.

---

## 30-Second Quickstart

### 1. Run the instant self-contained demo

Creates a fresh 2-commit git repo in `/tmp/memci-demo-repo` with realistic struggle logs, a git-deleted file reference, a contradictory rule, a prompt-injection candidate, and a failing verification command — exercising all four CI outcomes (`PROMOTED`, `PRUNED`, `REJECTED`, `BLOCKED`) live:

```bash
git clone https://github.com/mitzcore/mem-ci.git
cd mem-ci
python3 mem_ci.py run --demo --ui
```

Open `http://127.0.0.1:7337` to inspect the CI Diff, apply selected changes to `CLAUDE.md`, roll back with one click, and run paired A/B benchmarks.

![mem-ci Web UI](docs/ui-preview.png)

### 2. Run on your own repository

```bash
# Fast $0 check for git-stale paths, contradictions, and poisoning (CI-friendly exit code)
python3 mem_ci.py check --repo /path/to/your/repo

# Full CI pipeline over your Claude Code & Codex session transcripts
python3 mem_ci.py run --repo /path/to/your/repo --ui

# Or run completely offline at $0 (heuristic distillation + deterministic eval gate)
python3 mem_ci.py run --repo /path/to/your/repo --no-llm
```

---

## `mem-ci` vs Blind `/dream` Consolidation

| Capability | Blind `/dream` | `mem-ci` |
| --- | --- | --- |
| **Stale rule pruning** | LLM guesses what looks old | Deterministic `git ls-files` + `git log --diff-filter=D` with exact deleting commit SHA |
| **Verification before write** | None (writes directly to memory) | Isolated detached `git worktree` sandbox runs `verify_cmd` (must exit `0`) |
| **Poisoning & injection defense** | Relies on LLM self-restraint | Static `$0` Poisoning Firewall blocks prompt injections, zero-width chars, `curl\|sh`, secret exfil, and hallucinated paths |
| **Context bloat protection** | Unbounded drift over time | Hard token budget cap (`<= 2,000` tokens) with active token gauge & pinning |
| **Safe edits & rollback** | Overwrites free-form markdown | Bounded `<!-- MEM-CI:START --> ... <!-- MEM-CI:END -->` block + `.memci/backups/` 1-command rollback |
| **Proof of value** | Anecdotal | Paired Control vs Treatment A/B replay in clean git worktrees (turns, errors, tokens, wall time) |
| **CI / pre-commit integration** | Interactive only | `mem_ci.py check --json` exits non-zero on stale paths, contradictions, or poisoning |

---

## Architecture

```text
Claude Code (~/.claude/projects) + Codex (~/.codex/sessions) JSONL logs
                                │
                                ▼
  ┌────────────────────────────────────────────────────────────────┐
  │ Stage 1 · Struggle Ingest ($0 deterministic)                   │
  │   cmd_fail_chain · file_thrash · user_correction · high_waste  │
  └─────────────────────────────┬──────────────────────────────────┘
                                │
  ┌─────────────────────────────▼──────────────────────────────────┐
  │ Stage 2 · Active Forgetting ($0 git-grounded)                  │
  │   dead paths (git log --diff-filter=D) · dead scripts · clashes│
  └─────────────────────────────┬──────────────────────────────────┘
                                │
  ┌─────────────────────────────▼──────────────────────────────────┐
  │ Stage 3 · Poisoning Firewall + Worktree Eval Gate              │
  │   distill atomic skill (<=140 tok)                             │
  │   -> static firewall (BLOCK)                                   │
  │   -> detached git worktree verify_cmd (REJECT / PROMOTE)       │
  │   -> enforce <= 2,000 token budget cap                         │
  └─────────────────────────────┬──────────────────────────────────┘
                                │
  ┌─────────────────────────────▼──────────────────────────────────┐
  │ Stage 4 · Local Diff UI, Safe Apply & Paired A/B Benchmark     │
  │   http://127.0.0.1:7337 · bounded CLAUDE.md diff · rollback    │
  │   paired Control vs Treatment worktree benchmark               │
  └────────────────────────────────────────────────────────────────┘
```

---

## CLI Reference

```bash
# Run full CI pipeline (supports --demo, --no-llm, --runner, --replay, --ui, --json)
python3 mem_ci.py run [--repo .] [--demo] [--no-llm] \
  [--runner auto|claude|codex|heuristic] [--replay] \
  [--max-episodes 5] [--token-cap 2000] [--ui] [--port 7337] [--json]

# Fast $0 static audit for CI / pre-commit (exits 1 if stale paths, contradictions, or poisoning found)
python3 mem_ci.py check [--repo .] [--json]

# Apply active verified skills into bounded <!-- MEM-CI:START --> block (with backup)
python3 mem_ci.py apply [--repo .] [--target CLAUDE.md]

# Restore the previous backup of CLAUDE.md or AGENTS.md
python3 mem_ci.py rollback [--repo .] [--target CLAUDE.md]

# Run a paired Before (no mem-ci) vs After (with mem-ci) A/B benchmark in clean git worktrees
python3 mem_ci.py bench --repo . --task "..." --verify "..." \
  [--runner auto|claude|codex|heuristic] [--target CLAUDE.md] [--json]

# Launch the interactive Web UI for a repository
python3 mem_ci.py ui [--repo .] [--host 127.0.0.1] [--port 7337] [--open]

# Generate or install a nightly macOS launchd plist or cron schedule
python3 mem_ci.py schedule [--repo .] [--time 02:00] [--print-only]
```

### GitHub Actions / Pre-Commit Integration

```yaml
- name: Audit Agent Memory (mem-ci)
  run: python3 mem_ci.py check --repo .
```

---

## Real-World Proof: In-the-Wild Audit of 33 Top GitHub Repos (546 Memory Files)

We ran `mem-ci` untouched across **546 `CLAUDE.md` and `AGENTS.md` files** across **33 major open-source repositories** (ranging from `25k` to `396k` stars) and manually verified every flagged path and script against GitHub commit history.

Even some of the most actively maintained repositories on GitHub — including AI coding agents themselves — currently ship broken commands and git-deleted file paths in their committed agent memory:

| Repository | Stars | Memory File & Line | What `mem-ci` Caught (100% Verified) | Git Proof |
| --- | --- | --- | --- | --- |
| **`anomalyco/opencode`** | `234k★` | `packages/desktop/AGENTS.md:39` | Points agents to TLS fallback logic in `features/updater/src/engine.rs` | Deleted `2026-12-13` in `7f54fd8` (`feat(desktop): adopt rune-update`, PR `#70702`) |
| **`supabase/supabase`** | `116k★` | `AGENTS.md:46` | Lists `supabase/functions/common/database-types.ts` as an active generated file | Removed after `105df52` (`2026-02-17`, PR `#42313`) — 10 months of silent rot |
| **`oven-sh/bun`** | `97k★` | `CLAUDE.md:238` & `AGENTS.md:238` | Tells agents to run `bun run pr::comments` (broken double-colon typo) | `package.json` only defines `pr:comments` (single colon) — fails every time |
| **`BerriAI/litellm`** | `65k★` | `litellm/proxy/rust_forward/AGENTS.md:26` & `tests/unit/AGENTS.md:37` | Points agents to `litellm_cli/main.py` and `tests/test_litellm` | Moved/deleted in `db6dfb6` (`2026-11-12`, PR `#51000`) & `a7a3a6b` (`2026-10-11`, PR `#45940`) |
| **`calcom/cal.com`** | `51k★` | `CLAUDE.md:130` & `AGENTS.md:130` | Points agents to `packages/features/ee/workflows/lib/constants.ts` | Deleted `2026-04-15` in `ab21c7f` (`refactor: Cal.diy`, PR `#28903`) — 8 months stale |

That is the exact gap `mem-ci` closes: add `python3 mem_ci.py check --repo .` to CI and broken agent memory fails the build the same day a file is deleted or a script is renamed.

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```

---

## License

MIT © 2026 mitzcore. See [LICENSE](LICENSE).
