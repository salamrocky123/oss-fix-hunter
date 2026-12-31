"""Unit tests for oss-fix-hunter."""

from __future__ import annotations

from pathlib import Path

import pytest

from oss_hunter.fixer import VerifiedFix, extract_json_object
from oss_hunter.github_discovery import IssueCandidate, PolicyCheck, analyze_policy_text
from oss_hunter.openrouter import FreeModel, rank_free_models
from oss_hunter.reporter import build_candidate_issue_body, parse_candidate_issue_body
from oss_hunter.sandbox import CommandResult, FileEdit, SandboxError, apply_edits


def test_rank_free_models_prefers_coding_and_non_tiny() -> None:
    models = [
        FreeModel("liquid/lfm-3-1.7b:free", "Tiny", 32000),
        FreeModel("google/gemma-4-31b-it:free", "Gemma 31B", 131072),
        FreeModel("qwen/qwen3-coder:free", "Qwen Coder", 65536),
    ]
    ranked = rank_free_models(models)
    assert ranked[0].model_id == "qwen/qwen3-coder:free"
    assert ranked[-1].model_id == "liquid/lfm-3-1.7b:free"


def test_analyze_policy_text_detects_ban_and_disclosure() -> None:
    banned = analyze_policy_text("Please note: No AI-generated PRs are accepted here.")
    assert banned.allows_ai_assisted is False

    disclose = analyze_policy_text("You may use tools, but please disclose AI assistance in your PR.")
    assert disclose.allows_ai_assisted is True
    assert disclose.requires_ai_disclosure is True

    neutral = analyze_policy_text("Run pytest before opening a pull request.")
    assert neutral.allows_ai_assisted is True
    assert neutral.requires_ai_disclosure is False


def test_apply_edits_modifies_and_creates_and_blocks_traversal(tmp_path: Path) -> None:
    src = tmp_path / "app.py"
    src.write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")

    changed = apply_edits(
        tmp_path,
        [
            FileEdit(path="app.py", old_text="return a - b", new_text="return a + b"),
            FileEdit(path="tests/test_add.py", old_text="", new_text="def test_ok():\n    assert True\n"),
        ],
    )
    assert changed == ["app.py", "tests/test_add.py"]
    assert "return a + b" in src.read_text(encoding="utf-8")
    assert (tmp_path / "tests/test_add.py").exists()

    with pytest.raises(SandboxError):
        apply_edits(tmp_path, [FileEdit(path="../escape.py", old_text="", new_text="bad")])


def test_extract_json_object_handles_fences() -> None:
    raw = 'Here is the fix:\n```json\n{"pr_title": "fix: bug", "edits": []}\n```'
    parsed = extract_json_object(raw)
    assert parsed["pr_title"] == "fix: bug"


def test_reporter_roundtrip() -> None:
    issue = IssueCandidate(
        repo="org/demo",
        number=42,
        title="Broken sum",
        body="Details",
        url="https://github.com/org/demo/issues/42",
        default_branch="main",
        language="Python",
        stars=120,
        recent_merged_prs=5,
        policy=PolicyCheck(True, True, "", "Disclosure requested"),
    )
    fix = VerifiedFix(
        issue=issue,
        model_used="z-ai/glm-5.3:free",
        root_cause="Used subtraction instead of addition.",
        fix_summary="Fixed operator and added regression test.",
        pr_title="fix: use addition in add()",
        diff="diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-return a - b\n+return a + b",
        test_command="pytest -q",
        baseline_result=CommandResult("pytest -q", 0, "1 passed", ""),
        after_result=CommandResult("pytest -q", 0, "2 passed", ""),
    )

    body = build_candidate_issue_body(fix)
    meta, diff = parse_candidate_issue_body(body)
    assert meta["target_repo"] == "org/demo"
    assert meta["issue_number"] == 42
    assert meta["requires_ai_disclosure"] is True
    assert "+return a + b" in diff
