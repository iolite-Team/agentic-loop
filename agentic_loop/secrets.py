"""Centralized secret detection and redaction for the agentic loop.

One place for:

* pattern-based redaction of common credential formats (provider keys,
  GitHub tokens, authorization headers, private-key blocks, credential
  URLs/query parameters) in provider output, test logs, loop logs and
  GitHub comments;
* redaction of *known* secret values (the API keys injected into provider
  subprocesses / loaded from .env), preserving the existing ``***``
  behaviour;
* scanning staged git diffs and changed paths before a commit, so
  secret-bearing files never reach a commit or a PR.

The module is dependency-free and pure (no git, no filesystem writes),
which keeps it unit-testable offline.  Detection and redaction share the
same rule list so the two can never silently diverge.

All findings carry a secret *kind* and location only — never the matched
secret value — so they are safe to log or post in an operator warning.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path

REDACTED = "[REDACTED]"


# --------------------------------------------------------------------------
# Findings
# --------------------------------------------------------------------------

@dataclass
class SecretFinding:
    """A detected secret. Never stores the secret value itself."""
    kind: str
    path: str = ""
    line: int | None = None
    detail: str = ""  # safe extra context (e.g. a symlink target path)


def format_findings(findings: list[SecretFinding], limit: int = 20) -> str:
    """Render findings as an operator-facing report without secret values."""
    lines: list[str] = []
    for f in findings[:limit]:
        loc = f.path or "<content>"
        if f.line:
            loc = f"{loc}:{f.line}"
        extra = f" ({f.detail})" if f.detail else ""
        lines.append(f"  - {loc} [{f.kind}]{extra}")
    if len(findings) > limit:
        lines.append(f"  ... and {len(findings) - limit} more")
    if findings:
        lines.append(
            "Remove the credential from the changes (and rotate/revoke it if it "
            "was a real key); the loop will not stage or commit it.")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Pattern rules
# --------------------------------------------------------------------------
# A rule is (kind, compiled regex, replacement). Replacements are strings
# (with \1 groups) or callables. Rules run in order; broad structural rules
# (private keys, URLs, headers, assignments) come before bare token rules so
# context is preserved in the redacted output.

def _redact_private_key(m: re.Match) -> str:
    block = m.group(0)
    begin = re.search(r"-----BEGIN [^-]+-----", block)
    end = re.search(r"-----END [^-]+-----", block)
    # Split literals: a contiguous begin/end marker pair in this source file
    # would trip the scanner when the loop commits changes to secrets.py.
    label_b = begin.group(0) if begin else "-----BEGIN " + "PRIVATE KEY-----"
    label_e = end.group(0) if end else "-----END " + "PRIVATE KEY-----"
    return f"{label_b}\n{REDACTED} private-key material\n{label_e}"


def _is_probable_secret_value(value: str) -> bool:
    """Guard for generic KEY=value rules: skip templates/placeholders/code."""
    v = (value or "").strip()
    if len(v) < 8 or any(ch.isspace() for ch in v):
        return False
    if v[0] in "$%{<":  # env/template references, e.g. ${GROQ_API_KEY}, {env:KEY}
        return False
    if re.search(r"your|example|placeholder|changeme|xxxx|fake|dummy|sample|"
                 r"redact|here|todo|replace|getenv|environ|process\.env|none|null",
                 v, re.IGNORECASE):
        return False
    has_digit = any(ch.isdigit() for ch in v)
    has_alpha = any(ch.isalpha() for ch in v)
    # Literal credentials almost always mix digits and letters; this keeps
    # ordinary words assigned to e.g. PASSWORD fields from being redacted.
    return has_digit and has_alpha


def _redact_assignment(m: re.Match) -> str:
    # groups: 1=name, 2=separator, 3=opening quote, 4=value
    if not _is_probable_secret_value(m.group(4)):
        return m.group(0)
    return f"{m.group(1)}{m.group(2)}{m.group(3)}{REDACTED}{m.group(3)}"


def _assignment_fires(m: re.Match) -> bool:
    return _is_probable_secret_value(m.group(4))


def _redact_env_line(m: re.Match) -> str:
    # groups: 1=name, 2=value
    if not _is_probable_secret_value(m.group(2)):
        return m.group(0)
    return f"{m.group(1)}={REDACTED}"


def _env_line_fires(m: re.Match) -> bool:
    return _is_probable_secret_value(m.group(2))


_ASSIGN_RE = re.compile(
    r"(?i)\b([A-Z0-9_]*(?:API[_-]?KEY|ACCESS[_-]?TOKEN|AUTH[_-]?TOKEN|"
    r"REFRESH[_-]?TOKEN|ID[_-]?TOKEN|TOKEN|SECRET|PASSWORD|PASSWD|"
    r"PRIVATE[_-]?KEY|CREDENTIALS?)[A-Z0-9_]*)[\"']?(\s*[:=]\s*)"
    r"([\"'])([^\"'\n]{6,})[\"']"
)

_ENV_LINE_RE = re.compile(
    r"(?im)^(?:export\s+)?([A-Z0-9_]*(?:APIKEY|API_KEY|TOKEN|SECRET|"
    r"PASSWORD|PASSWD|CREDENTIALS?|PRIVATE_KEY)[A-Z0-9_]*)="
    r"([^\s#'\"][^\s#]*|\"[^\"]{6,}\"|'[^']{6,}')"
)

_RULES: list[tuple[str, re.Pattern, object, object | None]] = [
    # PEM/OpenSSH private-key blocks (may span many lines).
    ("private-key",
     re.compile(r"-----BEGIN (?:[A-Z0-9 ]+?)?PRIVATE KEY-----.*?"
                r"-----END (?:[A-Z0-9 ]+?)?PRIVATE KEY-----", re.DOTALL),
     _redact_private_key, None),
    # Credentials embedded in URLs (userinfo before the host part).
    ("credential-url",
     re.compile(r"(?i)(\b[a-z][a-z0-9+.-]*://)[^/\s@]+?:[^/\s@]+?(@)"),
     r"\1" + REDACTED + r"\2", None),
    # Credential-bearing query parameters (api_key / token style params).
    ("credential-query",
     re.compile(r"(?i)([?&](?:api[_-]?key|apikey|access[_-]?token|auth|"
                r"authorization|token|secret|client[_-]?secret|password|"
                r"passwd|pwd|key)=)([^&\s\"'<>]+)"),
     r"\1" + REDACTED, None),
    # Authorization: Bearer/Basic/Token <credential> headers.
    ("authorization-header",
     re.compile(r"(?i)(\bauthorization\s*[:=]\s*)(bearer|token|basic|digest)"
                r"\s+([A-Za-z0-9+/_=.\-]{8,})"),
     r"\1\2 " + REDACTED, None),
    # Bare Bearer/Token <credential> without the header name.
    ("bearer-token",
     re.compile(r"(?i)\b(bearer|token)\s+([A-Za-z0-9+/_=.\-]{20,})"),
     r"\1 " + REDACTED, None),
    # --- well-known provider / platform token formats (prefix preserved) ---
    ("github-token",
     re.compile(r"\b(gh[pousr]_)[A-Za-z0-9_]{20,}"),
     r"\1" + REDACTED, None),
    ("github-pat",
     re.compile(r"\b(github_pat_)[A-Za-z0-9_]{20,}"),
     r"\1" + REDACTED, None),
    ("openai-key",
     re.compile(r"\b(sk-)[A-Za-z0-9_-]{12,}"),
     r"\1" + REDACTED, None),
    ("groq-key",
     re.compile(r"\b(gsk_)[A-Za-z0-9]{20,}"),
     r"\1" + REDACTED, None),
    ("google-api-key",
     re.compile(r"\b(AIza)[0-9A-Za-z_-]{30,}"),
     r"\1" + REDACTED, None),
    ("aws-access-key",
     re.compile(r"\b((?:AKIA|ASIA))[0-9A-Z]{16}\b"),
     r"\1" + REDACTED, None),
    ("slack-token",
     re.compile(r"\b(xox[baprs]-)[0-9A-Za-z-]{10,}"),
     r"\1" + REDACTED, None),
    ("nvidia-key",
     re.compile(r"\b(nvapi-)[A-Za-z0-9_-]{20,}"),
     r"\1" + REDACTED, None),
    ("stripe-key",
     re.compile(r"\b((?:sk|rk)_(?:live|test)_)[A-Za-z0-9]{16,}"),
     r"\1" + REDACTED, None),
    ("npm-token",
     re.compile(r"\b(npm_)[A-Za-z0-9]{20,}"),
     r"\1" + REDACTED, None),
    ("jwt",
     re.compile(r"\b(eyJ[A-Za-z0-9_-]{8,})\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"),
     r"\1." + REDACTED + "." + REDACTED, None),
    # --- generic literal assignments / env lines (placeholder-aware) ---
    ("secret-assignment", _ASSIGN_RE, _redact_assignment, _assignment_fires),
    ("env-secret-line", _ENV_LINE_RE, _redact_env_line, _env_line_fires),
]


def scrub_known(text: str, secrets) -> str:
    """Replace exact known secret values with ``***`` (legacy behaviour)."""
    if not text:
        return text or ""
    out = text
    values = {s for s in (secrets or []) if isinstance(s, str) and len(s) >= 6}
    for s in sorted(values, key=len, reverse=True):
        out = out.replace(s, "***")
    return out


def redact_text(text: str, known_secrets=()) -> str:
    """Redact pattern secrets and exact known secret values from ``text``."""
    if not text:
        return text or ""
    out = str(text)
    for _kind, pattern, repl, _check in _RULES:
        out = pattern.sub(repl, out)
    return scrub_known(out, known_secrets)


def scan_text(text: str, path: str = "") -> list[SecretFinding]:
    """Detect secret patterns in arbitrary text. Never returns values."""
    if not text:
        return []
    matches: list[tuple[int, int, str]] = []
    for kind, pattern, _repl, check in _RULES:
        for m in pattern.finditer(text):
            if check is not None and not check(m):
                continue
            matches.append((m.start(), m.end(), kind))
    # Collapse overlapping matches (e.g. a GitHub token inside an
    # Authorization header): keep the outermost/earliest-rule span so each
    # secret produces one contextual finding.
    matches.sort(key=lambda x: (x[0], -(x[1] - x[0])))
    kept: list[tuple[int, int, str]] = []
    for start, end, kind in matches:
        if any(start < ke and end > ks for ks, ke, _k in kept):
            continue
        kept.append((start, end, kind))
    findings: list[SecretFinding] = []
    for start, _end, kind in sorted(kept, key=lambda x: x[0]):
        line = text.count("\n", 0, start) + 1
        findings.append(SecretFinding(kind=kind, path=path, line=line))
    return findings


# --------------------------------------------------------------------------
# Secret-bearing file paths
# --------------------------------------------------------------------------

_ENV_TEMPLATE_NAMES = {
    ".env.example", ".env.sample", ".env.template", ".env.dist", ".env.in",
    "example.env", "sample.env", "template.env", "env.example",
}
_SSH_KEY_NAMES = {"id_rsa", "id_dsa", "id_ecdsa", "id_ed25519"}
_KEY_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".jks", ".keystore", ".ppk")
_CREDENTIAL_NAMES = {
    ".netrc", ".npmrc", ".pypirc", ".pgpass", ".htpasswd",
    "credentials", "credentials.json",
}


def classify_secret_path(path: str | Path) -> str | None:
    """Return a secret-file kind if ``path`` names a credential/env file.

    Template files (``.env.example`` etc.) are allowed. Returns None for
    ordinary paths. Does not inspect file contents.
    """
    raw = str(path).replace("\\", "/")
    name = raw.rsplit("/", 1)[-1].lower()
    if not name or name in _ENV_TEMPLATE_NAMES:
        return None
    if name == ".env" or name == ".envrc" or name.startswith(".env.") or name.endswith(".env"):
        return "env-file"
    if name in _SSH_KEY_NAMES:
        return "ssh-private-key"
    if name.endswith(_KEY_SUFFIXES):
        return "key-file"
    if name in _CREDENTIAL_NAMES:
        return "credential-file"
    if raw.endswith("/.aws/credentials") or raw.startswith(".aws/credentials"):
        return "aws-credentials"
    return None


# --------------------------------------------------------------------------
# Git diff scanning (added lines only — removing a secret must not block)
# --------------------------------------------------------------------------

_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def _parse_diff_added(diff_text: str) -> list[tuple[str, list[tuple[int, str]]]]:
    """Parse a unified diff into [(file, [(new_file_line, added_text), ...])]."""
    files: list[tuple[str, list[tuple[int, str]]]] = []
    cur_path = ""
    cur_added: list[tuple[int, str]] = []
    new_line = 0
    in_hunk = False

    def flush():
        nonlocal cur_path, cur_added
        if cur_path or cur_added:
            files.append((cur_path, cur_added))
        cur_path = ""
        cur_added = []

    for line in (diff_text or "").splitlines():
        if line.startswith("diff --git "):
            flush()
            in_hunk = False
            continue
        if line.startswith("+++ "):
            p = line[4:].strip()
            if p.startswith("b/"):
                p = p[2:]
            cur_path = "" if p == "/dev/null" else p
            continue
        m = _HUNK_RE.match(line)
        if m:
            new_line = int(m.group(1))
            in_hunk = True
            continue
        if not in_hunk:
            continue
        if line.startswith("+"):
            cur_added.append((new_line, line[1:]))
            new_line += 1
        elif line.startswith("-"):
            continue  # removed line: never scan (a commit removing a secret is good)
        elif line.startswith("\\"):
            continue  # "\ No newline at end of file"
        else:
            new_line += 1  # context line
    flush()
    return files


def scan_diff(diff_text: str) -> list[SecretFinding]:
    """Scan only the added content of a unified diff for secrets.

    Findings are mapped back to the new file path and line number. Multiline
    rules (private-key blocks) work because a file's added lines are scanned
    together as one buffer.
    """
    findings: list[SecretFinding] = []
    for path, added in _parse_diff_added(diff_text or ""):
        if not added:
            continue
        buf = "\n".join(text for _ln, text in added)
        for f in scan_text(buf, path=path):
            idx = (f.line or 1) - 1  # buffer line i == added entry i
            if 0 <= idx < len(added):
                f.line = added[idx][0]
            findings.append(f)
    return findings


# --------------------------------------------------------------------------
# Known secret collection from configuration/environment
# --------------------------------------------------------------------------

_SECRET_KEY_HINTS = ("KEY", "TOKEN", "SECRET", "PASSW", "CREDENTIAL", "PRIVATE")


def is_secret_env_key(key: str) -> bool:
    """True for environment variable names that conventionally hold secrets."""
    upper = (key or "").upper()
    if not upper:
        return False
    segments = re.split(r"[^A-Z0-9]+", upper)
    for seg in segments:
        if seg in {"KEY", "TOKEN", "SECRET", "PASSWORD", "PASSWD",
                   "CREDENTIAL", "CREDENTIALS", "PRIVATE"}:
            return True
        if any(hint in seg for hint in ("TOKEN", "SECRET", "PASSW", "CREDENTIAL")):
            return True
        # Concatenated forms such as APIKEY / ACCESSKEY (segments have no
        # underscore); a trailing boundary keeps KEYBOARD-style names out.
        if seg.endswith("KEY") and len(seg) > 3:
            return True
    return False


def secret_env_values(env: dict | None) -> list[str]:
    """Collect secret-looking values from an env/settings mapping."""
    out: list[str] = []
    for key, value in (env or {}).items():
        if isinstance(value, str) and is_secret_env_key(key) and len(value) >= 6:
            out.append(value)
    return out


# --------------------------------------------------------------------------
# Logging boundary filter
# --------------------------------------------------------------------------

class RedactingLogFilter(logging.Filter):
    """Logging filter that redacts every emitted record message.

    Attach to handlers (or loggers) so both console and file output are
    covered. ``record.args`` are folded into the message first, otherwise
    ``%s`` arguments would bypass redaction.
    """

    def __init__(self, known_secrets=()):
        super().__init__()
        self.known_secrets = list(known_secrets or ())

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            message = str(record.msg)
        record.msg = redact_text(message, self.known_secrets)
        record.args = ()
        return True
