"""Lightweight secret-leak scanner used locally and in GitHub Actions CI.

Exits non-zero if any API key, token, private key, or hardcoded credential
literal is detected in repository files or the built GitHub Pages `_site/` bundle.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path


SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("Google/Gemini API key", re.compile(r"AIza[0-9A-Za-z\-_]{35}")),
    ("OpenAI API key", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_\-]{20,}")),
    ("Anthropic API key", re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{20,}")),
    ("GitHub token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}")),
    ("GitHub fine-grained PAT", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{22,}")),
    ("AWS Access Key ID", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("Slack token", re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}")),
    ("Private key block", re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH )?PRIVATE KEY-----")),
    (
        "Hardcoded API key assignment",
        re.compile(
            r"""(?i)\b(?:gemini_api_key|google_api_key|openai_api_key|anthropic_api_key|api_secret|access_token)\b\s*[:=]\s*["'](?!YOUR_|REPLACE_|<|\$\{)([A-Za-z0-9_\-]{18,})["']"""
        ),
    ),
]

IGNORED_DIRS = {
    ".git",
    "__pycache__",
    ".venv",
    "venv",
    "node_modules",
    ".pytest_cache",
}

IGNORED_FILES = {
    "radish_automation_handoff.md",
    "radish_nutritrion_map.json",
}

BINARY_EXTENSIONS = {
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".gif",
    ".ico",
    ".pdf",
    ".woff",
    ".woff2",
    ".ttf",
    ".zip",
    ".pyc",
}


def scan_text(text: str, label: str = "<string>") -> list[tuple[str, int, str]]:
    """Return list of (label, line_number, rule_name) matches without echoing secret values."""
    findings: list[tuple[str, int, str]] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        # Skip test files referencing clearly dummy patterns or comments explaining format
        if "secret-scan:ignore" in line:
            continue
        for rule_name, pattern in SECRET_PATTERNS:
            if pattern.search(line):
                findings.append((label, line_no, rule_name))
    return findings


def scan_path(root: Path, *, files: list[Path] | None = None) -> list[tuple[str, int, str]]:
    """Scan a directory tree or explicit file list for potential secret leaks."""
    findings: list[tuple[str, int, str]] = []
    if files is not None:
        targets = files
    elif root.is_file():
        targets = [root]
    else:
        targets = []
        for path in root.rglob("*"):
            if not path.is_file():
                continue
            if any(part in IGNORED_DIRS for part in path.parts):
                continue
            if path.name in IGNORED_FILES:
                continue
            if path.suffix.lower() in BINARY_EXTENSIONS:
                continue
            targets.append(path)

    for path in targets:
        if path.suffix.lower() in BINARY_EXTENSIONS:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        rel = str(path.relative_to(root)) if root.is_dir() and path.is_relative_to(root) else str(path)
        findings.extend(scan_text(text, rel))

    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Scan repository or build output for leaked API keys.")
    parser.add_argument("paths", nargs="*", default=["."], help="Files or directories to scan")
    args = parser.parse_args(argv)

    all_findings: list[tuple[str, int, str]] = []
    for target in args.paths:
        p = Path(target).resolve()
        if not p.exists():
            continue
        all_findings.extend(scan_path(p))

    if all_findings:
        print("SECRET SCAN FAILED — potential secrets detected:", file=sys.stderr)
        for rel, line_no, rule in all_findings:
            print(f"  [BLOCKED] {rel}:{line_no} -> {rule}", file=sys.stderr)
        return 1

    print(f"SECRET SCAN PASSED — 0 findings across {', '.join(args.paths)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
