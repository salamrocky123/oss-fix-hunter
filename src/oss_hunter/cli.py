"""CLI entrypoints for oss-fix-hunter (runs 100% in GitHub Actions cloud)."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from .config import HunterConfig
from .fixer import attempt_fix
from .github_discovery import GitHubClient
from .openrouter import OpenRouterClient, fetch_free_models
from .reporter import parse_candidate_issue_body, publish_candidate_issue


def cmd_list_free_models() -> int:
    models = fetch_free_models()
    for m in models:
        print(f"{m.model_id}\tctx={m.context_length}\t{m.name}")
    return 0


def cmd_hunt(cfg: HunterConfig, dry_run: bool = False) -> int:
    gh = GitHubClient(token=cfg.github_token)
    or_client = OpenRouterClient(
        api_key=cfg.openrouter_api_key,
        timeout=cfg.model_timeout_seconds,
    )

    tracked = gh.get_already_tracked_urls(cfg.tracker_repo) if cfg.tracker_repo else set()
    print(f"[hunt] Discovering candidate bug issues (already tracked: {len(tracked)})...")

    candidates = gh.discover_candidates(
        languages=cfg.languages,
        tracks=cfg.tracks,
        min_stars=cfg.min_stars,
        active_pr_days=cfg.active_pr_days,
        max_scan=cfg.max_issues_to_scan,
        max_per_repo=cfg.max_per_repo,
        already_tracked=tracked,
    )
    print(f"[hunt] Found {len(candidates)} eligible active issues (sorted by impact).", flush=True)

    started_at = time.monotonic()
    verified_count = 0
    for issue in candidates:
        if verified_count >= cfg.max_candidates_per_run:
            break
        elapsed = time.monotonic() - started_at
        if elapsed >= cfg.max_run_seconds:
            print(
                f"[hunt] Reached soft time budget ({int(elapsed)}s >= {cfg.max_run_seconds}s); finishing cleanly.",
                flush=True,
            )
            break
        print(
            f"[hunt] Attempting [{issue.track} | score={issue.impact_score}] {issue.repo}#{issue.number}: {issue.title}",
            flush=True,
        )
        try:
            fix = attempt_fix(
                issue=issue,
                or_client=or_client,
                test_timeout=cfg.test_timeout_seconds,
                max_repair_attempts=cfg.max_repair_attempts,
            )
        except Exception as exc:
            print(f"[hunt] Skipped {issue.repo}#{issue.number} due to error: {exc}", flush=True)
            continue

        if fix is None:
            print(f"[hunt] Could not verify a passing fix for {issue.repo}#{issue.number}.", flush=True)
            continue

        verified_count += 1
        print(f"[hunt] VERIFIED fix for {issue.repo}#{issue.number} via {fix.model_used}!", flush=True)

        if dry_run or not cfg.tracker_repo:
            print(f"[hunt] Dry-run PR title: {fix.pr_title}", flush=True)
            continue

        report_url = publish_candidate_issue(gh, cfg.tracker_repo, fix)
        print(f"[hunt] Published review candidate: {report_url}", flush=True)

    print(f"[hunt] Completed. Verified candidates this run: {verified_count}", flush=True)
    return 0


def cmd_submit(cfg: HunterConfig, tracker_issue_number: int) -> int:
    """Submit a human-approved candidate issue as an upstream PR, 100% in the cloud."""
    if not cfg.tracker_repo:
        raise RuntimeError("HUNTER_TRACKER_REPO / GITHUB_REPOSITORY is required.")

    tracker_token = (os.environ.get("GITHUB_TOKEN") or cfg.github_token).strip()
    contrib_token = (os.environ.get("GH_CONTRIB_TOKEN") or "").strip()

    if not tracker_token:
        raise RuntimeError("GITHUB_TOKEN is required to read the tracker issue.")

    tracker_gh = GitHubClient(token=tracker_token)
    issue_data = tracker_gh.request_json(f"/repos/{cfg.tracker_repo}/issues/{tracker_issue_number}")
    meta, diff_text = parse_candidate_issue_body(str(issue_data.get("body") or ""))

    if not contrib_token:
        msg = (
            "Could not submit PR: `GH_CONTRIB_TOKEN` repository secret is empty. "
            "Create a GitHub Classic PAT with `public_repo` scope and save it as `GH_CONTRIB_TOKEN` in Settings -> Secrets -> Actions, "
            "then re-run the `Submit Approved PR (Cloud)` workflow."
        )
        print(f"[submit] ERROR: {msg}", flush=True)
        try:
            tracker_gh.request_json(
                f"/repos/{cfg.tracker_repo}/issues/{tracker_issue_number}/comments",
                method="POST",
                payload={"body": msg},
            )
        except Exception:
            pass
        return 1

    contrib_gh = GitHubClient(token=contrib_token)
    try:
        me = contrib_gh.request_json("/user")
    except Exception as exc:
        msg = (
            f"Could not submit PR: `GH_CONTRIB_TOKEN` failed authentication ({exc}). "
            "Please replace `GH_CONTRIB_TOKEN` in Settings -> Secrets -> Actions with a valid GitHub Classic PAT (`public_repo` scope, starting with `ghp_` or `github_pat_`), "
            "then re-run the `Submit Approved PR (Cloud)` workflow for this issue."
        )
        print(f"[submit] ERROR: {msg}", flush=True)
        try:
            tracker_gh.request_json(
                f"/repos/{cfg.tracker_repo}/issues/{tracker_issue_number}/comments",
                method="POST",
                payload={"body": msg},
            )
        except Exception:
            pass
        return 1

    target_repo = str(meta["target_repo"])
    issue_number = int(meta["issue_number"])
    default_branch = str(meta.get("default_branch") or "main")
    pr_title = str(meta.get("pr_title") or f"fix: resolve #{issue_number}")
    requires_disclosure = bool(meta.get("requires_ai_disclosure", False))

    # Skip if upstream issue was already closed before approval.
    try:
        upstream_issue = contrib_gh.request_json(f"/repos/{target_repo}/issues/{issue_number}")
        if str(upstream_issue.get("state") or "").lower() == "closed":
            msg = f"Skipped PR submission: upstream issue `{target_repo}#{issue_number}` is already closed."
            print(f"[submit] {msg}", flush=True)
            tracker_gh.request_json(
                f"/repos/{cfg.tracker_repo}/issues/{tracker_issue_number}/comments",
                method="POST",
                payload={"body": msg},
            )
            tracker_gh.request_json(
                f"/repos/{cfg.tracker_repo}/issues/{tracker_issue_number}",
                method="PATCH",
                payload={"state": "closed"},
            )
            return 0
    except Exception:
        pass

    my_login = str(me["login"])
    my_email = str(me.get("email") or f"{my_login}@users.noreply.github.com")

    print(f"[submit] Forking {target_repo} into {my_login}...", flush=True)
    fork_data = contrib_gh.request_json(f"/repos/{target_repo}/forks", method="POST", payload={})
    fork_full_name = str(fork_data["full_name"])
    # Wait briefly for GitHub fork provisioning.
    time.sleep(5)

    branch_name = f"fix/issue-{issue_number}"
    with tempfile.TemporaryDirectory(prefix="oss-submit-") as tmp:
        repo_dir = Path(tmp) / "repo"
        fork_url = f"https://x-access-token:{contrib_token}@github.com/{fork_full_name}.git"
        upstream_url = f"https://github.com/{target_repo}.git"

        subprocess.run(["git", "clone", "--depth=30", upstream_url, str(repo_dir)], check=True)
        subprocess.run(["git", "config", "user.name", my_login], cwd=repo_dir, check=True)
        subprocess.run(["git", "config", "user.email", my_email], cwd=repo_dir, check=True)
        subprocess.run(["git", "checkout", "-b", branch_name], cwd=repo_dir, check=True)

        patch_file = Path(tmp) / "fix.patch"
        patch_file.write_text(diff_text, encoding="utf-8")

        applied = False
        last_err = ""
        for apply_args in (
            ["git", "apply", str(patch_file)],
            ["git", "apply", "--3way", str(patch_file)],
            ["git", "apply", "-C1", "--ignore-whitespace", str(patch_file)],
        ):
            res = subprocess.run(apply_args, cwd=repo_dir, capture_output=True, text=True, check=False)
            if res.returncode == 0:
                applied = True
                break
            last_err = (res.stderr or res.stdout or "").strip()
            subprocess.run(["git", "reset", "--hard", "HEAD"], cwd=repo_dir, check=False)
            subprocess.run(["git", "clean", "-fd"], cwd=repo_dir, check=False)

        if not applied:
            msg = (
                f"Could not apply patch cleanly onto latest `{target_repo}` `{default_branch}` "
                f"(upstream changed since this candidate was generated):\n```text\n{last_err[:1000]}\n```"
            )
            print(f"[submit] ERROR: {msg}", flush=True)
            try:
                tracker_gh.request_json(
                    f"/repos/{cfg.tracker_repo}/issues/{tracker_issue_number}/comments",
                    method="POST",
                    payload={"body": msg},
                )
            except Exception:
                pass
            return 1

        subprocess.run(["git", "add", "-A"], cwd=repo_dir, check=True)
        subprocess.run(["git", "commit", "-m", pr_title], cwd=repo_dir, check=True)
        subprocess.run(["git", "remote", "add", "fork", fork_url], cwd=repo_dir, check=True)
        subprocess.run(["git", "push", "-u", "fork", branch_name, "--force"], cwd=repo_dir, check=True)

    root_cause = str(meta.get("root_cause") or "").strip()
    fix_summary = str(meta.get("fix_summary") or "").strip()
    test_command = str(meta.get("test_command") or "").strip()
    repro_verified = bool(meta.get("repro_verified", False))

    sections = [f"Fixes #{issue_number}"]
    if root_cause:
        sections.append(f"### Root Cause\n{root_cause}")
    if fix_summary:
        sections.append(f"### Changes\n{fix_summary}")
    if test_command:
        tdd_note = " (reproduced failing test before fix, confirmed passing after fix)" if repro_verified else ""
        sections.append(f"### Verification\n- Ran `{test_command}` — passed{tdd_note}.")
    elif not root_cause and not fix_summary:
        sections.append(f"This PR addresses #{issue_number} with a minimal fix and passing test verification.")

    if requires_disclosure:
        sections.append(
            "_Note: This fix was prepared with AI assistance and verified against the repository test suite._"
        )

    pr_body = "\n\n".join(sections)

    pr = contrib_gh.request_json(
        f"/repos/{target_repo}/pulls",
        method="POST",
        payload={
            "title": pr_title,
            "body": pr_body,
            "head": f"{my_login}:{branch_name}",
            "base": default_branch,
        },
    )
    pr_url = str(pr.get("html_url") or "")
    print(f"[submit] Opened PR: {pr_url}", flush=True)

    # Wrap URL in backticks so GitHub does not add a noisy cross-reference backlink on the upstream PR.
    tracker_gh.request_json(
        f"/repos/{cfg.tracker_repo}/issues/{tracker_issue_number}/comments",
        method="POST",
        payload={"body": f"Submitted upstream PR: `{pr_url}`"},
    )
    tracker_gh.request_json(
        f"/repos/{cfg.tracker_repo}/issues/{tracker_issue_number}",
        method="PATCH",
        payload={"state": "closed"},
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="oss-hunter")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("list-free-models", help="List live zero-cost OpenRouter models")

    p_hunt = sub.add_parser("hunt", help="Discover issues, verify fixes, and open candidate reports")
    p_hunt.add_argument("--max-candidates", type=int, default=None)
    p_hunt.add_argument("--dry-run", action="store_true")

    p_submit = sub.add_parser("submit", help="Submit an approved candidate issue as an upstream PR")
    p_submit.add_argument("--issue", type=int, required=True, help="Tracker issue number")

    args = parser.parse_args(argv)
    cfg = HunterConfig.from_env()

    if args.command == "list-free-models":
        return cmd_list_free_models()
    if args.command == "hunt":
        if args.max_candidates is not None:
            os.environ["HUNTER_MAX_CANDIDATES"] = str(args.max_candidates)
            cfg = HunterConfig.from_env()
        return cmd_hunt(cfg, dry_run=args.dry_run)
    if args.command == "submit":
        return cmd_submit(cfg, tracker_issue_number=args.issue)
    return 1


if __name__ == "__main__":
    sys.exit(main())
