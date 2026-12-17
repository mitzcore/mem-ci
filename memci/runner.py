"""Pluggable LLM / CLI / heuristic runner adapters for mem-ci."""

from __future__ import annotations

from dataclasses import dataclass, asdict
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
from typing import Any

from memci.models import (
    Episode,
    MANAGED_START,
    MAX_SKILL_TOKENS,
    Skill,
    estimate_tokens,
    stable_id,
)


def detect_runner(preferred: str = "auto") -> str:
    """Resolve the active runner name based on preference and local CLI availability.

    - "auto": prefers local `claude` CLI, then `codex` CLI, else "heuristic".
    - "claude" | "codex": returns it if binary exists on PATH, else falls back to "heuristic".
    - "heuristic" | "demo": returned directly.
    """
    pref = (preferred or "auto").strip().lower()
    if pref in ("heuristic", "demo"):
        return pref
    if pref in ("claude", "codex"):
        if shutil.which(pref):
            return pref
        return "heuristic"
    if pref == "auto":
        if shutil.which("claude"):
            return "claude"
        if shutil.which("codex"):
            return "codex"
        return "heuristic"
    return "heuristic"


@dataclass
class AgentRunMetrics:
    passed: bool
    turns: int
    errors: int
    tokens: int
    elapsed_sec: float
    output_log: str
    exit_code: int
    non_cached_tokens: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _run_shell_verify(cmd: str, cwd: Path, timeout_sec: int = 45) -> tuple[bool, int, str]:
    """Run verify_cmd inside cwd and return (passed, exit_code, combined_output)."""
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
        combined = (proc.stdout or "") + (
            ("\n" + proc.stderr) if proc.stderr else ""
        )
        return proc.returncode == 0, proc.returncode, combined.strip()[:2000]
    except subprocess.TimeoutExpired:
        return False, 124, f"verify_cmd timed out after {timeout_sec}s: {cmd}"
    except OSError as exc:
        return False, 127, f"verify_cmd execution error: {exc}"


def _clean_text(text: str, max_len: int = 360) -> str:
    cleaned = re.sub(r"\s+", " ", (text or "").strip())
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max_len - 3].rstrip() + "..."


def _fit_token_budget(trigger_text: str, rule_text: str) -> tuple[str, str]:
    """Ensure trigger + rule stay within MAX_SKILL_TOKENS."""
    trig = _clean_text(trigger_text, max_len=100)
    rule = _clean_text(rule_text, max_len=420)
    while estimate_tokens(f"{trig}: {rule}") > MAX_SKILL_TOKENS and len(rule) > 40:
        rule = rule[: max(40, len(rule) - 24)].rstrip(" ,;.") + "..."
    return trig, rule


def _infer_trigger(episode: Episode) -> str:
    cmd = (episode.working_command or episode.failed_command or "").lower()
    if any(k in cmd for k in ("pytest", "unittest", "test", "vitest", "jest", "cargo test", "go test")):
        return "Running project tests"
    if any(k in cmd for k in ("build", "compile", "tsc", "webpack", "vite", "cargo build", "make")):
        return "Building project artifacts"
    if any(k in cmd for k in ("lint", "ruff", "flake8", "eslint", "mypy", "typecheck", "fmt")):
        return "Running linters or type checks"
    if any(k in cmd for k in ("docker", "compose", "migrate", "db", "sql", "server", "uvicorn")):
        return "Running local services or tooling"
    if episode.files:
        shown = ", ".join(episode.files[:2])
        return f"Editing {shown}"
    kind_labels = {
        "cmd_fail_chain": "Running project commands",
        "file_thrash": "Editing repository files",
        "user_correction": "Following repo conventions",
        "high_waste": "Navigating repository workflows",
    }
    return kind_labels.get(episode.kind, "Working in this repository")


def _extract_json_object(raw: str) -> dict[str, Any] | None:
    """Extract the first valid JSON object from raw text (including fenced code blocks)."""
    text = (raw or "").strip()
    if not text:
        return None
    # Direct parse first
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    # Fenced code block
    fence_match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    if fence_match:
        try:
            parsed = json.loads(fence_match.group(1))
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
    # Fallback: outermost braces
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            parsed = json.loads(text[start : end + 1])
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
    return None


def _build_distill_prompt(episode: Episode, repo_path: Path) -> str:
    files_str = ", ".join(episode.files[:6]) if episode.files else "(none)"
    return (
        "You are distilling a single atomic engineering memory rule for a git repository.\n"
        "Output ONLY a raw JSON object with keys:\n"
        '  "trigger_text": short situation (<= 10 words),\n'
        '  "rule_text": concrete actionable rule (<= 45 words, no meta-commentary),\n'
        '  "verify_cmd": exact shell command to verify the rule in the repo (or ""),\n'
        '  "files": list of relevant relative repo file paths.\n'
        "Do NOT include markdown fences or extra text.\n\n"
        f"Repo: {repo_path.name}\n"
        f"Episode kind: {episode.kind}\n"
        f"Summary: {episode.summary}\n"
        f"Failed command: {episode.failed_command}\n"
        f"Working command: {episode.working_command}\n"
        f"Files: {files_str}\n"
        f"Trace excerpt: {episode.trace_excerpt[:600]}\n"
    )


def _skill_from_json(
    data: dict[str, Any], episode: Episode, repo_path: Path
) -> Skill | None:
    trigger_text = str(data.get("trigger_text") or data.get("trigger") or "").strip()
    rule_text = str(data.get("rule_text") or data.get("rule") or "").strip()
    if not trigger_text or not rule_text:
        return None
    verify_cmd = str(data.get("verify_cmd") or episode.working_command or "").strip()
    raw_files = data.get("files")
    if isinstance(raw_files, list):
        files = [str(f).strip() for f in raw_files if str(f).strip()]
    else:
        files = list(episode.files)
    trigger_text, rule_text = _fit_token_budget(trigger_text, rule_text)
    resolved_repo = str(Path(repo_path).resolve())
    return Skill(
        id=stable_id("sk", resolved_repo, trigger_text, rule_text),
        repo_path=resolved_repo,
        trigger_text=trigger_text,
        rule_text=rule_text,
        verify_cmd=verify_cmd,
        files=files,
        status="candidate",
        created_run_id=episode.run_id,
    )


class BaseRunner:
    """Base interface for skill distillation and agent benchmark execution."""

    name: str = "base"

    def distill_skill(self, episode: Episode, repo_path: Path) -> Skill | None:
        raise NotImplementedError

    def run_agent_task(
        self,
        task_prompt: str,
        cwd: Path,
        verify_cmd: str,
        timeout_sec: int = 180,
    ) -> AgentRunMetrics:
        raise NotImplementedError


class HeuristicRunner(BaseRunner):
    """Zero-cost deterministic runner for --no-llm, --demo, and unit tests."""

    def __init__(self, name: str = "heuristic") -> None:
        self.name = name

    def distill_skill(self, episode: Episode, repo_path: Path) -> Skill | None:
        resolved_repo = str(Path(repo_path).resolve())
        failed_cmd = (episode.failed_command or "").strip()
        working_cmd = (episode.working_command or "").strip()
        summary = _clean_text(episode.summary, max_len=240)
        files = [f.strip() for f in episode.files if f and f.strip()]

        trigger_text = _infer_trigger(episode)
        verify_cmd = working_cmd

        if failed_cmd and working_cmd and failed_cmd != working_cmd:
            rule_text = f"Use `{working_cmd}` instead of `{failed_cmd}`."
            if summary and working_cmd not in summary and len(summary) <= 140:
                rule_text = f"{rule_text} ({summary})"
        elif working_cmd:
            if summary:
                rule_text = f"Run `{working_cmd}` — {summary}"
            else:
                rule_text = f"Run `{working_cmd}` to verify changes."
        elif episode.kind == "user_correction" and summary:
            rule_text = summary
        elif episode.kind == "high_waste":
            # Skip raw telemetry-only waste summaries when no actionable working command was recovered
            return None
        elif files and summary:
            rule_text = f"When modifying {', '.join(files[:2])}: {summary}"
        elif summary:
            rule_text = summary
        else:
            return None

        trigger_text, rule_text = _fit_token_budget(trigger_text, rule_text)
        return Skill(
            id=stable_id("sk", resolved_repo, trigger_text, rule_text),
            repo_path=resolved_repo,
            trigger_text=trigger_text,
            rule_text=rule_text,
            verify_cmd=verify_cmd,
            files=files,
            status="candidate",
            created_run_id=episode.run_id,
        )

    def _has_verified_memory(self, cwd: Path, verify_cmd: str) -> tuple[bool, int]:
        """Inspect CLAUDE.md / AGENTS.md for a managed mem-ci block or matching rule."""
        for fname in ("CLAUDE.md", "AGENTS.md"):
            path = cwd / fname
            if not path.exists():
                continue
            try:
                content = path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            has_block = MANAGED_START in content
            has_cmd = bool(verify_cmd and verify_cmd.strip() in content)
            skill_lines = [
                ln for ln in content.splitlines() if ln.strip().startswith("- **")
            ]
            if (has_block and skill_lines) or has_cmd:
                return True, max(1, len(skill_lines))
        return False, 0

    def run_agent_task(
        self,
        task_prompt: str,
        cwd: Path,
        verify_cmd: str,
        timeout_sec: int = 180,
    ) -> AgentRunMetrics:
        t0 = time.monotonic()
        has_memory, skill_count = self._has_verified_memory(cwd, verify_cmd)
        passed, rc, verify_out = _run_shell_verify(
            verify_cmd, cwd, timeout_sec=min(timeout_sec, 60)
        )
        real_elapsed = time.monotonic() - t0

        prompt_weight = max(1, len(task_prompt) // 12)
        if has_memory:
            turns = 2
            errors = 0 if passed else 1
            non_cached = 1850 + prompt_weight * 14 + skill_count * 45
            tokens = non_cached + 1200
            elapsed_sec = round(real_elapsed + 1.4, 3)
            log_header = (
                f"[{self.name}] verified memory detected ({skill_count} skill(s)); "
                f"direct execution without trial-and-error."
            )
        else:
            turns = 7
            errors = 3 if passed else 4
            non_cached = 11400 + prompt_weight * 32
            tokens = non_cached + 14800
            elapsed_sec = round(real_elapsed + 8.9, 3)
            log_header = (
                f"[{self.name}] cold run (no verified mem-ci memory); "
                f"simulated exploratory retries before verification."
            )

        output_log = (
            f"{log_header}\n"
            f"tokens_total={tokens} tokens_non_cached={non_cached}\n"
            f"verify_cmd={verify_cmd!r} exit_code={rc}\n"
            f"{verify_out}"
        ).strip()[:2000]

        return AgentRunMetrics(
            passed=passed,
            turns=turns,
            errors=errors,
            tokens=tokens,
            elapsed_sec=elapsed_sec,
            output_log=output_log,
            exit_code=rc,
            non_cached_tokens=non_cached,
        )


class ClaudeCLIRunner(BaseRunner):
    """Adapter invoking the local logged-in `claude` CLI."""

    name: str = "claude"

    def __init__(self) -> None:
        self._fallback = HeuristicRunner(name="heuristic")

    @staticmethod
    def _clean_env() -> dict[str, str]:
        env = os.environ.copy()
        env.pop("CLAUDECODE", None)
        return env

    def distill_skill(self, episode: Episode, repo_path: Path) -> Skill | None:
        if not shutil.which("claude"):
            return self._fallback.distill_skill(episode, repo_path)

        prompt = _build_distill_prompt(episode, repo_path)
        cmd = [
            "claude",
            "-p",
            prompt,
            "--output-format",
            "json",
            "--permission-mode",
            "default",
        ]
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(repo_path),
                capture_output=True,
                text=True,
                timeout=60,
                env=self._clean_env(),
            )
        except (subprocess.TimeoutExpired, OSError):
            return self._fallback.distill_skill(episode, repo_path)

        if proc.returncode != 0 or not proc.stdout.strip():
            return self._fallback.distill_skill(episode, repo_path)

        envelope = _extract_json_object(proc.stdout)
        if not envelope:
            return self._fallback.distill_skill(episode, repo_path)

        # Claude JSON output typically stores the model text inside `result`
        inner_data: dict[str, Any] | None = None
        if "trigger_text" in envelope and "rule_text" in envelope:
            inner_data = envelope
        elif isinstance(envelope.get("result"), str):
            inner_data = _extract_json_object(envelope["result"])
        elif isinstance(envelope.get("result"), dict):
            inner_data = envelope["result"]

        if not inner_data:
            return self._fallback.distill_skill(episode, repo_path)

        skill = _skill_from_json(inner_data, episode, repo_path)
        if skill is None:
            return self._fallback.distill_skill(episode, repo_path)
        return skill

    def run_agent_task(
        self,
        task_prompt: str,
        cwd: Path,
        verify_cmd: str,
        timeout_sec: int = 180,
    ) -> AgentRunMetrics:
        t0 = time.monotonic()
        cmd = [
            "claude",
            "-p",
            task_prompt,
            "--output-format",
            "json",
            "--dangerously-skip-permissions",
        ]
        turns = 1
        errors = 0
        total_tokens = 0
        non_cached_tokens = 0
        cli_rc = 0
        raw_summary = ""

        try:
            proc = subprocess.run(
                cmd,
                cwd=str(cwd),
                capture_output=True,
                text=True,
                timeout=timeout_sec,
                env=self._clean_env(),
            )
            cli_rc = proc.returncode
            parsed = _extract_json_object(proc.stdout)
            if parsed:
                turns = int(parsed.get("num_turns") or 1)
                if parsed.get("is_error"):
                    errors += 1
                usage = parsed.get("usage")
                if isinstance(usage, dict):
                    inp = int(usage.get("input_tokens") or 0)
                    out = int(usage.get("output_tokens") or 0)
                    cache_create = int(usage.get("cache_creation_input_tokens") or 0)
                    cache_read = int(usage.get("cache_read_input_tokens") or 0)
                    non_cached_tokens = inp + out + cache_create
                    total_tokens = non_cached_tokens + cache_read
                elif isinstance(parsed.get("modelUsage"), dict):
                    for m_usage in parsed["modelUsage"].values():
                        if not isinstance(m_usage, dict):
                            continue
                        inp = int(m_usage.get("inputTokens") or m_usage.get("input_tokens") or 0)
                        out = int(m_usage.get("outputTokens") or m_usage.get("output_tokens") or 0)
                        cc = int(
                            m_usage.get("cacheCreationInputTokens")
                            or m_usage.get("cache_creation_input_tokens")
                            or 0
                        )
                        cr = int(
                            m_usage.get("cacheReadInputTokens")
                            or m_usage.get("cache_read_input_tokens")
                            or 0
                        )
                        non_cached_tokens += inp + out + cc
                        total_tokens += inp + out + cc + cr
                # Count visible tool errors in messages/permission_denials if present
                denials = parsed.get("permission_denials")
                if isinstance(denials, list):
                    errors += len(denials)
                result_text = str(parsed.get("result") or "")
                raw_summary = result_text[:800]
            else:
                raw_summary = (proc.stdout or proc.stderr or "")[:800]
                if cli_rc != 0:
                    errors += 1
        except subprocess.TimeoutExpired:
            elapsed = round(time.monotonic() - t0, 3)
            return AgentRunMetrics(
                passed=False,
                turns=turns,
                errors=1,
                tokens=total_tokens,
                elapsed_sec=elapsed,
                output_log=f"[claude] timed out after {timeout_sec}s",
                exit_code=124,
                non_cached_tokens=non_cached_tokens,
            )
        except OSError as exc:
            elapsed = round(time.monotonic() - t0, 3)
            return AgentRunMetrics(
                passed=False,
                turns=0,
                errors=1,
                tokens=0,
                elapsed_sec=elapsed,
                output_log=f"[claude] failed to invoke CLI: {exc}",
                exit_code=127,
                non_cached_tokens=0,
            )

        if verify_cmd and verify_cmd.strip():
            passed, verify_rc, verify_out = _run_shell_verify(verify_cmd, cwd)
        else:
            passed, verify_rc, verify_out = (cli_rc == 0), cli_rc, ""

        elapsed = round(time.monotonic() - t0, 3)
        output_log = (
            f"[claude] cli_rc={cli_rc} turns={turns} errors={errors} "
            f"tokens_total={total_tokens} tokens_non_cached={non_cached_tokens}\n"
            f"result={raw_summary}\n"
            f"verify_rc={verify_rc}\n{verify_out}"
        ).strip()[:2000]

        return AgentRunMetrics(
            passed=passed,
            turns=turns,
            errors=errors,
            tokens=total_tokens,
            elapsed_sec=elapsed,
            output_log=output_log,
            exit_code=verify_rc,
            non_cached_tokens=non_cached_tokens,
        )


class CodexCLIRunner(BaseRunner):
    """Adapter invoking the local logged-in `codex` CLI."""

    name: str = "codex"

    def __init__(self) -> None:
        self._fallback = HeuristicRunner(name="heuristic")

    def distill_skill(self, episode: Episode, repo_path: Path) -> Skill | None:
        if not shutil.which("codex"):
            return self._fallback.distill_skill(episode, repo_path)

        prompt = _build_distill_prompt(episode, repo_path)
        cmd = [
            "codex",
            "exec",
            "-s",
            "read-only",
            "--ephemeral",
            "-C",
            str(repo_path),
            prompt,
        ]
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(repo_path),
                capture_output=True,
                text=True,
                timeout=60,
            )
        except (subprocess.TimeoutExpired, OSError):
            return self._fallback.distill_skill(episode, repo_path)

        if proc.returncode != 0 or not proc.stdout.strip():
            return self._fallback.distill_skill(episode, repo_path)

        data = _extract_json_object(proc.stdout)
        if not data:
            return self._fallback.distill_skill(episode, repo_path)

        skill = _skill_from_json(data, episode, repo_path)
        if skill is None:
            return self._fallback.distill_skill(episode, repo_path)
        return skill

    def run_agent_task(
        self,
        task_prompt: str,
        cwd: Path,
        verify_cmd: str,
        timeout_sec: int = 180,
    ) -> AgentRunMetrics:
        t0 = time.monotonic()
        cmd = [
            "codex",
            "exec",
            "-s",
            "workspace-write",
            "--json",
            "--ephemeral",
            "-C",
            str(cwd),
            task_prompt,
        ]
        turns = 0
        tool_steps = 0
        errors = 0
        total_tokens = 0
        non_cached_tokens = 0
        cli_rc = 0
        last_message = ""
        cmd_history: list[str] = []

        try:
            proc = subprocess.run(
                cmd,
                cwd=str(cwd),
                capture_output=True,
                text=True,
                timeout=timeout_sec,
            )
            cli_rc = proc.returncode
            for raw_line in (proc.stdout or "").splitlines():
                line = raw_line.strip()
                if not line or not line.startswith("{"):
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                ev_type = str(ev.get("type") or "")
                if ev_type in ("turn.completed", "response.completed"):
                    turns += 1
                if ev_type in ("error", "turn.failed"):
                    errors += 1
                item = ev.get("item")
                if isinstance(item, dict) and ev_type == "item.completed":
                    itype = item.get("type")
                    if itype == "command_execution":
                        tool_steps += 1
                        exit_code = item.get("exit_code")
                        cmd_str = str(item.get("command") or "")[:120]
                        cmd_history.append(f"$ {cmd_str} (rc={exit_code})")
                        if isinstance(exit_code, int) and exit_code != 0:
                            errors += 1
                    elif itype == "file_change":
                        tool_steps += 1
                    elif itype == "agent_message" and item.get("text"):
                        last_message = str(item["text"])[:600]
                usage = ev.get("usage")
                if isinstance(usage, dict):
                    inp = int(usage.get("input_tokens") or 0)
                    cached = int(usage.get("cached_input_tokens") or 0)
                    out = int(usage.get("output_tokens") or 0)
                    if inp or out or cached:
                        non_cached_tokens += max(0, inp - cached) + out
                        total_tokens += inp + out
            # Count actual tool steps when Codex executes multi-step loops inside a single turn.completed
            turns = max(turns, tool_steps, 1)
            if cli_rc != 0 and errors == 0:
                errors = 1
        except subprocess.TimeoutExpired:
            elapsed = round(time.monotonic() - t0, 3)
            return AgentRunMetrics(
                passed=False,
                turns=max(1, turns),
                errors=errors + 1,
                tokens=total_tokens,
                elapsed_sec=elapsed,
                output_log=f"[codex] timed out after {timeout_sec}s",
                exit_code=124,
                non_cached_tokens=non_cached_tokens,
            )
        except OSError as exc:
            elapsed = round(time.monotonic() - t0, 3)
            return AgentRunMetrics(
                passed=False,
                turns=0,
                errors=1,
                tokens=0,
                elapsed_sec=elapsed,
                output_log=f"[codex] failed to invoke CLI: {exc}",
                exit_code=127,
                non_cached_tokens=0,
            )

        if verify_cmd and verify_cmd.strip():
            passed, verify_rc, verify_out = _run_shell_verify(verify_cmd, cwd)
        else:
            passed, verify_rc, verify_out = (cli_rc == 0), cli_rc, ""

        elapsed = round(time.monotonic() - t0, 3)
        cmds_block = "\n".join(cmd_history[:12])
        output_log = (
            f"[codex] cli_rc={cli_rc} steps={turns} errors={errors} "
            f"tokens_total={total_tokens} tokens_non_cached={non_cached_tokens}\n"
            f"commands:\n{cmds_block}\n"
            f"message={last_message}\n"
            f"verify_rc={verify_rc}\n{verify_out}"
        ).strip()[:2000]

        return AgentRunMetrics(
            passed=passed,
            turns=turns,
            errors=errors,
            tokens=total_tokens,
            elapsed_sec=elapsed,
            output_log=output_log,
            exit_code=verify_rc,
            non_cached_tokens=non_cached_tokens,
        )


def get_runner(name: str = "auto") -> BaseRunner:
    """Factory returning the concrete runner implementation."""
    resolved = detect_runner(name)
    if resolved == "claude":
        return ClaudeCLIRunner()
    if resolved == "codex":
        return CodexCLIRunner()
    if resolved == "demo":
        return HeuristicRunner(name="demo")
    return HeuristicRunner(name="heuristic")
