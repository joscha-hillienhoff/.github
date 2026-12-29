import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "pr_contract", ROOT / "scripts" / "pr_contract.py"
)
pr_contract = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
sys.modules[SPEC.name] = pr_contract
SPEC.loader.exec_module(pr_contract)

GOOD_BODY = """## Summary

Add a pull request contract check.

## Design decisions

None non-obvious.

## Risk and rollback

Leaf change; revert the commit to roll back.

## Evidence

Tests added; wired into CI.

## Review focus

None.
"""


def run_evaluate(title="ci: check pull requests", body=GOOD_BODY, diff_files=None, patterns=()):
    return pr_contract.evaluate(title, body, diff_files or [], list(patterns))


def diff_file(path, added=0, deleted=0, binary=False):
    return pr_contract.DiffFile(path=path, added=added, deleted=deleted, binary=binary)


def test_accepts_valid_contract():
    result = run_evaluate()
    assert result.errors == []
    assert result.warnings == []
    assert result.changed_lines == 0
    assert result.trunk_files == []


@pytest.mark.parametrize(
    "title",
    [
        "feat: add contract",
        "fix(api): handle empty title",
        "docs(readme): describe checks",
        "refactor!: drop old flag",
        "ci(pr-contract): enforce contract",
        "chore: bump tools",
    ],
)
def test_accepts_conventional_titles(title):
    result = run_evaluate(title=title)
    assert result.errors == []


@pytest.mark.parametrize(
    "title",
    [
        "Update pull request checks",
        "feature: unknown type",
        "feat:missing space",
        "feat(): empty scope",
        "fix: ",
        "Feat: uppercase type",
    ],
)
def test_rejects_non_conventional_titles(title):
    result = run_evaluate(title=title)
    assert any("conventional-commit" in error for error in result.errors)


def test_reports_missing_heading():
    body = GOOD_BODY.replace("## Evidence\n\nTests added; wired into CI.\n", "")
    result = run_evaluate(body=body)
    assert "missing section heading: ## Evidence" in result.errors


def test_reports_empty_heading_ignoring_html_comments():
    body = GOOD_BODY.replace(
        "## Summary\n\nAdd a pull request contract check.",
        "## Summary\n\n<!-- Fill this in. -->",
    )
    result = run_evaluate(body=body)
    assert "empty section: ## Summary" in result.errors


def test_allows_placeholder_none_text():
    result = run_evaluate()
    assert not any("Design decisions" in error for error in result.errors)
    assert not any("Review focus" in error for error in result.errors)


def test_reports_body_over_word_limit():
    base_words = len(GOOD_BODY.split())
    padding = " ".join(["word"] * (pr_contract.MAX_WORDS - base_words))
    exact = run_evaluate(body=GOOD_BODY + " " + padding)
    assert not any("words" in error for error in exact.errors)

    too_long = run_evaluate(body=GOOD_BODY + " " + padding + " extra")
    assert any(f"max {pr_contract.MAX_WORDS}" in error for error in too_long.errors)


@pytest.mark.parametrize(
    "addition",
    [
        "\nSee /Users/alice/app/README.md.",
        "\nSee /home/alice/project/file.py.",
        "\nCo-Authored-By: Someone <someone@example.com>",
        "\nGenerated with an assistant.",
        "\nBuilt with Codex.",
        "\n🤖 automated summary",
        "\ndiff --git a/file.py b/file.py",
        "\nTool: Claude Code",
    ],
)
def test_rejects_banned_content(addition):
    result = run_evaluate(body=GOOD_BODY + addition)
    assert any("banned content" in error for error in result.errors)


def test_allows_fenced_block_up_to_limit_and_rejects_longer():
    short_fence = "\n```sh\n" + "\n".join(f"echo {i}" for i in range(15)) + "\n```\n"
    short_result = run_evaluate(body=GOOD_BODY + short_fence)
    assert not any("fenced block" in error for error in short_result.errors)

    long_fence = "\n```sh\n" + "\n".join(f"echo {i}" for i in range(16)) + "\n```\n"
    result = run_evaluate(body=GOOD_BODY + long_fence)
    assert any("fenced block" in error for error in result.errors)


@pytest.mark.parametrize(
    ("lines", "expect_warning", "expect_error"),
    [
        (799, False, False),
        (800, True, False),
        (1000, True, False),
        (1001, False, True),
    ],
)
def test_size_thresholds(lines, expect_warning, expect_error):
    result = run_evaluate(diff_files=[diff_file("src/app.py", added=lines)])
    assert result.changed_lines == lines
    assert bool(result.warnings) is expect_warning
    assert any("Size exception" in error for error in result.errors) is expect_error


def test_size_exception_with_reason_allows_large_diff():
    body = GOOD_BODY.replace(
        "Leaf change; revert the commit to roll back.",
        "Leaf change.\nSize exception: mechanical rename across modules.",
    )
    result = run_evaluate(body=body, diff_files=[diff_file("src/app.py", added=1001, deleted=10)])
    assert result.errors == []


def test_size_exception_without_reason_fails():
    body = GOOD_BODY.replace(
        "Leaf change; revert the commit to roll back.",
        "Leaf change.\nSize exception:   ",
    )
    result = run_evaluate(body=body, diff_files=[diff_file("src/app.py", added=1001)])
    assert any("Size exception" in error for error in result.errors)


def test_numstat_and_budget_exclude_lockfiles_and_binaries():
    numstat = (
        "10\t2\tsrc/app.py\n"
        "-\t-\tassets/logo.png\n"
        "900\t0\tuv.lock\n"
        "5\t0\tpnpm-lock.yaml\n"
        "4\t4\tpackage-lock.json\n"
        "6\t0\tyarn.lock\n"
        "7\t0\tCargo.lock\n"
        "8\t0\tpoetry.lock\n"
    )
    parsed = pr_contract.parse_numstat(numstat)
    assert parsed[1].binary is True
    result = run_evaluate(diff_files=parsed)
    assert result.changed_lines == 12


def test_trunk_paths_are_reported_and_require_risk_note():
    patterns = ["src/calc.py", "migrations/**", ".github/**"]
    touched = [
        diff_file("tests/test_other.py", added=2),
        diff_file("migrations/new.py", added=3),
        diff_file("src/calc.py", added=1),
    ]
    missing = run_evaluate(diff_files=touched, patterns=patterns)
    assert missing.trunk_files == ["migrations/new.py", "src/calc.py"]
    assert any("does not mention 'trunk'" in error for error in missing.errors)

    body = GOOD_BODY.replace(
        "Leaf change; revert the commit to roll back.",
        "Trunk change to calculation code; revert the commit to roll back.",
    )
    noted = run_evaluate(body=body, diff_files=touched, patterns=patterns)
    assert noted.errors == []
    assert noted.trunk_files == missing.trunk_files


def test_leaf_change_does_not_need_trunk_word():
    result = run_evaluate(
        diff_files=[diff_file("tests/test_other.py", added=2)],
        patterns=["src/calc.py"],
    )
    assert result.trunk_files == []
    assert result.errors == []


def test_missing_trunk_file_means_leaf():
    patterns = pr_contract.load_trunk_patterns(Path("/nonexistent/trunk-paths.txt"))
    assert patterns == []
    result = run_evaluate(diff_files=[diff_file("src/app.py", added=2)], patterns=patterns)
    assert result.trunk_files == []
    assert result.errors == []


def test_summary_contains_size_classification_files_and_warnings():
    patterns = ["src/calc.py"]
    body = GOOD_BODY.replace(
        "Leaf change; revert the commit to roll back.",
        "Trunk change; revert to roll back.",
    )
    result = run_evaluate(
        body=body,
        diff_files=[diff_file("src/calc.py", added=850)],
        patterns=patterns,
    )
    summary = pr_contract.summary_markdown(result)
    assert "Size: 850 changed lines" in summary
    assert "Classification: trunk" in summary
    assert "`src/calc.py`" in summary
    assert "Warnings: diff has 850 changed lines" in summary


def test_load_trunk_patterns_ignores_comments_and_blank_lines(tmp_path):
    trunk = tmp_path / "trunk.txt"
    trunk.write_text("# group\n\nmigrations/**\n  # another\nDockerfile\n", encoding="utf-8")
    assert pr_contract.load_trunk_patterns(trunk) == ["migrations/**", "Dockerfile"]
