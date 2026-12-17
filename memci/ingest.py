"""Stage 1 — Deterministic Struggle Ingest for Claude Code and Codex JSONL logs."""

from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any

from memci.models import Episode, estimate_tokens, stable_id

_SHELL_TOOL_NAMES = {
    "bash",
    "shell",
    "shell_command",
    "exec_command",
    "run_command",
    "terminal",
    "local_shell_call",
    "container.exec",
}

_EDIT_TOOL_NAMES = {
    "edit",
    "write",
    "multiedit",
    "notebookedit",
    "write_file",
    "edit_file",
    "replace_file_content",
    "multi_replace_file_content",
    "apply_patch",
    "str_replace_editor",
    "create_file",
}

_EXIT_CODE_PATTERNS = [
    re.compile(r"exit\s+code\s*[:=]\s*(-?\d+)", re.IGNORECASE),
    re.compile(r"exited\s+with\s+(?:code|status)\s+(-?\d+)", re.IGNORECASE),
    re.compile(r"exit\s+status\s+(-?\d+)", re.IGNORECASE),
    re.compile(r"returned\s+non-zero\s+exit\s+status\s+(-?\d+)", re.IGNORECASE),
]

_ERROR_TEXT_RE = re.compile(
    r"(?:"
    r"Traceback\s*\(most recent call last\)"
    r"|\bTraceback\b"
    r"|command not found"
    r"|\bModuleNotFoundError\b"
    r"|\bImportError\b"
    r"|\bSyntaxError\b"
    r"|\bFileNotFoundError\b"
    r"|\bPermissionError\b"
    r"|\bAssertionError\b"
    r"|\bFAILED\b"
    r"|^(?:ERROR|FAIL|FATAL|ERR!):"
    r"|npm\s+(?:ERR!|error)"
    r"|No such file or directory"
    r"|segmentation fault"
    r")",
    re.MULTILINE,
)

_USER_CORRECTION_RE = re.compile(
    r"(?:^|\b)(?:"
    r"no,\s+"
    r"|don'?t\s+"
    r"|do\s+not\s+"
    r"|actually(?:,|\s+)"
    r"|instead\s+use\b"
    r"|never\s+"
    r"|stop\s+"
    r")",
    re.IGNORECASE,
)

_SYSTEM_MSG_PREFIXES = (
    "<environment_context",
    "<system",
    "<command-message",
    "<local-command",
    "<user_instructions",
    "<turn_aborted",
    "[Request interrupted",
)

_PATH_TOKEN_RE = re.compile(
    r"(?:^|[\s`\"'(])((?:\./)?[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+\.[A-Za-z0-9]{1,8})(?=$|[\s`\"'),:;])"
)

_PATCH_FILE_RE = re.compile(r"^\*\*\*\s+(?:Update|Add|Delete)\s+File:\s+(.+?)\s*$", re.MULTILINE)


def _episode_severity(ep: Episode) -> int:
    return ep.failed_cmds * 10000 + ep.turns_wasted * 2000 + ep.tokens_burned


def _repo_path_variants(repo_path: Path) -> set[Path]:
    raw = Path(repo_path).expanduser()
    variants = {raw}
    try:
        variants.add(raw.resolve())
    except OSError:
        pass
    return variants


def _claude_slugs(repo_path: Path) -> set[str]:
    slugs: set[str] = set()
    for p in _repo_path_variants(repo_path):
        s = str(p).rstrip("/")
        if not s:
            continue
        slugs.add(s.replace("/", "-"))
        slugs.add(re.sub(r"[^A-Za-z0-9-]", "-", s))
        slugs.add(re.sub(r"[^A-Za-z0-9_-]", "-", s))
    return slugs


def _path_matches_repo(candidate_cwd: str, repo_variants: set[Path]) -> bool:
    if not candidate_cwd or not candidate_cwd.strip():
        return False
    cand_raw = Path(candidate_cwd.strip()).expanduser()
    cand_variants = {cand_raw}
    try:
        cand_variants.add(cand_raw.resolve())
    except OSError:
        pass

    for cv in cand_variants:
        for rv in repo_variants:
            if cv == rv:
                return True
            try:
                cv.relative_to(rv)
                return True
            except ValueError:
                pass
    return False


def _normalize_repo_file(raw_path: str, repo_variants: set[Path]) -> str:
    cleaned = raw_path.strip().strip("'\"")
    if not cleaned:
        return ""
    p = Path(cleaned)
    if p.is_absolute():
        p_variants = [p]
        try:
            p_variants.append(p.resolve())
        except OSError:
            pass
        for pv in p_variants:
            for rv in repo_variants:
                try:
                    return pv.relative_to(rv).as_posix()
                except ValueError:
                    pass
        return p.as_posix()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


def _extract_files_from_text(text: str, repo_variants: set[Path]) -> list[str]:
    if not text:
        return []
    found: list[str] = []
    seen: set[str] = set()
    for m in _PATH_TOKEN_RE.finditer(text):
        token = m.group(1)
        if "://" in token:
            continue
        norm = _normalize_repo_file(token, repo_variants)
        if norm and norm not in seen:
            seen.add(norm)
            found.append(norm)
    return found


def _flatten_content(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                text = item.get("text") or item.get("content")
                if isinstance(text, str):
                    parts.append(text)
        return "\n".join(parts)
    if isinstance(content, dict):
        text = content.get("text") or content.get("output") or content.get("content")
        if isinstance(text, str):
            return text
    return str(content)


def _normalize_command(cmd_val: Any) -> str:
    if isinstance(cmd_val, str):
        return cmd_val.strip()
    if isinstance(cmd_val, list):
        parts = [str(x) for x in cmd_val]
        # Unwrap common `["bash", "-lc", "<cmd>"]` / `["sh", "-c", "<cmd>"]` wrappers.
        if (
            len(parts) >= 3
            and Path(parts[0]).name in {"bash", "sh", "zsh"}
            and parts[1] in {"-c", "-lc", "-cl"}
        ):
            return parts[2].strip()
        return " ".join(parts).strip()
    return ""


def _parse_shell_output(raw_output: Any, explicit_is_error: bool | None = None, explicit_exit_code: int | None = None) -> tuple[str, bool]:
    """Return (output_text, failed)."""
    exit_code = explicit_exit_code
    text = ""

    if isinstance(raw_output, dict):
        if "exit_code" in raw_output and exit_code is None:
            try:
                exit_code = int(raw_output["exit_code"])
            except (ValueError, TypeError):
                pass
        meta = raw_output.get("metadata")
        if isinstance(meta, dict) and "exit_code" in meta and exit_code is None:
            try:
                exit_code = int(meta["exit_code"])
            except (ValueError, TypeError):
                pass
        text = _flatten_content(raw_output.get("output") or raw_output.get("content") or raw_output)
    elif isinstance(raw_output, str):
        stripped = raw_output.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, dict) and ("output" in parsed or "metadata" in parsed or "exit_code" in parsed):
                    return _parse_shell_output(parsed, explicit_is_error=explicit_is_error, explicit_exit_code=exit_code)
            except ValueError:
                pass
        text = raw_output
    else:
        text = _flatten_content(raw_output)

    if exit_code is None:
        for pat in _EXIT_CODE_PATTERNS:
            m = pat.search(text)
            if m:
                try:
                    exit_code = int(m.group(1))
                    break
                except ValueError:
                    pass

    if explicit_is_error is True:
        return text, True
    if exit_code is not None:
        return text, exit_code != 0
    if _ERROR_TEXT_RE.search(text):
        return text, True
    return text, False


def _detect_file_cwd_and_source(path: Path) -> tuple[str, str]:
    """Inspect initial lines of a JSONL file to extract cwd and infer source ('claude'|'codex')."""
    detected_cwd = ""
    detected_source = ""
    try:
        with path.open("r", encoding="utf-8", errors="ignore") as fh:
            for idx, line in enumerate(fh):
                if idx >= 40:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue

                rec_type = str(obj.get("type", ""))
                if rec_type in {"session_meta", "response_item", "event_msg", "turn_context", "function_call", "function_call_output"}:
                    detected_source = "codex"
                elif rec_type in {"assistant", "user"} and isinstance(obj.get("message"), dict):
                    detected_source = "claude"

                if not detected_cwd:
                    if isinstance(obj.get("cwd"), str) and obj["cwd"].strip():
                        detected_cwd = obj["cwd"].strip()
                    else:
                        payload = obj.get("payload")
                        if isinstance(payload, dict) and isinstance(payload.get("cwd"), str) and payload["cwd"].strip():
                            detected_cwd = payload["cwd"].strip()
                        else:
                            # Fallback: `<cwd>...</cwd>` inside environment_context
                            m = re.search(r"<cwd>([^<]+)</cwd>", line)
                            if m:
                                detected_cwd = m.group(1).strip()

                if detected_cwd and detected_source:
                    break
    except OSError:
        pass
    return detected_cwd, detected_source


def _discover_log_files(
    repo_path: Path,
    claude_root: Path | None,
    codex_root: Path | None,
    extra_files: list[Path] | None,
    max_sessions: int,
) -> list[tuple[Path, str]]:
    """Return list of (jsonl_path, source_hint) matching repo_path, up to max_sessions."""
    repo_variants = _repo_path_variants(repo_path)
    slugs = _claude_slugs(repo_path)
    seen_paths: set[Path] = set()
    results: list[tuple[Path, str]] = []

    def _add(p: Path, source_hint: str) -> None:
        try:
            key = p.resolve()
        except OSError:
            key = p
        if key not in seen_paths and p.is_file():
            seen_paths.add(key)
            results.append((p, source_hint))

    # 1. Explicit extra_files always included first.
    if extra_files:
        for ef in extra_files:
            p = Path(ef).expanduser()
            if p.is_file():
                _, inferred = _detect_file_cwd_and_source(p)
                _add(p, inferred or "claude")

    # 2. Claude Code transcripts under claude_root.
    c_root = Path(claude_root).expanduser() if claude_root is not None else (Path.home() / ".claude" / "projects")
    claude_candidates: list[Path] = []
    if c_root.is_dir():
        for child in c_root.iterdir():
            if child.is_dir() and child.name in slugs:
                claude_candidates.extend(child.rglob("*.jsonl"))
        # If claude_root itself contains jsonl files or non-standard dirs with matching cwd.
        if not claude_candidates:
            all_jsonl = sorted(
                c_root.rglob("*.jsonl"),
                key=lambda x: x.stat().st_mtime if x.exists() else 0.0,
                reverse=True,
            )
            for jf in all_jsonl[: max_sessions * 4]:
                cwd, _ = _detect_file_cwd_and_source(jf)
                if _path_matches_repo(cwd, repo_variants):
                    claude_candidates.append(jf)

    claude_candidates.sort(key=lambda x: x.stat().st_mtime if x.exists() else 0.0, reverse=True)
    for jf in claude_candidates:
        if len(results) >= max_sessions:
            break
        _add(jf, "claude")

    # 3. Codex transcripts under codex_root.
    x_root = Path(codex_root).expanduser() if codex_root is not None else (Path.home() / ".codex" / "sessions")
    if x_root.is_dir() and len(results) < max_sessions:
        codex_files = sorted(
            x_root.rglob("*.jsonl"),
            key=lambda x: x.stat().st_mtime if x.exists() else 0.0,
            reverse=True,
        )
        for jf in codex_files[: max_sessions * 6]:
            if len(results) >= max_sessions:
                break
            cwd, _ = _detect_file_cwd_and_source(jf)
            if _path_matches_repo(cwd, repo_variants):
                _add(jf, "codex")

    return results[:max_sessions]


def _extract_usage_tokens(usage: Any) -> int:
    if not isinstance(usage, dict):
        return 0
    if isinstance(usage.get("total_tokens"), int):
        return max(0, int(usage["total_tokens"]))
    total = 0
    for key in (
        "input_tokens",
        "output_tokens",
        "cache_creation_input_tokens",
        "cache_read_input_tokens",
    ):
        val = usage.get(key)
        if isinstance(val, int) and val > 0:
            total += val
    return total


def _parse_session_file(
    file_path: Path,
    source_hint: str,
    repo_variants: set[Path],
) -> tuple[str, str, list[dict[str, Any]], int]:
    """Parse a Claude Code or Codex JSONL session into normalized events.

    Returns (source, session_id, events, total_tokens).
    """
    session_id = file_path.stem
    source = source_hint
    events: list[dict[str, Any]] = []

    pending_calls: dict[str, dict[str, Any]] = {}
    seen_tool_use_ids: set[str] = set()
    msg_usage_seen: dict[str, int] = {}
    codex_prev_cumulative_tokens = 0
    total_tokens = 0
    pending_tokens = 0

    def _consume_tokens(delta: int) -> None:
        nonlocal total_tokens, pending_tokens
        if delta > 0:
            total_tokens += delta
            pending_tokens += delta

    def _take_pending_tokens() -> int:
        nonlocal pending_tokens
        t = pending_tokens
        pending_tokens = 0
        return t

    def _record_tool_use(call_id: str, tool_name: str, tool_input: Any) -> None:
        if call_id and call_id in seen_tool_use_ids:
            return
        if call_id:
            seen_tool_use_ids.add(call_id)

        lname = tool_name.strip().lower()
        parsed_input: dict[str, Any] = {}
        raw_input_str = ""
        if isinstance(tool_input, dict):
            parsed_input = tool_input
        elif isinstance(tool_input, str):
            raw_input_str = tool_input
            try:
                maybe = json.loads(tool_input)
                if isinstance(maybe, dict):
                    parsed_input = maybe
            except ValueError:
                pass

        if lname in _SHELL_TOOL_NAMES:
            cmd = _normalize_command(
                parsed_input.get("command")
                or parsed_input.get("cmd")
                or parsed_input.get("CommandLine")
                or raw_input_str
            )
            pending_calls[call_id or f"anon_{len(pending_calls)}"] = {
                "kind": "shell",
                "name": tool_name,
                "command": cmd,
                "tokens": _take_pending_tokens(),
            }
        elif lname in _EDIT_TOOL_NAMES:
            paths: list[str] = []
            for key in ("file_path", "path", "target_file", "TargetFile", "filename"):
                val = parsed_input.get(key)
                if isinstance(val, str) and val.strip():
                    paths.append(_normalize_repo_file(val, repo_variants))
            patch_text = str(parsed_input.get("patch") or parsed_input.get("input") or raw_input_str)
            if patch_text:
                for m in _PATCH_FILE_RE.finditer(patch_text):
                    paths.append(_normalize_repo_file(m.group(1), repo_variants))
            tok = _take_pending_tokens()
            for idx_p, rel in enumerate(paths):
                if rel:
                    events.append(
                        {
                            "kind": "file_edit",
                            "path": rel,
                            "tokens": tok if idx_p == 0 else 0,
                        }
                    )
            if call_id:
                pending_calls[call_id] = {"kind": "edit", "name": tool_name, "files": paths}
        else:
            if call_id:
                pending_calls[call_id] = {
                    "kind": "other",
                    "name": tool_name,
                    "tokens": _take_pending_tokens(),
                }
            else:
                events.append(
                    {
                        "kind": "other_tool",
                        "name": tool_name,
                        "tokens": _take_pending_tokens(),
                        "failed": False,
                    }
                )

    def _record_tool_result(
        call_id: str,
        raw_output: Any,
        explicit_is_error: bool | None = None,
        explicit_exit_code: int | None = None,
    ) -> None:
        call_info = pending_calls.pop(call_id, None) if call_id else None
        out_text, failed = _parse_shell_output(
            raw_output,
            explicit_is_error=explicit_is_error,
            explicit_exit_code=explicit_exit_code,
        )
        tok = _take_pending_tokens()
        if call_info is not None and call_info.get("kind") == "shell":
            cmd = str(call_info.get("command", ""))
            files = _extract_files_from_text(f"{cmd}\n{out_text}", repo_variants)
            events.append(
                {
                    "kind": "shell_result",
                    "command": cmd,
                    "output": out_text,
                    "failed": failed,
                    "tokens": int(call_info.get("tokens", 0)) + tok,
                    "files": files,
                }
            )
        elif call_info is not None and call_info.get("kind") == "edit":
            if failed:
                events.append(
                    {
                        "kind": "other_tool",
                        "name": str(call_info.get("name", "edit")),
                        "tokens": tok,
                        "failed": True,
                    }
                )
        elif call_info is not None:
            events.append(
                {
                    "kind": "other_tool",
                    "name": str(call_info.get("name", "tool")),
                    "tokens": int(call_info.get("tokens", 0)) + tok,
                    "failed": failed,
                }
            )

    def _record_user_text(text: str) -> None:
        cleaned = text.strip()
        if not cleaned:
            return
        if any(cleaned.startswith(pref) for pref in _SYSTEM_MSG_PREFIXES):
            return
        events.append({"kind": "user_msg", "text": cleaned, "tokens": _take_pending_tokens()})

    try:
        with file_path.open("r", encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(rec, dict):
                    continue

                # Capture session_id if present.
                for sid_key in ("sessionId", "session_id"):
                    if isinstance(rec.get(sid_key), str) and rec[sid_key].strip():
                        session_id = rec[sid_key].strip()

                rec_type = str(rec.get("type", ""))

                # --- Codex session_meta ---
                if rec_type == "session_meta":
                    source = "codex"
                    payload = rec.get("payload")
                    if isinstance(payload, dict) and isinstance(payload.get("id"), str) and payload["id"].strip():
                        session_id = payload["id"].strip()
                    continue

                # --- Codex event_msg ---
                if rec_type == "event_msg":
                    source = "codex"
                    payload = rec.get("payload")
                    if not isinstance(payload, dict):
                        continue
                    ptype = str(payload.get("type", ""))
                    if ptype == "token_count":
                        info = payload.get("info")
                        if isinstance(info, dict):
                            total_usage = info.get("total_token_usage")
                            last_usage = info.get("last_token_usage")
                            cum = _extract_usage_tokens(total_usage)
                            if cum > codex_prev_cumulative_tokens:
                                _consume_tokens(cum - codex_prev_cumulative_tokens)
                                codex_prev_cumulative_tokens = cum
                            elif cum == 0:
                                _consume_tokens(_extract_usage_tokens(last_usage))
                    elif ptype == "user_message":
                        msg_txt = payload.get("message") or payload.get("text") or ""
                        if isinstance(msg_txt, str):
                            _record_user_text(msg_txt)
                    elif ptype == "exec_command_end":
                        cmd = _normalize_command(payload.get("command") or payload.get("cmd"))
                        ec = payload.get("exit_code")
                        out = payload.get("aggregated_output") or payload.get("output") or ""
                        out_text, failed = _parse_shell_output(
                            out, explicit_exit_code=int(ec) if isinstance(ec, int) else None
                        )
                        events.append(
                            {
                                "kind": "shell_result",
                                "command": cmd,
                                "output": out_text,
                                "failed": failed,
                                "tokens": _take_pending_tokens(),
                                "files": _extract_files_from_text(f"{cmd}\n{out_text}", repo_variants),
                            }
                        )
                    continue

                # --- Codex response_item ---
                if rec_type == "response_item":
                    source = "codex"
                    payload = rec.get("payload")
                    if not isinstance(payload, dict):
                        continue
                    ptype = str(payload.get("type", ""))
                    if ptype == "function_call":
                        _record_tool_use(
                            str(payload.get("call_id", "")),
                            str(payload.get("name", "")),
                            payload.get("arguments"),
                        )
                    elif ptype == "custom_tool_call":
                        _record_tool_use(
                            str(payload.get("call_id", "")),
                            str(payload.get("name", "")),
                            payload.get("input"),
                        )
                    elif ptype in {"function_call_output", "custom_tool_call_output"}:
                        ec = payload.get("exit_code")
                        _record_tool_result(
                            str(payload.get("call_id", "")),
                            payload.get("output"),
                            explicit_exit_code=int(ec) if isinstance(ec, int) else None,
                        )
                    elif ptype == "message" and payload.get("role") == "user":
                        _record_user_text(_flatten_content(payload.get("content")))
                    continue

                # --- Simplified top-level Codex records ---
                if rec_type == "function_call":
                    source = "codex"
                    _record_tool_use(
                        str(rec.get("call_id", "")),
                        str(rec.get("name", "")),
                        rec.get("arguments"),
                    )
                    continue
                if rec_type == "function_call_output":
                    source = "codex"
                    ec = rec.get("exit_code")
                    _record_tool_result(
                        str(rec.get("call_id", "")),
                        rec.get("output"),
                        explicit_exit_code=int(ec) if isinstance(ec, int) else None,
                    )
                    continue
                if rec_type == "user_message":
                    _record_user_text(str(rec.get("message") or rec.get("text") or ""))
                    continue

                # --- Claude Code JSONL records (and simplified role/content records) ---
                msg = rec.get("message") if isinstance(rec.get("message"), dict) else None
                role = ""
                content: Any = None
                if msg is not None:
                    if rec_type in {"assistant", "user"}:
                        source = "claude" if source != "demo" else source
                    role = str(msg.get("role") or rec_type)
                    content = msg.get("content")
                    usage = msg.get("usage")
                    if isinstance(usage, dict):
                        msg_id = str(msg.get("id") or rec.get("uuid") or "")
                        toks = _extract_usage_tokens(usage)
                        if msg_id:
                            prev = msg_usage_seen.get(msg_id, 0)
                            if toks > prev:
                                _consume_tokens(toks - prev)
                                msg_usage_seen[msg_id] = toks
                        else:
                            _consume_tokens(toks)
                elif rec.get("role") in {"assistant", "user"}:
                    role = str(rec["role"])
                    content = rec.get("content")
                    if isinstance(rec.get("usage"), dict):
                        _consume_tokens(_extract_usage_tokens(rec["usage"]))

                if role == "assistant":
                    if isinstance(content, list):
                        for block in content:
                            if not isinstance(block, dict):
                                continue
                            if block.get("type") == "tool_use":
                                _record_tool_use(
                                    str(block.get("id", "")),
                                    str(block.get("name", "")),
                                    block.get("input"),
                                )
                elif role == "user":
                    if isinstance(content, str):
                        _record_user_text(content)
                    elif isinstance(content, list):
                        user_text_parts: list[str] = []
                        for block in content:
                            if isinstance(block, str):
                                user_text_parts.append(block)
                            elif isinstance(block, dict):
                                btype = block.get("type")
                                if btype == "tool_result":
                                    _record_tool_result(
                                        str(block.get("tool_use_id", "")),
                                        block.get("content"),
                                        explicit_is_error=block.get("is_error")
                                        if isinstance(block.get("is_error"), bool)
                                        else None,
                                    )
                                elif btype in {"text", "input_text"} and isinstance(block.get("text"), str):
                                    user_text_parts.append(block["text"])
                        if user_text_parts:
                            _record_user_text("\n".join(user_text_parts))
    except OSError:
        pass

    return source or "claude", session_id, events, total_tokens


def _extract_episodes_from_events(
    *,
    run_id: str,
    source: str,
    session_id: str,
    events: list[dict[str, Any]],
    total_tokens: int,
    repo_variants: set[Path],
) -> list[Episode]:
    episodes: list[Episode] = []

    # 1. Command failure chains (cmd_fail_chain)
    fail_chain: list[dict[str, Any]] = []
    chain_files: list[str] = []

    def _flush_chain(working_ev: dict[str, Any] | None) -> None:
        nonlocal fail_chain, chain_files
        if not fail_chain:
            return
        if working_ev is None and len(fail_chain) < 2:
            fail_chain = []
            chain_files = []
            return

        failed_cmd = next((e["command"] for e in fail_chain if e.get("command")), "")
        working_cmd = str(working_ev.get("command", "")) if working_ev is not None else ""
        excerpt_lines: list[str] = []
        for idx, fe in enumerate(fail_chain[:3], start=1):
            err_snip = fe["output"].strip().replace("\r", "")[:220]
            excerpt_lines.append(f"[fail {idx}] $ {fe['command']}\n{err_snip}")
        if working_ev is not None:
            ok_snip = working_ev["output"].strip().replace("\r", "")[:160]
            excerpt_lines.append(f"[pass] $ {working_cmd}\n{ok_snip}")
        trace_excerpt = "\n---\n".join(excerpt_lines)[:1200]

        tok_sum = sum(int(e.get("tokens", 0)) for e in fail_chain) + (
            int(working_ev.get("tokens", 0)) if working_ev is not None else 0
        )
        if tok_sum <= 0:
            tok_sum = estimate_tokens(trace_excerpt)

        files_unique: list[str] = []
        seen_f: set[str] = set()
        all_f = list(chain_files) + (list(working_ev.get("files", [])) if working_ev else [])
        for f in all_f:
            if f and f not in seen_f:
                seen_f.add(f)
                files_unique.append(f)

        if working_cmd:
            summary = (
                f"Command failed {len(fail_chain)}x (`{failed_cmd[:70]}`) "
                f"before passing with `{working_cmd[:70]}`"
            )
        else:
            summary = f"Command failed {len(fail_chain)}x consecutively (`{failed_cmd[:80]}`)"

        ep_id = stable_id("ep", source, session_id, "cmd_fail_chain", failed_cmd, working_cmd)
        episodes.append(
            Episode(
                id=ep_id,
                run_id=run_id,
                source=source,
                session_id=session_id,
                kind="cmd_fail_chain",
                summary=summary,
                turns_wasted=len(fail_chain),
                failed_cmds=len(fail_chain),
                tokens_burned=tok_sum,
                files=files_unique,
                failed_command=failed_cmd,
                working_command=working_cmd,
                trace_excerpt=trace_excerpt,
            )
        )
        fail_chain = []
        chain_files = []

    for ev in events:
        if ev["kind"] == "shell_result":
            if ev["failed"]:
                fail_chain.append(ev)
                chain_files.extend(ev.get("files", []))
            else:
                if fail_chain:
                    _flush_chain(ev)
        elif ev["kind"] == "file_edit":
            if fail_chain and ev.get("path"):
                chain_files.append(ev["path"])
    _flush_chain(None)

    # 2. File thrash (>= 3 edits to same file path in one session)
    edit_counts: dict[str, int] = {}
    edit_tokens: dict[str, int] = {}
    total_shell_errors = sum(1 for e in events if e["kind"] == "shell_result" and e["failed"])
    for ev in events:
        if ev["kind"] == "file_edit" and ev.get("path"):
            p = ev["path"]
            edit_counts[p] = edit_counts.get(p, 0) + 1
            edit_tokens[p] = edit_tokens.get(p, 0) + int(ev.get("tokens", 0))

    for rel_path, count in edit_counts.items():
        if count >= 3:
            tok = edit_tokens.get(rel_path, 0)
            if tok <= 0:
                tok = count * 400
            ep_id = stable_id("ep", source, session_id, "file_thrash", rel_path)
            episodes.append(
                Episode(
                    id=ep_id,
                    run_id=run_id,
                    source=source,
                    session_id=session_id,
                    kind="file_thrash",
                    summary=f"Edited `{rel_path}` {count} times in one session (file thrash)",
                    turns_wasted=count,
                    failed_cmds=min(total_shell_errors, count),
                    tokens_burned=tok,
                    files=[rel_path],
                    trace_excerpt=f"Repeated edits ({count}x) to `{rel_path}` in session `{session_id}`.",
                )
            )

    # 3. User corrections
    recent_errors = 0
    for idx, ev in enumerate(events):
        if ev["kind"] == "shell_result" and ev["failed"]:
            recent_errors += 1
        elif ev["kind"] == "user_msg":
            text = ev["text"]
            if _USER_CORRECTION_RE.search(text):
                first_line = text.splitlines()[0].strip()[:120]
                tok = int(ev.get("tokens", 0)) or estimate_tokens(text)
                mentioned_files = _extract_files_from_text(text, repo_variants)
                ep_id = stable_id("ep", source, session_id, "user_correction", first_line[:80])
                episodes.append(
                    Episode(
                        id=ep_id,
                        run_id=run_id,
                        source=source,
                        session_id=session_id,
                        kind="user_correction",
                        summary=f"User correction: {first_line}",
                        turns_wasted=max(1, recent_errors),
                        failed_cmds=recent_errors,
                        tokens_burned=tok,
                        files=mentioned_files,
                        trace_excerpt=text[:800],
                    )
                )
            recent_errors = 0

    # 4. High waste (prompt subtree with >= 40k tokens, >= 8 tool calls, or >= 4 errors)
    subtrees: list[dict[str, Any]] = []
    current: dict[str, Any] = {
        "prompt": "",
        "tools": 0,
        "errors": 0,
        "tokens": 0,
        "files": [],
    }
    for ev in events:
        if ev["kind"] == "user_msg":
            if current["tools"] > 0 or current["tokens"] > 0:
                subtrees.append(current)
            current = {
                "prompt": ev["text"][:120],
                "tools": 0,
                "errors": 0,
                "tokens": int(ev.get("tokens", 0)),
                "files": [],
            }
        else:
            current["tools"] += 1
            current["tokens"] += int(ev.get("tokens", 0))
            if ev.get("failed"):
                current["errors"] += 1
            if ev["kind"] == "file_edit" and ev.get("path"):
                current["files"].append(ev["path"])
            elif ev["kind"] == "shell_result":
                current["files"].extend(ev.get("files", []))
    if current["tools"] > 0 or current["tokens"] > 0:
        subtrees.append(current)

    emitted_high_waste = False
    for idx, st in enumerate(subtrees):
        if st["tokens"] >= 40_000 or st["tools"] >= 8 or st["errors"] >= 4:
            emitted_high_waste = True
            uniq_files = list(dict.fromkeys(st["files"]))
            ep_id = stable_id("ep", source, session_id, "high_waste", str(idx), st["prompt"][:40])
            episodes.append(
                Episode(
                    id=ep_id,
                    run_id=run_id,
                    source=source,
                    session_id=session_id,
                    kind="high_waste",
                    summary=(
                        f"High-waste turn: {st['tools']} tool calls, "
                        f"{st['errors']} errors, {st['tokens']:,} tokens"
                    ),
                    turns_wasted=st["tools"],
                    failed_cmds=st["errors"],
                    tokens_burned=st["tokens"] or st["tools"] * 500,
                    files=uniq_files[:10],
                    trace_excerpt=f"Prompt: {st['prompt']}\nTools: {st['tools']}, Errors: {st['errors']}, Tokens: {st['tokens']}",
                )
            )

    if not emitted_high_waste and (total_tokens >= 40_000 or total_shell_errors >= 4):
        ep_id = stable_id("ep", source, session_id, "high_waste", "session")
        episodes.append(
            Episode(
                id=ep_id,
                run_id=run_id,
                source=source,
                session_id=session_id,
                kind="high_waste",
                summary=(
                    f"High-waste session `{session_id}`: "
                    f"{total_shell_errors} errors, {total_tokens:,} tokens"
                ),
                turns_wasted=max(1, total_shell_errors),
                failed_cmds=total_shell_errors,
                tokens_burned=total_tokens,
                files=[],
                trace_excerpt=f"Session `{session_id}` burned {total_tokens:,} tokens with {total_shell_errors} failed commands.",
            )
        )

    return episodes


def ingest_repo_logs(
    repo_path: Path,
    run_id: str = "manual",
    claude_root: Path | None = None,
    codex_root: Path | None = None,
    extra_files: list[Path] | None = None,
    max_sessions: int = 80,
) -> list[Episode]:
    """Scan Claude Code & Codex JSONL session logs for repo_path and return deduplicated struggle episodes."""
    repo_root = Path(repo_path).expanduser()
    repo_variants = _repo_path_variants(repo_root)

    log_files = _discover_log_files(
        repo_path=repo_root,
        claude_root=claude_root,
        codex_root=codex_root,
        extra_files=extra_files,
        max_sessions=max_sessions,
    )

    by_id: dict[str, Episode] = {}
    for file_path, source_hint in log_files:
        source, session_id, events, total_tokens = _parse_session_file(
            file_path=file_path,
            source_hint=source_hint,
            repo_variants=repo_variants,
        )
        if not events:
            continue
        session_eps = _extract_episodes_from_events(
            run_id=run_id,
            source=source,
            session_id=session_id,
            events=events,
            total_tokens=total_tokens,
            repo_variants=repo_variants,
        )
        for ep in session_eps:
            existing = by_id.get(ep.id)
            if existing is None or _episode_severity(ep) > _episode_severity(existing):
                by_id[ep.id] = ep

    result = list(by_id.values())
    result.sort(key=_episode_severity, reverse=True)
    return result
