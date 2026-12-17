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

## Real-World Benchmark (`pallets/flask`)

We ran `mem-ci`'s paired git-worktree A/B benchmark (`mem_ci.py bench --runner codex`) on **[pallets/flask](https://github.com/pallets/flask)** (69k+ GitHub stars) across 3 real feature + unit-test tasks. Every pair ran in **two clean detached git worktrees** from `HEAD`:
- **Before (Control):** Clean `pallets/flask` checkout with no `AGENTS.md` / `CLAUDE.md`.
- **After (`mem-ci`):** Identical checkout with just **97 tokens** of worktree-verified repo skills promoted by `mem-ci` (which also blocked a prompt-injection candidate via the Poisoning Shield and rejected a broken `verify_cmd` candidate in an isolated worktree).

| Task on `pallets/flask` | Before (`No mem-ci`) | After (`mem-ci`, 97 tok) | Real Delta |
| --- | --- | --- | --- |
| **1. `Config.from_mapping_strict` + tests** | `96,857` tok · `5` steps · **`1` error** *(agent hit `pytest` `rc=4` & gave up running tests)* | `120,951` tok · `5` steps · **`0` errors** *(`21 passed` verified)* | **Self-verified (`0` errors vs gave up)** |
| **2. `DefaultJSONProvider.compact` + tests** | `242,340` tok (`27.5k` non-cached) · `9` steps · **`3` errors** · `47.7s` | **`119,861` tok** (`10.9k` non-cached) · **`5` steps** · **`0` errors** · **`32.6s`** *(`34 passed`)* | **`-50.5%` tokens** (`-60.4%` non-cached) · **`-44.4%` steps** · **`-31.6%` time** |
| **3. `Blueprint.route_count()` + tests** | `518,704` tok (`20.7k` non-cached) · `17` steps · **`7` errors** · `74.0s` | **`120,792` tok** (`11.6k` non-cached) · **`6` steps** · **`0` errors** · **`30.1s`** *(`61 passed`)* | **`-76.7%` tokens** (`-43.9%` non-cached) · **`-64.7%` steps** · **`-59.4%` time** |
| **Combined (All 3 Real Tasks)** | **`857,901` tok** · `31` steps · **`11` errors** · `151.3s` | **`361,604` tok** · **`16` steps** · **`0` errors** · **`109.8s`** | **`-57.8%` tokens (`-496k` saved)** · **`-48.4%` steps** · **`-100%` errors** |

> On Tasks 2 & 3 (where the agent was required to actually execute and pass pytest before stopping), adding 97 tokens of `mem-ci`-verified repo memory cut total tokens by **68.4%** (`761,044 -> 240,653`), eliminated **10/10** failed shell commands, and cut wall time nearly in half (`121.8s -> 62.7s`).

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```

---

## License

MIT © 2026 mitzcore. See [LICENSE](LICENSE).
