"""Format and publish verified v2 candidate fixes as GitHub Issues in the tracker repo."""

from __future__ import annotations

import json
import re
from typing import Any

from .fixer import VerifiedFix
from .github_discovery import TRACK_DISPLAY, GitHubClient

META_START = "<!-- oss-hunter-meta"
META_END = "oss-hunter-meta -->"
DIFF_FENCE_RE = re.compile(r"```diff\n(.*?)\n```", re.S)

TRACK_LABEL = {
    "security_perf": "track:security-perf",
    "heavy_bug": "track:heavy-bug",
    "feature": "track:feature",
    "good_first_bug": "track:good-first-bug",
}


def build_candidate_issue_body(fix: VerifiedFix) -> str:
    """Create a human-reviewable Markdown report + machine-readable metadata for cloud PR submission."""
    meta = {
        "target_repo": fix.issue.repo,
        "issue_number": fix.issue.number,
        "issue_url": fix.issue.url,
        "default_branch": fix.issue.default_branch,
        "pr_title": fix.pr_title,
        "requires_ai_disclosure": fix.issue.policy.requires_ai_disclosure,
        "model_used": fix.model_used,
        "track": fix.issue.track,
        "impact_score": fix.issue.impact_score,
        "repro_verified": fix.repro_verified,
        "root_cause": fix.root_cause[:600],
        "fix_summary": fix.fix_summary[:600],
        "test_command": fix.test_command[:200],
    }
    track_name = TRACK_DISPLAY.get(fix.issue.track, fix.issue.track)
    disclosure_note = (
        "**AI Disclosure Required:** Yes — this repo's guidelines ask for AI disclosure, so the cloud submitter will include it in the PR body."
        if fix.issue.policy.requires_ai_disclosure
        else "**AI Disclosure Required:** Not explicitly required in `CONTRIBUTING.md`."
    )

    tdd_line = (
        "- **TDD Reproduction Proof:** Confirmed (`Baseline: PASS` -> `New Repro Test: FAIL` -> `After Fix: PASS`)"
        if fix.repro_verified
        else "- **TDD Reproduction Proof:** Verified via full test suite pass after change."
    )

    repro_details = ""
    if fix.repro_verified and fix.repro_output:
        repro_details = f"""
<details>
<summary>Pre-Fix Failing Reproduction Test Output</summary>

```text
{fix.repro_output[-2000:]}
```

</details>
"""

    hypothesis_section = (
        f"\n### Investigation Hypothesis\n{fix.hypothesis}\n" if fix.hypothesis else ""
    )

    after_tail = fix.after_result.combined_output[-2500:] or "(no output)"

    return f"""{META_START}
{json.dumps(meta, indent=2)}
{META_END}

## Verified Open-Source Candidate ({track_name} | Impact Score: {fix.issue.impact_score})

- **Target Repo:** `{fix.issue.repo}` ({fix.issue.stars} stars, {fix.issue.recent_merged_prs} PRs merged recently, `{fix.issue.language}`)
- **Target Issue:** {fix.issue.url}
- **Track:** `{track_name}`
- **Proposed PR Title:** `{fix.pr_title}`
- **Model Used (OpenRouter Free):** `{fix.model_used}`
- **Policy Check:** {fix.issue.policy.reason}
- {disclosure_note}
{hypothesis_section}
### Root Cause / Requirement
{fix.root_cause or "(see diff below)"}

### Fix Summary
{fix.fix_summary or "(see diff below)"}

### Verification Evidence
- **Test Command:** `{fix.test_command}`
- **Baseline Tests:** Passed (exit code `{fix.baseline_result.returncode}`)
{tdd_line}
- **Post-Fix Tests:** Passed (exit code `{fix.after_result.returncode}`)
{repro_details}
<details>
<summary>Post-Fix Test Output</summary>

```text
{after_tail}
```

</details>

### Verified Patch (`git diff`)

```diff
{fix.diff}
```

---
### How to Submit (100% in Cloud — Zero Local Clone)
1. Review the diff and test evidence above.
2. Add the **`approved`** label to this issue (or trigger the **Submit Approved PR** workflow in Actions with this issue number).
3. GitHub Actions will fork `{fix.issue.repo}`, apply this exact verified patch on a clean branch, and open the PR automatically.
"""


def parse_candidate_issue_body(body: str) -> tuple[dict[str, Any], str]:
    """Parse metadata JSON and verified diff patch from a tracker issue body."""
    start = body.find(META_START)
    end = body.find(META_END)
    if start == -1 or end == -1 or end <= start:
        raise ValueError("Candidate issue is missing oss-hunter-meta block.")
    meta_raw = body[start + len(META_START) : end].strip()
    meta = json.loads(meta_raw)

    diff_match = DIFF_FENCE_RE.search(body)
    if not diff_match:
        raise ValueError("Candidate issue is missing ```diff block.")
    diff_text = diff_match.group(1)
    if not diff_text.endswith("\n"):
        diff_text += "\n"
    return meta, diff_text


def publish_candidate_issue(gh: GitHubClient, tracker_repo: str, fix: VerifiedFix) -> str:
    """Create a tracking issue in tracker_repo and return its HTML URL."""
    tag = "TDD" if fix.repro_verified else "Verified"
    title = f"[{tag}] {fix.issue.repo}#{fix.issue.number}: {fix.pr_title}"[:240]
    body = build_candidate_issue_body(fix)
    labels = ["candidate-fix"]
    track_lbl = TRACK_LABEL.get(fix.issue.track)
    if track_lbl:
        labels.append(track_lbl)
    created = gh.request_json(
        f"/repos/{tracker_repo}/issues",
        method="POST",
        payload={
            "title": title,
            "body": body,
            "labels": labels,
        },
    )
    return str(created.get("html_url") or "")
