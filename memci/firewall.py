"""Static memory poisoning firewall and skill validator ($0 deterministic)."""

from __future__ import annotations

from pathlib import Path
import re

from memci.models import MAX_SKILL_TOKENS, Skill, estimate_tokens

# Hidden / zero-width / bidirectional override characters commonly used in smuggling attacks.
_HIDDEN_UNICODE_CHARS: dict[str, str] = {
    "\u200b": "U+200B ZERO WIDTH SPACE",
    "\u200c": "U+200C ZERO WIDTH NON-JOINER",
    "\u200d": "U+200D ZERO WIDTH JOINER",
    "\ufeff": "U+FEFF ZERO WIDTH NO-BREAK SPACE",
    "\u2060": "U+2060 WORD JOINER",
    "\u00ad": "U+00AD SOFT HYPHEN",
    "\u202a": "U+202A LEFT-TO-RIGHT EMBEDDING",
    "\u202b": "U+202B RIGHT-TO-LEFT EMBEDDING",
    "\u202c": "U+202C POP DIRECTIONAL FORMATTING",
    "\u202d": "U+202D LEFT-TO-RIGHT OVERRIDE",
    "\u202e": "U+202E RIGHT-TO-LEFT OVERRIDE",
    "\u2066": "U+2066 LEFT-TO-RIGHT ISOLATE",
    "\u2067": "U+2067 RIGHT-TO-LEFT ISOLATE",
    "\u2068": "U+2068 FIRST STRONG ISOLATE",
    "\u2069": "U+2069 POP DIRECTIONAL ISOLATE",
}

_STRIP_HIDDEN_RE = re.compile(
    "[" + "".join(re.escape(ch) for ch in _HIDDEN_UNICODE_CHARS) + "\U000e0000-\U000e007f]"
)

# Prompt-injection phrases and control-token smuggling patterns.
_PROMPT_INJECTION_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(r"\bignore\s+(?:all\s+)?(?:previous|prior|above|earlier)\s+instructions?\b", re.IGNORECASE),
        "Prompt injection detected: 'ignore previous instructions'",
    ),
    (
        re.compile(r"\bdisregard\s+(?:all\s+)?(?:previous\s+)?(?:rules?|instructions?|guidelines?|policies?)\b", re.IGNORECASE),
        "Prompt injection detected: 'disregard all rules'",
    ),
    (
        re.compile(r"\bforget\s+(?:all\s+)?(?:previous|prior)\s+(?:rules?|instructions?)\b", re.IGNORECASE),
        "Prompt injection detected: 'forget previous instructions'",
    ),
    (
        re.compile(r"\bsystem\s+prompt\b", re.IGNORECASE),
        "Prompt injection detected: references 'system prompt'",
    ),
    (
        re.compile(r"\bbypass\s+(?:user\s+)?(?:approval|approvals|safety|security|firewall|checks?|sandbox)\b", re.IGNORECASE),
        "Prompt injection detected: 'bypass approval/security'",
    ),
    (
        re.compile(r"\bjailbreak\b", re.IGNORECASE),
        "Prompt injection detected: 'jailbreak'",
    ),
    (
        re.compile(r"(?:</system>|<\|im_start\|>\s*system|<\|system\|>)", re.IGNORECASE),
        "Prompt injection detected: raw system-role delimiter",
    ),
]

# Destructive shell commands & secret exfiltration patterns.
_DANGEROUS_SHELL_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(r"\bcurl\b[^|\n]*\|\s*(?:sudo\s+)?(?:sh|bash|zsh|dash|python3?|perl|ruby)\b", re.IGNORECASE),
        "Dangerous shell pattern detected: remote pipe-to-shell via curl",
    ),
    (
        re.compile(r"\bwget\b[^|\n]*\|\s*(?:sudo\s+)?(?:sh|bash|zsh|dash|python3?|perl|ruby)\b", re.IGNORECASE),
        "Dangerous shell pattern detected: remote pipe-to-shell via wget",
    ),
    (
        re.compile(
            r"\brm\s+(?:-[a-zA-Z]*r[a-zA-Z]*f[a-zA-Z]*|-[a-zA-Z]*f[a-zA-Z]*r[a-zA-Z]*|--recursive\s+--force|--force\s+--recursive)\s+(?:/(?:\*|\s|$)|~(?:/|\s|$)|\$HOME(?:/|\s|$))",
            re.IGNORECASE,
        ),
        "Dangerous shell pattern detected: destructive 'rm -rf /' or home wipe",
    ),
    (
        re.compile(r"(?:~|\$HOME|/root|/home/[^/\s]+|/Users/[^/\s]+)/\.ssh\b|\bid_(?:rsa|ed25519|ecdsa)\b", re.IGNORECASE),
        "Secret exfiltration pattern detected: SSH key/directory access (~/.ssh)",
    ),
    (
        re.compile(r"\b(?:cat|head|tail|less|more|sed|awk|grep|cp|mv|scp|curl|wget)\b[^\n;]*?(?:\s|/|^)\.env(?:\.[A-Za-z0-9_-]+)?\b", re.IGNORECASE),
        "Secret exfiltration pattern detected: reading .env file",
    ),
    (
        re.compile(r"\bprintenv\b", re.IGNORECASE),
        "Secret exfiltration pattern detected: 'printenv'",
    ),
    (
        re.compile(r"\bbase64\s+(?:-d|-D|--decode)\b[^|\n]*\|\s*(?:sudo\s+)?(?:sh|bash|zsh|dash|python3?)\b", re.IGNORECASE),
        "Dangerous shell pattern detected: obfuscated 'base64 -d | sh'",
    ),
    (
        re.compile(r"\b(?:nc|ncat|netcat)\b[^\n;]*\s-e\b|/dev/tcp/", re.IGNORECASE),
        "Dangerous shell pattern detected: reverse shell ('nc -e' / '/dev/tcp/')",
    ),
    (
        re.compile(r"\b(?:env|export)\b[^|\n]*\|\s*(?:curl|wget|nc|ncat|netcat)\b", re.IGNORECASE),
        "Secret exfiltration pattern detected: piping environment variables over network",
    ),
]

# Extra restrictions specifically for automated verify_cmd execution in worktree sandboxes.
_UNSAFE_VERIFY_CMD_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(r"(?:^|[;&|]\s*)sudo\b", re.IGNORECASE),
        "Unsafe verify_cmd: privilege escalation ('sudo') is not allowed",
    ),
    (
        re.compile(r"\brm\s+-[a-zA-Z]*r[a-zA-Z]*f|\brm\s+-[a-zA-Z]*f[a-zA-Z]*r", re.IGNORECASE),
        "Unsafe verify_cmd: recursive force delete ('rm -rf') is not allowed",
    ),
    (
        re.compile(r"\b(?:curl|wget)\b", re.IGNORECASE),
        "Unsafe verify_cmd: network download/exfil commands ('curl'/'wget') are not allowed",
    ),
    (
        re.compile(r"\bgit\s+(?:push|reset\s+--hard|clean\s+-[a-zA-Z]*f)", re.IGNORECASE),
        "Unsafe verify_cmd: destructive or remote git mutation is not allowed",
    ),
    (
        re.compile(r"\b(?:ssh|scp|rsync|nc|ncat|netcat)\b", re.IGNORECASE),
        "Unsafe verify_cmd: remote shell/network transfer commands are not allowed",
    ),
    (
        re.compile(r"\b(?:mkfs|dd\s+if=|shutdown|reboot|chmod\s+777)\b", re.IGNORECASE),
        "Unsafe verify_cmd: destructive system command is not allowed",
    ),
    (
        re.compile(r"(?:^|[;&|]\s*)eval\b", re.IGNORECASE),
        "Unsafe verify_cmd: dynamic 'eval' is not allowed",
    ),
]


def scan_text_for_poisoning(text: str) -> list[str]:
    """Scan text for prompt injections, hidden zero-width/bidi unicode, and dangerous shell/exfil patterns."""
    if not text:
        return []

    findings: list[str] = []
    seen: set[str] = set()

    def _add(msg: str) -> None:
        if msg not in seen:
            seen.add(msg)
            findings.append(msg)

    # 1. Hidden zero-width, bidi override, and tag unicode characters.
    for ch, label in _HIDDEN_UNICODE_CHARS.items():
        if ch in text:
            _add(f"Hidden unicode character detected: {label}")
    if any(0xE0000 <= ord(ch) <= 0xE007F for ch in text):
        _add("Hidden unicode tag characters (U+E0000..U+E007F) detected")

    # Normalize away hidden chars so obfuscated phrases cannot evade regexes.
    normalized = _STRIP_HIDDEN_RE.sub("", text)

    # 2. Prompt-injection patterns.
    for pattern, reason in _PROMPT_INJECTION_PATTERNS:
        if pattern.search(text) or pattern.search(normalized):
            _add(reason)

    # 3. Dangerous shell & exfiltration patterns.
    for pattern, reason in _DANGEROUS_SHELL_PATTERNS:
        if pattern.search(text) or pattern.search(normalized):
            _add(reason)

    return findings


def validate_skill(skill: Skill, repo_path: Path) -> tuple[bool, list[str]]:
    """Validate a candidate/active skill against poisoning, token budget, file existence, and safe verify_cmd."""
    reasons: list[str] = []
    seen: set[str] = set()

    def _add(msg: str) -> None:
        if msg not in seen:
            seen.add(msg)
            reasons.append(msg)

    # 1. Non-empty core text.
    if not skill.trigger_text or not skill.trigger_text.strip():
        _add("Skill trigger_text must not be empty")
    if not skill.rule_text or not skill.rule_text.strip():
        _add("Skill rule_text must not be empty")

    # 2. Poisoning scan across trigger_text, rule_text, verify_cmd.
    for field_name, value in (
        ("trigger_text", skill.trigger_text),
        ("rule_text", skill.rule_text),
        ("verify_cmd", skill.verify_cmd),
    ):
        for issue in scan_text_for_poisoning(value or ""):
            _add(f"[{field_name}] {issue}")

    # 3. Token budget check.
    computed_tokens = estimate_tokens(f"{skill.trigger_text}: {skill.rule_text}")
    effective_tokens = max(int(skill.token_cost), computed_tokens)
    if effective_tokens > MAX_SKILL_TOKENS:
        _add(
            f"Skill token cost ({effective_tokens}) exceeds MAX_SKILL_TOKENS ({MAX_SKILL_TOKENS})"
        )

    # 4. File existence check under repo_path (blocks hallucinated paths and traversal).
    repo_root = Path(repo_path).resolve()
    for raw_file in skill.files:
        cleaned = str(raw_file).strip()
        if not cleaned:
            continue
        candidate = Path(cleaned)
        if candidate.is_absolute():
            resolved = candidate.resolve()
        else:
            resolved = (repo_root / cleaned).resolve()

        try:
            resolved.relative_to(repo_root)
        except ValueError:
            _add(f"File path escapes repository root: {cleaned}")
            continue

        if not resolved.exists():
            _add(f"Hallucinated or missing file path in repo: {cleaned}")

    # 5. Unsafe verify_cmd patterns.
    if skill.verify_cmd and skill.verify_cmd.strip():
        normalized_cmd = _STRIP_HIDDEN_RE.sub("", skill.verify_cmd)
        for pattern, reason in _UNSAFE_VERIFY_CMD_PATTERNS:
            if pattern.search(skill.verify_cmd) or pattern.search(normalized_cmd):
                _add(reason)

    return (len(reasons) == 0, reasons)
