"""v2 OpenRouter-powered 2-stage Investigate -> Reproduce-First TDD -> Fix solver."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from .github_discovery import IssueCandidate
from .openrouter import OpenRouterClient
from .sandbox import CommandResult, FileEdit, RepoSandbox, SandboxError, apply_edits

INVESTIGATE_PROMPT = """You are a senior open-source engineer investigating an issue before writing code.
Given the issue, repository file list, and initial grep matches, identify the exact files to read and your technical hypothesis.
Output ONLY a valid JSON object (no markdown fences, no commentary):
{
  "files_to_read": ["relative/path/1", "relative/path/2"],
  "search_queries": ["symbol_or_error_snippet"],
  "hypothesis": "concise technical root-cause or feature-design hypothesis"
}
Limit files_to_read to at most 8 existing files from the repository list.
"""

REPRO_TEST_PROMPT = """You are a senior open-source engineer following strict Reproduce-First TDD.
Write ONLY a focused unit test (adding a test to an existing test file or creating a new test file) that reproduces the reported bug BEFORE any production code is changed.
Do NOT modify production/source code yet — ONLY tests.
Output ONLY one or more edit blocks in this exact format (no JSON escaping needed):

<<<EDIT relative/path/to/test_file>>>
<<<OLD>>>
exact unique lines from the existing file (leave empty ONLY when creating a brand new file)
<<<NEW>>>
replacement or new file content
<<<END>>>
"""

FIX_PROMPT = """You are a senior open-source software engineer solving a real issue in a repository.
Rules:
1. Make the smallest, cleanest, most idiomatic change that directly resolves the issue.
2. Ensure focused unit tests cover the fix/feature and pass cleanly.
3. Never touch unrelated files, formatting, or dependencies.
4. Output using this exact plain-text format (NO JSON escaping needed):

PR_TITLE: concise conventional PR title (e.g. fix: handle null token in parser)
ROOT_CAUSE: 1-2 sentence explanation of the bug or feature requirement
FIX_SUMMARY: 1-2 sentence explanation of the change and test coverage

<<<EDIT relative/path/to/file>>>
<<<OLD>>>
exact unique lines from the existing file (leave empty ONLY when creating a brand new file)
<<<NEW>>>
replacement lines
<<<END>>>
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
    hypothesis: str = ""
    repro_verified: bool = False
    repro_output: str = ""


EDIT_BLOCK_RE = re.compile(
    r"<<<EDIT\s+([^>\n]+?)>>>\s*<<<OLD>>>\n?(.*?)\n?<<<NEW>>>\n?(.*?)\n?<<<END>>>",
    re.S,
)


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


def parse_edit_response(raw: str) -> tuple[dict[str, str], list[FileEdit]]:
    """Parse either <<<EDIT>>> blocks (preferred) or legacy JSON edit responses."""
    blocks = EDIT_BLOCK_RE.findall(raw)
    if blocks:
        meta: dict[str, str] = {}
        for key in ("PR_TITLE", "ROOT_CAUSE", "FIX_SUMMARY"):
            m = re.search(rf"^{key}:\s*(.+)$", raw, re.M)
            if m:
                meta[key.lower()] = m.group(1).strip()
        edits = [
            FileEdit(path=path.strip(), old_text=old_text, new_text=new_text)
            for path, old_text, new_text in blocks
            if path.strip()
        ]
        return meta, edits

    parsed = extract_json_object(raw)
    raw_edits = parsed.get("edits") or []
    edits = [
        FileEdit(
            path=str(e["path"]),
            old_text=str(e.get("old_text", "")),
            new_text=str(e.get("new_text", "")),
        )
        for e in raw_edits
    ]
    meta = {
        "pr_title": str(parsed.get("pr_title") or "").strip(),
        "root_cause": str(parsed.get("root_cause") or "").strip(),
        "fix_summary": str(parsed.get("fix_summary") or "").strip(),
    }
    return meta, edits


def extract_issue_symbols(issue: IssueCandidate) -> list[str]:
    """Extract likely code identifiers, backticked symbols, or file names from an issue."""
    text = f"{issue.title}\n{issue.body}"
    backticked = re.findall(r"`([A-Za-z_][A-Za-z0-9_./:-]{2,50})`", text)
    camel_or_snake = re.findall(r"\b([a-z]+_[a-z0-9_]{2,}|[A-Z][a-z]+[A-Z][A-Za-z0-9]+)\b", text)
    seen: list[str] = []
    for tok in backticked + camel_or_snake:
        t = tok.strip()
        if t and t not in seen:
            seen.append(t)
        if len(seen) >= 8:
            break
    return seen


def read_selected_files(repo_dir: Path, paths: list[str], max_chars: int = 28000) -> str:
    """Read requested repository files safely up to max_chars."""
    root = repo_dir.resolve()
    blocks: list[str] = []
    used = 0
    seen: set[str] = set()

    for rel in paths:
        norm = rel.strip().lstrip("/")
        if not norm or norm in seen or ".." in Path(norm).parts:
            continue
        seen.add(norm)
        p = (root / norm).resolve()
        try:
            p.relative_to(root)
        except ValueError:
            continue
        if not p.is_file():
            continue
        try:
            content = p.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        snippet = content[:7000]
        block = f"=== FILE: {norm} ===\n{snippet}\n"
        if used + len(block) > max_chars:
            break
        blocks.append(block)
        used += len(block)
    return "\n".join(blocks)


def select_relevant_files(repo_dir: Path, all_files: list[str], issue: IssueCandidate, max_chars: int = 24000) -> str:
    """Fallback heuristic file selector when Stage 1 doesn't specify files."""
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
        selected = [f for f in all_files if f.endswith((".py", ".js", ".ts", ".go", ".rs"))][:8]

    return read_selected_files(repo_dir, selected, max_chars=max_chars)


def _investigate_issue(
    sb: RepoSandbox,
    all_files: list[str],
    issue: IssueCandidate,
    or_client: OpenRouterClient,
) -> tuple[str, str]:
    """Stage 1: Ask a reasoning free model which files/symbols to inspect. Returns (context_text, hypothesis)."""
    assert sb.repo_dir is not None
    symbols = extract_issue_symbols(issue)
    grep_hits: list[str] = []
    for sym in symbols[:5]:
        hits = sb.grep_repo(sym, limit=8)
        if hits:
            grep_hits.append(f"# grep {sym}\n" + "\n".join(hits))

    prompt = (
        f"Repository: {issue.repo} (language: {issue.language}, track: {issue.track})\n"
        f"Issue #{issue.number}: {issue.title}\n\n"
        f"Issue Description:\n{issue.body[:3500]}\n\n"
        f"Repository files (up to 160):\n" + "\n".join(all_files[:160]) + "\n\n"
        f"Initial grep matches:\n" + ("\n\n".join(grep_hits) if grep_hits else "(none)")
    )

    try:
        raw, _model = or_client.chat(
            [
                {"role": "system", "content": INVESTIGATE_PROMPT},
                {"role": "user", "content": prompt},
            ],
            max_tokens=4096,
            role="reasoning",
        )
        plan = extract_json_object(raw)
        files_to_read = [str(f) for f in (plan.get("files_to_read") or [])][:8]
        extra_queries = [str(q) for q in (plan.get("search_queries") or [])][:4]
        hypothesis = str(plan.get("hypothesis") or "").strip()

        extra_hits: list[str] = []
        for q in extra_queries:
            hits = sb.grep_repo(q, limit=10)
            for h in hits:
                # Also pull the matched filename into files_to_read if not already there.
                fname = h.split(":", 1)[0]
                if fname and fname not in files_to_read and len(files_to_read) < 10:
                    files_to_read.append(fname)
            if hits:
                extra_hits.append(f"# grep {q}\n" + "\n".join(hits))

        file_ctx = read_selected_files(sb.repo_dir, files_to_read, max_chars=26000)
        if not file_ctx:
            file_ctx = select_relevant_files(sb.repo_dir, all_files, issue)
        if extra_hits:
            file_ctx = "=== GREP HITS ===\n" + "\n".join(extra_hits)[:4000] + "\n\n" + file_ctx
        return file_ctx, hypothesis
    except Exception:
        return select_relevant_files(sb.repo_dir, all_files, issue), ""


def _attempt_repro_test(
    sb: RepoSandbox,
    issue: IssueCandidate,
    context_files: str,
    hypothesis: str,
    or_client: OpenRouterClient,
) -> tuple[bool, str, list[FileEdit]]:
    """Stage 2a: For bug/security tracks, try writing a failing reproduction test first."""
    assert sb.repo_dir is not None
    if issue.track == "feature":
        return False, "", []

    prompt = (
        f"Repository: {issue.repo} ({issue.language})\n"
        f"Issue #{issue.number}: {issue.title}\n"
        f"Hypothesis: {hypothesis or '(investigate from files)'}\n\n"
        f"Issue Description:\n{issue.body[:3000]}\n\n"
        f"Relevant files:\n{context_files[:20000]}\n"
    )
    try:
        raw, _model = or_client.chat(
            [
                {"role": "system", "content": REPRO_TEST_PROMPT},
                {"role": "user", "content": prompt},
            ],
            max_tokens=8000,
            role="coding",
        )
        _meta, edits = parse_edit_response(raw)
        if not edits:
            return False, "", []
        sb.reset_changes()
        apply_edits(sb.repo_dir, edits)
        repro_res = sb.run_tests()
        if repro_res.returncode != 0:
            # Confirmed! The new test fails on unpatched code.
            return True, repro_res.combined_output[-2500:], edits
    except Exception:
        pass
    finally:
        sb.reset_changes()

    return False, "", []


def attempt_fix(
    issue: IssueCandidate,
    or_client: OpenRouterClient,
    test_timeout: int = 90,
    max_repair_attempts: int = 2,
    max_repo_files: int = 2000,
) -> VerifiedFix | None:
    """Clone issue.repo in cloud sandbox, investigate, reproduce (TDD), fix, and verify tests."""
    with RepoSandbox(issue.repo, timeout=test_timeout) as sb:
        all_files = sb.list_files(limit=max_repo_files + 1)
        if len(all_files) > max_repo_files:
            print(
                f"[fixer] {issue.repo}#{issue.number}: skipped huge monorepo (>{max_repo_files} files).",
                flush=True,
            )
            return None

        baseline = sb.setup_and_baseline_test()
        if baseline is None:
            print(f"[fixer] {issue.repo}#{issue.number}: no supported test runner detected.", flush=True)
            return None
        if baseline.returncode != 0:
            print(
                f"[fixer] {issue.repo}#{issue.number}: baseline failed (rc={baseline.returncode}, cmd={' '.join(sb.test_cmd)}).",
                flush=True,
            )
            return None
        print(f"[fixer] {issue.repo}#{issue.number}: baseline PASS ({' '.join(sb.test_cmd)}).", flush=True)

        assert sb.repo_dir is not None
        all_files = all_files[:300]

        # Stage 1: Investigate & locate exact files.
        context_files, hypothesis = _investigate_issue(sb, all_files, issue, or_client)
        print(f"[fixer] {issue.repo}#{issue.number}: Stage 1 complete (ctx={len(context_files)} chars).", flush=True)

        # Stage 2a: Reproduce-First TDD test (for bugs & security/perf).
        repro_verified, repro_output, repro_edits = _attempt_repro_test(
            sb, issue, context_files, hypothesis, or_client
        )
        print(f"[fixer] {issue.repo}#{issue.number}: Stage 2a repro_verified={repro_verified}.", flush=True)

        repro_section = (
            f"\nConfirmed failing reproduction test output (repro edits will be kept or you can refine them):\n{repro_output[-1500:]}\n"
            if repro_verified
            else ""
        )

        user_prompt = (
            f"Repository: {issue.repo} (language: {issue.language}, track: {issue.track})\n"
            f"Issue #{issue.number}: {issue.title}\n"
            f"Issue URL: {issue.url}\n"
            f"Investigation Hypothesis: {hypothesis or '(see files below)'}\n\n"
            f"Issue Description:\n{issue.body[:4000]}\n"
            f"{repro_section}\n"
            f"Repository file tree (partial):\n" + "\n".join(all_files[:120]) + "\n\n"
            f"Relevant file contents:\n{context_files}\n"
        )

        messages: list[dict[str, str]] = [
            {"role": "system", "content": FIX_PROMPT},
            {"role": "user", "content": user_prompt},
        ]

        for attempt_idx in range(max_repair_attempts + 1):
            raw_reply, model_used = or_client.chat(messages, role="coding")
            try:
                meta, edits = parse_edit_response(raw_reply)
                if not edits:
                    raise SandboxError("Model returned zero edits.")
                sb.reset_changes()
                # If we had a verified repro test and model didn't touch that test file, apply repro test too.
                edited_paths = {e.path.strip().lstrip("/") for e in edits}
                for re_edit in repro_edits:
                    if re_edit.path.strip().lstrip("/") not in edited_paths:
                        try:
                            apply_edits(sb.repo_dir, [re_edit])
                        except Exception:
                            pass
                apply_edits(sb.repo_dir, edits)
            except Exception as exc:
                print(
                    f"[fixer] {issue.repo}#{issue.number}: attempt {attempt_idx + 1} ({model_used}) edit apply failed: {exc}",
                    flush=True,
                )
                messages.append({"role": "assistant", "content": raw_reply[:3000]})
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            f"Your edits could not be applied: {exc}. "
                            "Please return valid <<<EDIT path>>> / <<<OLD>>> / <<<NEW>>> / <<<END>>> blocks with exact unique lines from the file."
                        ),
                    }
                )
                continue

            after = sb.run_tests()
            diff = sb.git_diff().strip()
            print(
                f"[fixer] {issue.repo}#{issue.number}: attempt {attempt_idx + 1} ({model_used}) rc={after.returncode}, diff_bytes={len(diff)}",
                flush=True,
            )
            if after.returncode == 0 and diff and len(diff) <= 45000:
                return VerifiedFix(
                    issue=issue,
                    model_used=model_used,
                    root_cause=str(meta.get("root_cause") or "").strip(),
                    fix_summary=str(meta.get("fix_summary") or "").strip(),
                    pr_title=str(meta.get("pr_title") or f"fix: resolve #{issue.number}").strip(),
                    diff=diff,
                    test_command=" ".join(sb.test_cmd),
                    baseline_result=baseline,
                    after_result=after,
                    hypothesis=hypothesis,
                    repro_verified=repro_verified,
                    repro_output=repro_output,
                )

            messages.append({"role": "assistant", "content": raw_reply[:3000]})
            messages.append(
                {
                    "role": "user",
                    "content": (
                        f"Tests failed (exit code {after.returncode}) or diff was empty.\n"
                        f"Test command: {' '.join(sb.test_cmd)}\n"
                        f"Test output:\n{after.combined_output[-4000:]}\n\n"
                        "Please fix the issue and return updated <<<EDIT path>>> / <<<OLD>>> / <<<NEW>>> / <<<END>>> blocks."
                    ),
                }
            )

    return None
