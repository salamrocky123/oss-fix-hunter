"""OpenRouter-powered bug fixer with test-verified repair loop."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from .github_discovery import IssueCandidate
from .openrouter import OpenRouterClient
from .sandbox import CommandResult, FileEdit, RepoSandbox, SandboxError, apply_edits

SYSTEM_PROMPT = """You are a senior open-source software engineer fixing a real bug in a repository.
Rules:
1. Make the smallest, cleanest, most idiomatic fix that directly addresses the issue.
2. Add or update a focused unit test that reproduces the bug and proves the fix works.
3. Never touch unrelated files, formatting, or dependencies.
4. Output ONLY a valid JSON object (no markdown fences, no commentary) with this exact schema:
{
  "root_cause": "1-2 sentence explanation of the bug",
  "fix_summary": "1-2 sentence explanation of the fix and regression test",
  "pr_title": "concise PR title (e.g. fix: handle empty input in parser)",
  "edits": [
    {
      "path": "relative/path/to/file",
      "old_text": "exact unique snippet from the existing file (or empty string ONLY when creating a brand new test file)",
      "new_text": "replacement text"
    }
  ]
}
"""


@dataclass(frozen=True)
class VerifiedFix:
    issue: IssueCandidate
    model_used: str
    root_cause: str
    fix_summary: str
    pr_title: str
    diff: str
    test_command: str
    baseline_result: CommandResult
    after_result: CommandResult


def extract_json_object(raw: str) -> dict:
    """Extract the first JSON object from an LLM response (handling optional markdown fences)."""
    text = raw.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    if fence:
        text = fence.group(1)
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise ValueError("No JSON object found in model output.")
    return json.loads(text[start : end + 1])


def select_relevant_files(repo_dir: Path, all_files: list[str], issue: IssueCandidate, max_chars: int = 24000) -> str:
    """Pick the most relevant source/test files based on issue text tokens."""
    issue_text = f"{issue.title}\n{issue.body}".lower()
    tokens = {
        tok
        for tok in re.findall(r"[a-zA-Z_][a-zA-Z0-9_./-]{2,}", issue_text)
        if tok not in {"the", "and", "for", "with", "that", "this", "from", "when", "error", "bug", "issue"}
    }

    scored: list[tuple[int, str]] = []
    for rel in all_files:
        low = rel.lower()
        if any(low.endswith(ext) for ext in (".png", ".jpg", ".svg", ".lock", ".pdf", ".min.js", ".map", ".ico")):
            continue
        score = 0
        for tok in tokens:
            if tok in low:
                score += 5
        if "test" in low:
            score += 1
        if score > 0:
            scored.append((score, rel))

    scored.sort(key=lambda x: (-x[0], len(x[1])))
    selected = [rel for _, rel in scored[:10]]
    if not selected:
        selected = [
            f
            for f in all_files
            if f.endswith((".py", ".js", ".ts", ".go", ".rs"))
        ][:8]

    blocks: list[str] = []
    used = 0
    for rel in selected:
        p = repo_dir / rel
        if not p.is_file():
            continue
        try:
            content = p.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        snippet = content[:6000]
        block = f"=== FILE: {rel} ===\n{snippet}\n"
        if used + len(block) > max_chars:
            break
        blocks.append(block)
        used += len(block)
    return "\n".join(blocks)


def attempt_fix(
    issue: IssueCandidate,
    or_client: OpenRouterClient,
    test_timeout: int = 180,
    max_repair_attempts: int = 2,
) -> VerifiedFix | None:
    """Clone issue.repo in cloud sandbox, verify baseline, fix with OpenRouter, verify tests."""
    with RepoSandbox(issue.repo, timeout=test_timeout) as sb:
        baseline = sb.setup_and_baseline_test()
        if baseline is None:
            return None
        # Only proceed when baseline test environment actually runs cleanly.
        if baseline.returncode != 0:
            return None

        assert sb.repo_dir is not None
        all_files = sb.list_files()
        context_files = select_relevant_files(sb.repo_dir, all_files, issue)

        user_prompt = (
            f"Repository: {issue.repo} (language: {issue.language})\n"
            f"Issue #{issue.number}: {issue.title}\n"
            f"Issue URL: {issue.url}\n\n"
            f"Issue Description:\n{issue.body[:4000]}\n\n"
            f"Repository file tree (partial):\n" + "\n".join(all_files[:120]) + "\n\n"
            f"Relevant file contents:\n{context_files}\n"
        )

        messages: list[dict[str, str]] = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ]

        for _attempt in range(max_repair_attempts + 1):
            raw_reply, model_used = or_client.chat(messages)
            try:
                parsed = extract_json_object(raw_reply)
                raw_edits = parsed.get("edits") or []
                edits = [
                    FileEdit(
                        path=str(e["path"]),
                        old_text=str(e.get("old_text", "")),
                        new_text=str(e.get("new_text", "")),
                    )
                    for e in raw_edits
                ]
                if not edits:
                    raise SandboxError("Model returned zero edits.")
                sb.reset_changes()
                apply_edits(sb.repo_dir, edits)
            except Exception as exc:
                messages.append({"role": "assistant", "content": raw_reply[:3000]})
                messages.append(
                    {
                        "role": "user",
                        "content": f"Your edits could not be applied: {exc}. Please return a corrected JSON object with exact unique old_text snippets.",
                    }
                )
                continue

            after = sb.run_tests()
            diff = sb.git_diff().strip()
            if after.returncode == 0 and diff and len(diff) <= 40000:
                return VerifiedFix(
                    issue=issue,
                    model_used=model_used,
                    root_cause=str(parsed.get("root_cause") or "").strip(),
                    fix_summary=str(parsed.get("fix_summary") or "").strip(),
                    pr_title=str(parsed.get("pr_title") or f"fix: resolve #{issue.number}").strip(),
                    diff=diff,
                    test_command=" ".join(sb.test_cmd),
                    baseline_result=baseline,
                    after_result=after,
                )

            messages.append({"role": "assistant", "content": raw_reply[:3000]})
            messages.append(
                {
                    "role": "user",
                    "content": (
                        f"Tests failed (exit code {after.returncode}) or diff was empty.\n"
                        f"Test command: {' '.join(sb.test_cmd)}\n"
                        f"Test output:\n{after.combined_output[-4000:]}\n\n"
                        "Please fix the issue and return the updated JSON object."
                    ),
                }
            )

    return None
