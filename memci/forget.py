"""Stage 2 — Active Forgetting: deterministic git-grounded staleness & contradiction pruner."""

from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
from typing import Any

from memci.models import Skill

_MEMORY_FILES = ("CLAUDE.md", "AGENTS.md", ".claude/MEMORY.md")

_BACKTICK_RE = re.compile(r"`([^`\n]+)`")

_KNOWN_EXTENSIONS = {
    ".py", ".pyi", ".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx",
    ".sh", ".bash", ".zsh", ".fish", ".ps1",
    ".md", ".rst", ".txt", ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf",
    ".sql", ".graphql", ".proto", ".xml", ".csv", ".html", ".htm", ".css", ".scss",
    ".go", ".rs", ".rb", ".java", ".kt", ".scala", ".c", ".h", ".cc", ".cpp", ".hpp",
    ".cs", ".php", ".swift", ".ex", ".exs", ".erl", ".hs", ".lua", ".r", ".jl",
    ".tf", ".hcl", ".mk", ".lock", ".env", ".service", ".dockerfile",
}

_KNOWN_ROOT_DIRS = {
    "src", "lib", "bin", "scripts", "script", "tests", "test", "app", "apps",
    "pkg", "pkgs", "cmd", "docs", "doc", "config", "configs", "tools", "tool",
    ".github", ".claude", "memci", "demo", "internal", "packages", "services",
    "api", "web", "server", "client", "migrations", "infra", "deploy", "ci",
}

_PLACEHOLDER_SEGMENTS = {
    "path", "to", "foo", "bar", "baz", "example", "your-app", "my-app", "xxx", "yyy",
}
_MAKE_ENGLISH_STOPWORDS = {
    "sure", "it", "the", "a", "an", "this", "that", "these", "those", "changes",
    "sense", "clear", "use", "up", "out", "new", "your", "our", "all", "any",
    "every", "small", "minimal", "focused", "clean", "explicit", "no", "not",
}

_PATH_SHAPE_RE = re.compile(r"^(?:\./)?[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*$")

_NPM_RUN_RE = re.compile(r"\b(?:npm|pnpm|yarn|bun)\s+run\s+([A-Za-z0-9_.:-]+)")
_MAKE_TARGET_RE = re.compile(r"\bmake\s+(?:-[A-Za-z0-9]+\s+)*([A-Za-z0-9_.-]+)")
_MAKEFILE_DEF_RE = re.compile(r"^([A-Za-z0-9_.-]+)\s*:(?!=)")
_MAKEFILE_PHONY_RE = re.compile(r"^\.PHONY\s*:\s*(.+)$")

# Mutually exclusive tool / workflow preference groups for contradiction detection.
_CONTRADICTION_GROUPS: list[tuple[str, tuple[str, ...]]] = [
    ("python_test_runner", ("pytest", "unittest")),
    ("js_package_manager", ("npm", "pnpm", "yarn", "bun")),
    ("python_formatter", ("black", "ruff")),
    ("python_package_manager", ("pip", "uv", "poetry", "pipenv")),
    ("indentation_style", ("tabs", "spaces")),
]

_POSITIVE_VERB_RE = re.compile(
    r"\b(?:always\s+use|must\s+use|only\s+use|use|prefer|run|format\s+with|lint\s+with|tests?\s+with|install\s+with)\s+`?([A-Za-z0-9_.-]+)`?",
    re.IGNORECASE,
)
_NEGATIVE_PREFIX_RE = re.compile(
    r"(?:never|don'?t|do\s+not|avoid|instead\s+of|rather\s+than|not|stop\s+using|no\s+longer)\s+(?:use\s+|run\s+|prefer\s+|using\s+)?$",
    re.IGNORECASE,
)


def _make_finding(
    *,
    kind: str,
    source_file: str,
    line_no: int,
    rule_text: str,
    missing_ref: str = "",
    deleted_commit: str = "",
    skill_id: str = "",
    reason: str = "",
) -> dict[str, Any]:
    return {
        "kind": kind,
        "source_file": source_file,
        "line_no": int(line_no),
        "rule_text": rule_text,
        "missing_ref": missing_ref,
        "deleted_commit": deleted_commit,
        "skill_id": skill_id,
        "reason": reason,
    }


def _run_git(repo_path: Path, args: list[str]) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(repo_path),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        return proc.returncode, proc.stdout
    except (OSError, subprocess.SubprocessError):
        return 1, ""


_MIME_PREFIXES = {
    "application", "text", "image", "audio", "video", "multipart", "font", "message",
}

def _git_ls_files(repo_path: Path) -> set[str]:
    files: set[str] = set()
    rc, out = _run_git(repo_path, ["ls-files"])
    if rc == 0:
        files.update(line.strip() for line in out.splitlines() if line.strip())
    rc2, out2 = _run_git(repo_path, ["ls-tree", "-r", "--name-only", "HEAD"])
    if rc2 == 0:
        files.update(line.strip() for line in out2.splitlines() if line.strip())
    return files


def _git_deleted_commit(repo_path: Path, rel_path: str) -> str:
    rc, out = _run_git(
        repo_path,
        ["log", "-n", "1", "--diff-filter=D", "--format=%h", "--", rel_path],
    )
    if rc == 0 and out.strip():
        return out.strip().splitlines()[0].strip()
    return ""


def _load_package_scripts(repo_path: Path) -> set[str] | None:
    pkg = repo_path / "package.json"
    if not pkg.is_file():
        return None
    try:
        data = json.loads(pkg.read_text(encoding="utf-8", errors="ignore"))
        scripts = data.get("scripts")
        if isinstance(scripts, dict):
            return {str(k) for k in scripts.keys()}
        return set()
    except (OSError, ValueError):
        return None


def _load_makefile_targets(repo_path: Path) -> set[str] | None:
    for name in ("Makefile", "makefile", "GNUmakefile"):
        mf = repo_path / name
        if mf.is_file():
            targets: set[str] = set()
            try:
                for line in mf.read_text(encoding="utf-8", errors="ignore").splitlines():
                    phony = _MAKEFILE_PHONY_RE.match(line)
                    if phony:
                        for t in phony.group(1).split():
                            if t and not t.startswith("."):
                                targets.add(t)
                        continue
                    m = _MAKEFILE_DEF_RE.match(line)
                    if m:
                        target = m.group(1)
                        if not target.startswith("."):
                            targets.add(target)
            except OSError:
                return None
            return targets
    return None


def _is_path_like_token(token: str, repo_top_dirs: set[str]) -> str | None:
    """Return normalized relative path if token looks like a repo file/script path, else None."""
    cleaned = token.strip().strip("'\"(),;:")
    if not cleaned:
        return None
    if any(ch in cleaned for ch in (" ", "\t", "*", "?", "[", "]", "<", ">", "{", "}", "$", "|", "&", ";", "=")):
        return None
    if "://" in cleaned or cleaned.startswith("-") or cleaned.startswith("/") or cleaned.startswith("~"):
        return None
    if cleaned in {".", "..", "./", "../"} or ".." in cleaned.split("/"):
        return None
    if not _PATH_SHAPE_RE.match(cleaned):
        return None

    starts_dot_slash = cleaned.startswith("./")
    rel = cleaned
    while rel.startswith("./"):
        rel = rel[2:]
    if not rel:
        return None

    parts = rel.split("/")
    first = parts[0]
    last = parts[-1]
    suffix = Path(last).suffix.lower()

    # Skip obvious documentation placeholders like `path/to/test.py` or `foo/bar.ts`
    low_parts = [p.lower() for p in parts]
    if len(low_parts) >= 2 and low_parts[0] == "path" and low_parts[1] == "to":
        return None
    if any(p in _PLACEHOLDER_SEGMENTS for p in low_parts[:-1]) and low_parts[0] in _PLACEHOLDER_SEGMENTS:
        return None

    if len(parts) >= 2:
        if first.lower() in _MIME_PREFIXES and not suffix:
            return None
        if suffix in _KNOWN_EXTENSIONS:
            return rel
        if starts_dot_slash:
            return rel
        if first in _KNOWN_ROOT_DIRS or first in repo_top_dirs:
            return rel
        return None

    # Single-segment token: only treat as path if it starts with `./` or has a strong code/script extension.
    if starts_dot_slash:
        return rel
    if suffix in {
        ".py", ".sh", ".bash", ".zsh", ".js", ".ts", ".tsx", ".jsx",
        ".go", ".rs", ".rb", ".sql", ".yaml", ".yml", ".toml", ".json", ".mk",
    }:
        # Skip version-like tokens such as v1.0 or 3.10
        if not re.match(r"^v?\d+(?:\.\d+)+$", last, re.IGNORECASE):
            return rel
    return None


def _extract_path_candidates(text: str, repo_top_dirs: set[str]) -> list[str]:
    """Extract repo-relative path-like tokens from backticked spans in text."""
    found: list[str] = []
    seen: set[str] = set()

    for m in _BACKTICK_RE.finditer(text):
        span = m.group(1).strip()
        if not span:
            continue
        direct = _is_path_like_token(span, repo_top_dirs)
        if direct:
            if direct not in seen:
                seen.add(direct)
                found.append(direct)
            continue

        # Also inspect whitespace-separated sub-tokens inside backticked shell commands
        # (e.g. `python3 scripts/old_deploy.sh` or `bash ./bin/run.sh`), only when they contain `/`.
        for part in span.split():
            if "/" not in part:
                continue
            cand = _is_path_like_token(part, repo_top_dirs)
            if cand and cand not in seen:
                seen.add(cand)
                found.append(cand)

    return found


_SKIP_PROSE_MARKERS = (
    "gitignored", "auto-generated", "for example", "e.g.", "like `",
    "instead of `", "do not create", "prefer `", "if exists",
    "replacing the former", "former ", "previously ", "migrated from", "was removed",
)
_BUILD_PREFIXES = ("target/", "build/", "dist/", ".artifacts/", "node_modules/", "out/", "tmp/")


def _discover_memory_files(repo_root: Path, git_files: set[str]) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for rel in _MEMORY_FILES:
        if (repo_root / rel).is_file():
            found.append(rel)
            seen.add(rel)
    for gf in sorted(git_files):
        if gf in seen:
            continue
        if gf.endswith("/CLAUDE.md") or gf.endswith("/AGENTS.md"):
            if (repo_root / gf).is_file():
                found.append(gf)
                seen.add(gf)
    return found


def _path_exists_in_repo(repo_path: Path, git_files: set[str], rel_path: str) -> bool:
    norm = rel_path.rstrip("/")
    if norm in git_files:
        return True
    # Also consider directories tracked via files inside them.
    prefix = norm + "/"
    if any(gf.startswith(prefix) for gf in git_files):
        return True
    # Support monorepo sub-package relative paths and bare filenames (e.g. `src/cli/x.ts` in `packages/next/src/cli/x.ts`)
    suffix = "/" + norm
    if any(gf.endswith(suffix) for gf in git_files):
        return True
    # Support extensionless JS/TS/Python module imports (e.g. `lib/api` -> `frontend/src/lib/api.ts`)
    if not Path(norm).suffix:
        for ext in (".ts", ".tsx", ".js", ".jsx", ".py"):
            if (norm + ext) in git_files or any(gf.endswith(suffix + ext) for gf in git_files):
                return True
    try:
        return (repo_path / norm).exists()
    except OSError:
        return False


def _extract_directive_stances(line: str) -> tuple[set[str], set[str]]:
    """Return (positive_tools, negative_tools) prescribed on this line."""
    positives: set[str] = set()
    negatives: set[str] = set()

    tracked_tools = {tool for _, group in _CONTRADICTION_GROUPS for tool in group}

    for m in _POSITIVE_VERB_RE.finditer(line):
        tool = m.group(1).lower().strip(".,;:`'\"")
        if tool not in tracked_tools:
            continue
        prefix_window = line[max(0, m.start() - 30) : m.start()]
        if _NEGATIVE_PREFIX_RE.search(prefix_window):
            negatives.add(tool)
        else:
            positives.add(tool)

    # Also catch explicit `never <tool>` / `don't use <tool>` / `avoid <tool>` / `not <tool>`
    for tool in tracked_tools:
        neg_pat = re.compile(
            rf"\b(?:never\s+use|never\s+run|don'?t\s+use|do\s+not\s+use|avoid|instead\s+of|stop\s+using)\s+`?{re.escape(tool)}`?\b",
            re.IGNORECASE,
        )
        if neg_pat.search(line):
            negatives.add(tool)
            positives.discard(tool)

    return positives, negatives


def audit_memory_files(
    repo_path: Path, active_skills: list[Skill] | None = None
) -> list[dict[str, Any]]:
    """Audit CLAUDE.md, AGENTS.md, .claude/MEMORY.md, and active_skills against live git HEAD."""
    repo_root = Path(repo_path).expanduser().resolve()
    git_files = _git_ls_files(repo_root)
    pkg_scripts = _load_package_scripts(repo_root)
    make_targets = _load_makefile_targets(repo_root)

    repo_top_dirs: set[str] = set()
    try:
        for entry in repo_root.iterdir():
            if entry.is_dir() and entry.name != ".git":
                repo_top_dirs.add(entry.name)
    except OSError:
        pass
    for gf in git_files:
        if "/" in gf:
            repo_top_dirs.add(gf.split("/", 1)[0])

    findings: list[dict[str, Any]] = []
    seen_finding_keys: set[tuple[str, str, int, str, str]] = set()

    def _add_finding(finding: dict[str, Any]) -> None:
        key = (
            finding["kind"],
            finding["source_file"],
            int(finding["line_no"]),
            finding["missing_ref"],
            finding["skill_id"],
        )
        if key not in seen_finding_keys:
            seen_finding_keys.add(key)
            findings.append(finding)

    # Track positive/negative stances across lines for contradiction detection.
    # tool -> list of (source_file, line_no, line_text)
    positive_claims: dict[str, list[tuple[str, int, str]]] = {}
    negative_claims: dict[str, list[tuple[str, int, str]]] = {}

    # 1. Inspect root and nested CLAUDE.md / AGENTS.md memory files in repo_root.
    for rel_mem_file in _discover_memory_files(repo_root, git_files):
        mem_path = repo_root / rel_mem_file
        if not mem_path.is_file():
            continue
        mem_parent = str(Path(rel_mem_file).parent)
        try:
            lines = mem_path.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            continue

        in_code_fence = False
        for line_no, raw_line in enumerate(lines, start=1):
            stripped = raw_line.strip()
            if stripped.startswith("```"):
                in_code_fence = not in_code_fence
                continue
            if not stripped or stripped.startswith("<!--"):
                continue

            low_line = stripped.lower()
            skip_dead_file_check = any(marker in low_line for marker in _SKIP_PROSE_MARKERS)

            # 1a. Dead file references from backticked path-like tokens.
            if not skip_dead_file_check:
                for rel_ref in _extract_path_candidates(raw_line, repo_top_dirs):
                    if any(rel_ref.startswith(bp) for bp in _BUILD_PREFIXES):
                        continue
                    exists_here = _path_exists_in_repo(repo_root, git_files, rel_ref)
                    if not exists_here and mem_parent != ".":
                        exists_here = _path_exists_in_repo(repo_root, git_files, f"{mem_parent}/{rel_ref}")
                    if not exists_here:
                        del_commit = _git_deleted_commit(repo_root, rel_ref)
                        if not del_commit and mem_parent != ".":
                            del_commit = _git_deleted_commit(repo_root, f"{mem_parent}/{rel_ref}")
                        if del_commit:
                            reason = f"Referenced path `{rel_ref}` no longer exists (deleted in commit {del_commit})"
                        else:
                            reason = f"Referenced path `{rel_ref}` does not exist in repository"
                        _add_finding(
                            _make_finding(
                                kind="dead_file",
                                source_file=rel_mem_file,
                                line_no=line_no,
                                rule_text=stripped,
                                missing_ref=rel_ref,
                                deleted_commit=del_commit,
                                skill_id="",
                                reason=reason,
                            )
                        )

            # 1b. Dead npm/pnpm/yarn/bun scripts (if package.json exists).
            if pkg_scripts is not None:
                for m in _NPM_RUN_RE.finditer(raw_line):
                    script_name = m.group(1)
                    if script_name not in pkg_scripts:
                        _add_finding(
                            _make_finding(
                                kind="dead_script",
                                source_file=rel_mem_file,
                                line_no=line_no,
                                rule_text=stripped,
                                missing_ref=f"npm run {script_name}",
                                deleted_commit="",
                                skill_id="",
                                reason=f"Script `{script_name}` not found in package.json scripts",
                            )
                        )

            # 1c. Dead Makefile targets (if Makefile exists) — only inspect code blocks / backticks to skip English "make sure".
            if make_targets is not None:
                code_spans = [raw_line] if in_code_fence else [m.group(1) for m in _BACKTICK_RE.finditer(raw_line)]
                for span in code_spans:
                    for m in _MAKE_TARGET_RE.finditer(span):
                        target_name = m.group(1)
                        if (
                            target_name.startswith("-")
                            or "=" in target_name
                            or target_name.lower() in _MAKE_ENGLISH_STOPWORDS
                        ):
                            continue
                        if target_name not in make_targets:
                            _add_finding(
                                _make_finding(
                                    kind="dead_script",
                                    source_file=rel_mem_file,
                                    line_no=line_no,
                                    rule_text=stripped,
                                    missing_ref=f"make {target_name}",
                                    deleted_commit="",
                                    skill_id="",
                                    reason=f"Make target `{target_name}` not found in Makefile",
                                )
                            )

            # 1d. Collect stances for contradiction detection (skip fenced code blocks).
            if not in_code_fence:
                pos, neg = _extract_directive_stances(stripped)
                for tool in pos:
                    positive_claims.setdefault(tool, []).append((rel_mem_file, line_no, stripped))
                for tool in neg:
                    negative_claims.setdefault(tool, []).append((rel_mem_file, line_no, stripped))

    # 2. Detect direct contradictions across lines.
    reported_pairs: set[tuple[str, str]] = set()

    # 2a. Opposing tools within the same mutually exclusive group (e.g. pytest vs unittest).
    for group_name, tools in _CONTRADICTION_GROUPS:
        present = [t for t in tools if positive_claims.get(t)]
        if len(present) >= 2:
            for i in range(len(present)):
                for j in range(i + 1, len(present)):
                    t1, t2 = present[i], present[j]
                    pair_key = tuple(sorted((t1, t2)))
                    if pair_key in reported_pairs:
                        continue
                    c1 = positive_claims[t1][0]
                    c2 = positive_claims[t2][0]
                    # Skip if both claims came from the exact same line.
                    if c1[0] == c2[0] and c1[1] == c2[1]:
                        continue
                    reported_pairs.add(pair_key)
                    # Report on the later line (or second file).
                    first_c, later_c = (c1, c2) if (c1[0], c1[1]) <= (c2[0], c2[1]) else (c2, c1)
                    first_t, later_t = (t1, t2) if first_c is c1 else (t2, t1)
                    _add_finding(
                        _make_finding(
                            kind="contradiction",
                            source_file=later_c[0],
                            line_no=later_c[1],
                            rule_text=later_c[2],
                            missing_ref=f"{first_t} vs {later_t}",
                            deleted_commit="",
                            skill_id="",
                            reason=(
                                f"Contradictory {group_name} rules: `{later_t}` conflicts with "
                                f"`{first_t}` in {first_c[0]}:{first_c[1]}"
                            ),
                        )
                    )

    # 2b. Direct positive vs negative contradiction on the same tool (e.g. "use pytest" vs "never use pytest").
    for tool, pos_list in positive_claims.items():
        neg_list = negative_claims.get(tool)
        if not neg_list:
            continue
        p_claim = pos_list[0]
        n_claim = neg_list[0]
        if p_claim[0] == n_claim[0] and p_claim[1] == n_claim[1]:
            continue
        first_c, later_c = (p_claim, n_claim) if (p_claim[0], p_claim[1]) <= (n_claim[0], n_claim[1]) else (n_claim, p_claim)
        _add_finding(
            _make_finding(
                kind="contradiction",
                source_file=later_c[0],
                line_no=later_c[1],
                rule_text=later_c[2],
                missing_ref=f"{tool} vs not {tool}",
                deleted_commit="",
                skill_id="",
                reason=(
                    f"Direct contradiction on `{tool}`: conflicts with {first_c[0]}:{first_c[1]}"
                ),
            )
        )

    # 3. Audit active_skills against live repo state.
    if active_skills:
        for skill in active_skills:
            skill_paths: list[str] = []
            seen_sp: set[str] = set()
            for f in skill.files:
                cleaned = str(f).strip()
                while cleaned.startswith("./"):
                    cleaned = cleaned[2:]
                if cleaned and cleaned not in seen_sp:
                    seen_sp.add(cleaned)
                    skill_paths.append(cleaned)
            combined_text = f"{skill.trigger_text} {skill.rule_text} {skill.verify_cmd}"
            for p in _extract_path_candidates(combined_text, repo_top_dirs):
                if p not in seen_sp:
                    seen_sp.add(p)
                    skill_paths.append(p)

            for rel_ref in skill_paths:
                if not _path_exists_in_repo(repo_root, git_files, rel_ref):
                    del_commit = _git_deleted_commit(repo_root, rel_ref)
                    if del_commit:
                        reason = f"Active skill `{skill.id}` references deleted path `{rel_ref}` (commit {del_commit})"
                    else:
                        reason = f"Active skill `{skill.id}` references missing path `{rel_ref}`"
                    _add_finding(
                        _make_finding(
                            kind="dead_skill",
                            source_file="skills",
                            line_no=0,
                            rule_text=f"{skill.trigger_text}: {skill.rule_text}",
                            missing_ref=rel_ref,
                            deleted_commit=del_commit,
                            skill_id=skill.id,
                            reason=reason,
                        )
                    )

            if pkg_scripts is not None:
                for m in _NPM_RUN_RE.finditer(combined_text):
                    script_name = m.group(1)
                    if script_name not in pkg_scripts:
                        _add_finding(
                            _make_finding(
                                kind="dead_skill",
                                source_file="skills",
                                line_no=0,
                                rule_text=f"{skill.trigger_text}: {skill.rule_text}",
                                missing_ref=f"npm run {script_name}",
                                deleted_commit="",
                                skill_id=skill.id,
                                reason=f"Active skill `{skill.id}` references missing npm script `{script_name}`",
                            )
                        )

            if make_targets is not None:
                for m in _MAKE_TARGET_RE.finditer(combined_text):
                    target_name = m.group(1)
                    if target_name.startswith("-") or "=" in target_name:
                        continue
                    if target_name not in make_targets:
                        _add_finding(
                            _make_finding(
                                kind="dead_skill",
                                source_file="skills",
                                line_no=0,
                                rule_text=f"{skill.trigger_text}: {skill.rule_text}",
                                missing_ref=f"make {target_name}",
                                deleted_commit="",
                                skill_id=skill.id,
                                reason=f"Active skill `{skill.id}` references missing Makefile target `{target_name}`",
                            )
                        )

    return findings
