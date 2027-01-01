"""Unit tests for oss-fix-hunter v2."""

from __future__ import annotations

from pathlib import Path

import pytest

from oss_hunter.fixer import VerifiedFix, extract_issue_symbols, extract_json_object, parse_edit_response
from oss_hunter.github_discovery import (
    IssueCandidate,
    PolicyCheck,
    analyze_policy_text,
    build_track_queries,
    compute_impact_score,
)
from oss_hunter.openrouter import FreeModel, OpenRouterClient, rank_free_models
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


def test_role_aware_model_routing() -> None:
    client = OpenRouterClient(api_key="dummy")
    client._discovered = [
        FreeModel("qwen/qwen3-coder:free", "Qwen Coder", 65536),
        FreeModel("prime-intellect/intellect-4:free", "Intellect 4", 1048576),
    ]
    assert client.get_models(role="coding")[0] == "qwen/qwen3-coder:free"
    assert client.get_models(role="reasoning")[0] == "prime-intellect/intellect-4:free"


def test_compute_impact_score_ranks_security_and_heavy_bugs_higher() -> None:
    sec = compute_impact_score(stars=500, recent_merged_prs=10, track="security_perf", reactions=5)
    heavy = compute_impact_score(stars=500, recent_merged_prs=10, track="heavy_bug", reactions=5)
    gfi = compute_impact_score(stars=500, recent_merged_prs=10, track="good_first_bug", reactions=5)
    assert sec > heavy > gfi


def test_build_track_queries_covers_all_four_tracks() -> None:
    queries = build_track_queries(("security_perf", "heavy_bug", "feature", "good_first_bug"), ("Python",))
    tracks_present = {t for t, _ in queries}
    assert tracks_present == {"security_perf", "heavy_bug", "feature", "good_first_bug"}
    assert all("language:python" in q for _, q in queries)


def test_analyze_policy_text_detects_ban_and_disclosure() -> None:
    banned = analyze_policy_text("Please note: No AI-generated PRs are accepted here.")
    assert banned.allows_ai_assisted is False

    relay = analyze_policy_text("Work goes through a shared pool of contributors via contributor relay (hivecommons).")
    assert relay.allows_ai_assisted is False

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

    with pytest.raises(SandboxError, match="old_text cannot be empty"):
        apply_edits(tmp_path, [FileEdit(path="app.py", old_text="", new_text="overwrite")])

    # Whitespace-tolerant fallback when indentation differs slightly.
    changed_ws = apply_edits(
        tmp_path,
        [FileEdit(path="app.py", old_text="  return a + b", new_text="    return a + b + 0")],
    )
    assert changed_ws == ["app.py"]
    assert "return a + b + 0" in src.read_text(encoding="utf-8")


def test_extract_json_object_and_symbols() -> None:
    raw = 'Here is the fix:\n```json\n{"pr_title": "fix: bug", "edits": []}\n```'
    parsed = extract_json_object(raw)
    assert parsed["pr_title"] == "fix: bug"

    issue = IssueCandidate(
        repo="org/demo",
        number=7,
        title="Crash in `parse_token` with MemoryBuffer",
        body="See `src/parser.py`",
        url="https://github.com/org/demo/issues/7",
        default_branch="main",
        language="Python",
        stars=50,
        recent_merged_prs=3,
        policy=PolicyCheck(True, False, "", "ok"),
    )
    syms = extract_issue_symbols(issue)
    assert "parse_token" in syms
    assert "src/parser.py" in syms
    assert "MemoryBuffer" in syms


def test_reporter_v2_tdd_roundtrip() -> None:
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
        track="heavy_bug",
        impact_score=86.5,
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
        hypothesis="Operator typo in add() causes negative output.",
        repro_verified=True,
        repro_output="FAILED tests/test_add.py::test_repro - assert -1 == 5",
    )

    body = build_candidate_issue_body(fix)
    assert "TDD Reproduction Proof" in body
    assert "Heavy Bug / Regression" in body
    meta, diff = parse_candidate_issue_body(body)
    assert meta["target_repo"] == "org/demo"
    assert meta["issue_number"] == 42
    assert meta["track"] == "heavy_bug"
    assert meta["repro_verified"] is True
    assert "+return a + b" in diff


def test_parse_edit_response_blocks() -> None:
    raw = """PR_TITLE: fix: quote handling in parser
ROOT_CAUSE: Double quotes broke unescaped string matching.
FIX_SUMMARY: Handle quotes properly and add test.

<<<EDIT src/parser.py>>>
<<<OLD>>>
if token == "bad":
    return None
<<<NEW>>>
if token == "bad":
    return ""
<<<END>>>
"""
    meta, edits = parse_edit_response(raw)
    assert meta["pr_title"] == "fix: quote handling in parser"
    assert "Double quotes" in meta["root_cause"]
    assert len(edits) == 1
    assert edits[0].path == "src/parser.py"
    assert 'return ""' in edits[0].new_text
