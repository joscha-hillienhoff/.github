#!/usr/bin/env python3
"""Check the pull request contract from the GitHub pull_request event payload.

Reads the PR title, body and base/head SHAs from GITHUB_EVENT_PATH, diffs the merge base with
git, and enforces the rules in pull_request_template.md. Trunk paths are read from the calling
repository's .github/trunk-paths.txt when that file exists; without it every change is leaf.
Writes a short result to GITHUB_STEP_SUMMARY when set. Standard library only.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

SECTIONS = ("Summary", "Design decisions", "Risk and rollback", "Evidence", "Review focus")
COMMON_TYPES = "feat, fix, docs, style, refactor, perf, test, build, ci, chore, revert"
TITLE_RE = re.compile(rf"^(?:{COMMON_TYPES.replace(', ', '|')})(?:\([A-Za-z0-9._/-]+\))?!?: \S.*$")
MAX_WORDS = 400
TARGET_LINES = 400
WARN_LINES = 800
LIMIT_LINES = 1000
MAX_FENCE_LINES = 15

COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
HEADING_RE = re.compile(r"^##\s+(.+?)\s*#*\s*$", re.MULTILINE)

LOCKFILE_NAMES = {
    "uv.lock",
    "poetry.lock",
    "pipfile.lock",
    "package-lock.json",
    "npm-shrinkwrap.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "bun.lock",
    "bun.lockb",
    "cargo.lock",
    "composer.lock",
    "gemfile.lock",
    "flake.lock",
    "go.sum",
    "packages.lock.json",
    "gradle.lockfile",
    "package.resolved",
}

BANNED_PATTERNS = (
    ("local absolute path", re.compile(r"/(?:Users|home)/")),
    ("Co-Authored-By trailer", re.compile(r"co-authored-by", re.IGNORECASE)),
    (
        "tool or agent attribution",
        re.compile(
            r"(?im)(?:"
            r"\bgenerated\s+(?:with|by)\b|"
            r"\b(?:made|built|authored|written|created)\s+(?:with|by)\s+"
            r"(?:an?\s+)?(?:ai|claude|chatgpt|codex|opencode|copilot|cursor|gemini|agent)\b|"
            r"\b(?:ai|claude|chatgpt|codex|opencode|copilot)[\s-]*(?:generated|assisted|authored|written)\b|"
            r"\b(?:claude\s+code|openai\s+codex|github\s+copilot)\b|"
            r"^\s*(?:authored-by|assisted-by|ai|agent|tool|model)\s*:.*$|"
            r"🤖"
            r")"
        ),
    ),
    ("diff dump", re.compile(r"(?m)^diff --git\s+")),
)


@dataclass(frozen=True)
class DiffFile:
    path: str
    added: int
    deleted: int
    binary: bool = False


@dataclass
class Result:
    errors: list[str]
    warnings: list[str]
    changed_lines: int
    trunk_files: list[str]


def strip_comments(body: str) -> str:
    """Remove HTML comments while keeping line numbers stable."""
    return COMMENT_RE.sub(lambda match: "\n" * match.group(0).count("\n"), body)


def parse_sections(body: str) -> tuple[dict[str, str], list[str]]:
    """Return stripped content for each canonical section and duplicate-heading errors."""
    clean = strip_comments(body)
    headings = list(HEADING_RE.finditer(clean))
    sections: dict[str, str] = {}
    errors: list[str] = []
    for index, heading in enumerate(headings):
        name = heading.group(1).strip()
        canonical = next((item for item in SECTIONS if item.casefold() == name.casefold()), None)
        if canonical is None:
            continue
        end = headings[index + 1].start() if index + 1 < len(headings) else len(clean)
        content = clean[heading.end() : end].strip()
        if canonical in sections:
            errors.append(f"duplicate section heading: ## {canonical}")
        else:
            sections[canonical] = content
    return sections, errors


def long_fence_errors(clean: str) -> list[str]:
    errors: list[str] = []
    lines = clean.splitlines()
    index = 0
    while index < len(lines):
        opening = re.match(r"^\s*(`{3,}|~{3,})", lines[index])
        if not opening:
            index += 1
            continue
        fence = opening.group(1)
        start = index
        index += 1
        while index < len(lines):
            closing = re.match(r"^\s*(`{3,}|~{3,})\s*$", lines[index])
            if closing and closing.group(1)[0] == fence[0] and len(closing.group(1)) >= len(fence):
                break
            index += 1
        count = index - start - 1
        if count > MAX_FENCE_LINES:
            errors.append(
                f"fenced block starting at line {start + 1} has {count} lines "
                f"(max {MAX_FENCE_LINES})"
            )
        index += 1
    return errors


def banned_errors(clean: str) -> list[str]:
    errors = [
        f"body contains banned content: {label}"
        for label, pattern in BANNED_PATTERNS
        if pattern.search(clean)
    ]
    errors.extend(long_fence_errors(clean))
    return errors


def load_trunk_patterns(path: Path) -> list[str]:
    if not path.exists():
        return []
    patterns: list[str] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if line:
            patterns.append(line)
    return patterns


def matches_trunk(path: str, patterns: list[str]) -> bool:
    return any(fnmatch.fnmatchcase(path, pattern) for pattern in patterns)


def parse_numstat(text: str) -> list[DiffFile]:
    files: list[DiffFile] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t", 2)
        if len(parts) < 3:
            continue
        added, deleted, path = parts
        if added == "-" or deleted == "-":
            files.append(DiffFile(path=path, added=0, deleted=0, binary=True))
        else:
            files.append(DiffFile(path=path, added=int(added), deleted=int(deleted)))
    return files


def is_lockfile(path: str) -> bool:
    name = path.rsplit("/", 1)[-1].lower()
    return name in LOCKFILE_NAMES or name.endswith(".lock") or name.endswith(".lockb")


def has_size_exception(risk: str) -> bool:
    for line in risk.splitlines():
        stripped = line.strip()
        if stripped.startswith("Size exception:") and stripped[len("Size exception:") :].strip():
            return True
    return False


def evaluate(title: str, body: str, files: list[DiffFile], trunk_patterns: list[str]) -> Result:
    errors: list[str] = []
    warnings: list[str] = []
    clean = strip_comments(body or "")
    title = (title or "").strip()

    if not TITLE_RE.fullmatch(title):
        errors.append(
            "title must use conventional-commit form 'type(scope)?: subject' "
            f"with a common type ({COMMON_TYPES})"
        )

    sections, section_errors = parse_sections(body or "")
    errors.extend(section_errors)
    for name in SECTIONS:
        if name not in sections:
            errors.append(f"missing section heading: ## {name}")
        elif not sections[name]:
            errors.append(f"empty section: ## {name}")

    words = len(re.findall(r"\S+", clean))
    if words > MAX_WORDS:
        errors.append(f"body has {words} words (max {MAX_WORDS})")

    errors.extend(banned_errors(clean))

    counted = [item for item in files if not item.binary and not is_lockfile(item.path)]
    changed_lines = sum(item.added + item.deleted for item in counted)
    risk = sections.get("Risk and rollback", "")
    if changed_lines > LIMIT_LINES:
        if not has_size_exception(risk):
            errors.append(
                f"diff has {changed_lines} changed lines, above {LIMIT_LINES}; add a line "
                "starting with 'Size exception:' with a reason in Risk and rollback"
            )
    elif changed_lines >= WARN_LINES:
        warnings.append(
            f"diff has {changed_lines} changed lines, above the {WARN_LINES}-line warning "
            f"threshold (target {TARGET_LINES})"
        )

    trunk_files = sorted({item.path for item in files if matches_trunk(item.path, trunk_patterns)})
    if trunk_files and not re.search(r"\btrunk\b", risk, re.IGNORECASE):
        errors.append(
            "diff touches trunk paths but Risk and rollback does not mention 'trunk': "
            + ", ".join(trunk_files)
        )

    return Result(errors, warnings, changed_lines, trunk_files)


def summary_markdown(result: Result) -> str:
    classification = "trunk" if result.trunk_files else "leaf"
    touched = (
        ", ".join(f"`{path}`" for path in result.trunk_files) if result.trunk_files else "none"
    )
    lines = [
        "### PR contract",
        "",
        f"- Status: {'failing' if result.errors else 'passing'}",
        f"- Size: {result.changed_lines} changed lines "
        f"(target {TARGET_LINES}, warning {WARN_LINES}, limit {LIMIT_LINES})",
        f"- Classification: {classification}",
        f"- Trunk files touched: {touched}",
        "- Warnings: " + ("; ".join(result.warnings) if result.warnings else "none"),
    ]
    if result.errors:
        lines.append("- Errors: " + "; ".join(result.errors))
    return "\n".join(lines) + "\n"


def git(*args: str, cwd: Path) -> str:
    completed = subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)
    return completed.stdout


def main() -> int:
    event_path = os.environ.get("GITHUB_EVENT_PATH")
    if not event_path:
        print("error: GITHUB_EVENT_PATH is not set", file=sys.stderr)
        return 1
    try:
        event = json.loads(Path(event_path).read_text(encoding="utf-8"))
        pr = event.get("pull_request") or {}
        base = (pr.get("base") or {}).get("sha")
        head = (pr.get("head") or {}).get("sha")
        if not base or not head:
            raise ValueError("payload is missing pull_request.base.sha or pull_request.head.sha")
    except (OSError, ValueError) as exc:
        print(f"error: cannot read event payload: {exc}", file=sys.stderr)
        return 1

    repo_root = Path(os.environ.get("GITHUB_WORKSPACE") or ".").resolve()
    try:
        merge_base = git("merge-base", base, head, cwd=repo_root).strip()
        numstat = git(
            "-c",
            "core.quotepath=false",
            "diff",
            "--numstat",
            "--no-renames",
            merge_base,
            head,
            cwd=repo_root,
        )
        patterns = load_trunk_patterns(repo_root / ".github" / "trunk-paths.txt")
    except (OSError, subprocess.CalledProcessError) as exc:
        detail = exc.stderr.strip() if isinstance(exc, subprocess.CalledProcessError) else str(exc)
        print(f"error: cannot compute pull request diff: {detail}", file=sys.stderr)
        return 1

    result = evaluate(pr.get("title") or "", pr.get("body") or "", parse_numstat(numstat), patterns)
    classification = "trunk" if result.trunk_files else "leaf"
    print(f"Changed lines: {result.changed_lines} (target {TARGET_LINES}, limit {LIMIT_LINES})")
    print(f"Classification: {classification}")
    if result.trunk_files:
        print("Trunk files touched:")
        for path in result.trunk_files:
            print(f"  - {path}")
    else:
        print("Trunk files touched: none")
    for warning in result.warnings:
        print(f"warning: {warning}")
    for error in result.errors:
        print(f"error: {error}")

    step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if step_summary:
        with open(step_summary, "a", encoding="utf-8") as handle:
            handle.write(summary_markdown(result))
    return 1 if result.errors else 0


if __name__ == "__main__":
    sys.exit(main())
