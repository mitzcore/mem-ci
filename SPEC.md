# `mem-ci` — Eval-Gated CI for AI Agent Memory (Spec v1.0)

> **One-liner:** Blind memory consolidation (like `/dream`) lets an LLM rewrite its own rules in the dark. `mem-ci` puts a real **CI pipeline + git-worktree eval gate** in front of `CLAUDE.md` and `AGENTS.md` — pruning git-stale rules deterministically, blocking poisoning/regressions in an isolated sandbox, and proving token & speed gains with paired A/B replay.

---

## 1. Product Philosophy & Zero-Friction Requirements

- **Zero `pip install`:** Pure Python 3.10+ standard library only (`sqlite3`, `http.server`, `subprocess`, `json`, `re`, `difflib`, `pathlib`, `urllib`, `concurrent.futures`).
- **Zero external infra:** Single local SQLite database (`~/.memci/brain.db`, overridable via `--db` or `MEMCI_DB`).
- **Zero frontend build step:** Sleek dark-mode Web UI served directly by Python at `http://127.0.0.1:7337`.
- **Works across agents:** Reads both **Claude Code** (`~/.claude/projects/**/*.jsonl`) and **Codex** (`~/.codex/sessions/**/*.jsonl`) transcripts, and writes verified rules cleanly to `CLAUDE.md` and/or `AGENTS.md`.
- **Zero extra API keys required:** Auto-detects logged-in local `claude` or `codex` CLI first, with optional direct API fallback (`ANTHROPIC_API_KEY` / `OPENAI_API_KEY`), plus `$0` deterministic `--no-llm` and `--demo` modes.
- **100% safe & reversible:** Never overwrites memory files without explicit apply; writes strictly inside `<!-- MEM-CI:START --> ... <!-- MEM-CI:END -->` with timestamped backups in `.memci/backups/` and 1-command `rollback`.

---

## 2. Architecture & 4-Stage Pipeline

1. **Stage 1 — Struggle Ingest (`memci/ingest.py`, `$0` deterministic):**
   - Scans Claude Code and Codex JSONL session logs (deduplicating streaming message chunks).
   - Extracts concrete **Struggle Episodes**:
     - `cmd_fail_chain`: `>= 2` failed bash/shell commands followed by an eventual passing command.
     - `file_thrash`: `>= 3` edits to the same file within a short window while fighting errors.
     - `user_correction`: explicit user redirection (`no,`, `don't`, `actually`, `instead use`, `never`).
     - `high_waste`: single prompt subtree burning `>= 40k` tokens or `>= 8` tool calls.
2. **Stage 2 — Active Forgetting (`memci/forget.py`, `$0` deterministic):**
   - Audits existing `CLAUDE.md`, `AGENTS.md`, and active `mem-ci` skills against live `git HEAD`:
     - Dead file/script paths (`git ls-files` + `git log --diff-filter=D` to cite the exact deleting commit!).
     - Dead npm/Makefile/pyproject script targets.
     - Conflicting / duplicate rules (`pytest` vs `unittest`, `npm` vs `pnpm`, etc.).
3. **Stage 3 — Poisoning Firewall + Worktree Eval Gate (`memci/firewall.py`, `memci/dream.py`):**
   - **Distillation:** Converts top struggle episodes into compact atomic skills (`<= 120` tokens each: `trigger`, `rule`, `verify_cmd`, `files`).
   - **Poisoning Firewall (static, `$0`):** Blocks prompt-injection phrases (`ignore previous instructions`, `bypass approval`), hidden zero-width unicode, destructive/exfil commands (`curl|sh`, `rm -rf /`, `~/.ssh`, `.env` reads), and hallucinated non-existent repo file paths.
   - **Isolated `git worktree` Sandbox:** Checks out a detached temporary worktree (`git worktree add --detach`), runs `verify_cmd` (must exit 0), and optionally runs paired Control vs Candidate A/B replay. Rejects any skill that breaks tests or exceeds the **Hard Token Budget Cap (`<= 2,000` tokens)**.
4. **Stage 4 — Diff UI, Safe Apply & Live A/B Benchmark (`memci/apply.py`, `memci/bench.py`, `memci/ui.py`):**
   - Local Web UI (`http://127.0.0.1:7337`) showing KPI strip, interactive **CI Diff** (Promoted / Pruned / Blocked / Rejected), **Before vs After A/B Benchmark**, and **Active Brain Token Meter**.
   - `mem_ci.py bench` runs a real paired Control (no `mem-ci` memory) vs Treatment (with `mem-ci` memory) comparison in two clean detached git worktrees and records real turns, tool errors, wall time, tokens, and pass/fail.

---

## 3. Repository Layout

```text
mem-ci/
├── SPEC.md
├── mem_ci.py                   # CLI entrypoint: run, check, ui, apply, rollback, bench, schedule
├── memci/
│   ├── __init__.py
│   ├── models.py               # Shared dataclasses & constants
│   ├── db.py                   # SQLite persistence (~/.memci/brain.db)
│   ├── ingest.py               # Claude Code + Codex JSONL struggle extractor
│   ├── forget.py               # Deterministic git-grounded staleness & contradiction pruner
│   ├── firewall.py             # Memory poisoning & path-existence static validator
│   ├── runner.py               # Pluggable LLM adapter (claude CLI / codex CLI / API / heuristic)
│   ├── dream.py                # Isolated git worktree eval gate + token-budget manager
│   ├── apply.py                # Bounded CLAUDE.md / AGENTS.md writer + rollback
│   ├── bench.py                # Paired Before vs After A/B worktree benchmark engine
│   └── ui.py                   # Zero-dep stdlib HTTP server + embedded SPA
├── demo/
│   └── fixture.py              # Instant 10-second self-contained demo repo & transcripts
├── tests/
│   ├── test_core.py
│   ├── test_sandbox_and_apply.py
│   └── test_ui_and_cli.py
├── SKILL.md
├── README.md
└── LICENSE
```

---

## 4. Shared Module Interface Contract (For Parallel Builders)

All modules share dataclasses in `memci/models.py`:
- `Episode`: `id, run_id, source, session_id, kind, summary, turns_wasted, failed_cmds, tokens_burned, files, failed_command, working_command, trace_excerpt`
- `Skill`: `id, repo_path, trigger_text, rule_text, verify_cmd, files, token_cost, status, hit_count, pinned, created_run_id, last_verified_sha, created_at`
- `CIAction`: `id, run_id, action_type (learn|prune|reject|block), skill_id, episode_id, title, reason, proof, applied`
- `BenchResult`: `id, repo_path, task_prompt, verify_cmd, runner, before_pass, before_turns, before_errors, before_tokens, before_sec, after_pass, after_turns, after_errors, after_tokens, after_sec, before_log, after_log, created_at`

Key exported functions:
- `memci.db.MemDB(db_path: Path | None = None)` with CRUD for runs, episodes, skills, actions, bench_runs.
- `memci.ingest.ingest_repo_logs(repo_path: Path, claude_root: Path | None = None, codex_root: Path | None = None, extra_files: list[Path] | None = None, max_sessions: int = 80) -> list[Episode]`
- `memci.forget.audit_memory_files(repo_path: Path, active_skills: list[Skill] | None = None) -> list[dict]`
- `memci.firewall.validate_skill(skill: Skill, repo_path: Path) -> tuple[bool, list[str]]`
- `memci.runner.detect_runner(preferred: str = "auto") -> str` and `memci.runner.BaseRunner` (`distill_skill(...)`, `run_agent_task(...)`)
- `memci.dream.run_ci_pipeline(db: MemDB, repo_path: Path, runner_name: str = "auto", extra_log_files: list[Path] | None = None, max_episodes: int = 5, token_cap: int = 2000, run_replay: bool = False) -> dict`
- `memci.apply.apply_to_file(repo_path: Path, skills: list[Skill], target_name: str = "CLAUDE.md", pruned_lines: list[str] | None = None) -> dict` and `rollback_file(repo_path: Path, target_name: str = "CLAUDE.md") -> dict`
- `memci.bench.run_ab_benchmark(db: MemDB, repo_path: Path, task_prompt: str, verify_cmd: str, skills: list[Skill], runner_name: str = "auto", target_file: str = "CLAUDE.md", timeout_sec: int = 240) -> BenchResult`
- `memci.ui.serve_ui(db: MemDB, repo_path: Path, host: str = "127.0.0.1", port: int = 7337, open_browser: bool = False)`

---

## 5. CLI Interface (`mem_ci.py`)

```bash
python3 mem_ci.py run --demo             # Instant demo repo + full CI run + starts UI
python3 mem_ci.py run [--repo .] [--no-llm] [--runner auto|claude|codex|heuristic] [--replay]
python3 mem_ci.py check [--repo .]       # Fast $0 git-staleness & poisoning check (CI exit code)
python3 mem_ci.py apply [--repo .] [--target CLAUDE.md]
python3 mem_ci.py rollback [--repo .] [--target CLAUDE.md]
python3 mem_ci.py bench --repo . --task "..." --verify "..." [--runner claude|codex|demo]
python3 mem_ci.py ui [--repo .] [--port 7337]
```
