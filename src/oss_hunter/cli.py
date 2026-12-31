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

    verified_count = 0
    for issue in candidates:
        if verified_count >= cfg.max_candidates_per_run:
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
            print(f"[hunt] Skipped {issue.repo}#{issue.number} due to error: {exc}")
            continue

        if fix is None:
            print(f"[hunt] Could not verify a passing fix for {issue.repo}#{issue.number}.")
            continue

        verified_count += 1
        print(f"[hunt] VERIFIED fix for {issue.repo}#{issue.number} via {fix.model_used}!")

        if dry_run or not cfg.tracker_repo:
            print(f"[hunt] Dry-run PR title: {fix.pr_title}")
            continue

        report_url = publish_candidate_issue(gh, cfg.tracker_repo, fix)
        print(f"[hunt] Published review candidate: {report_url}")

    print(f"[hunt] Completed. Verified candidates this run: {verified_count}")
    return 0


def cmd_submit(cfg: HunterConfig, tracker_issue_number: int) -> int:
    """Submit a human-approved candidate issue as an upstream PR, 100% in the cloud."""
    if not cfg.github_token:
        raise RuntimeError("GH_CONTRIB_TOKEN / GITHUB_TOKEN is required to submit PRs.")
    if not cfg.tracker_repo:
        raise RuntimeError("HUNTER_TRACKER_REPO / GITHUB_REPOSITORY is required.")

    gh = GitHubClient(token=cfg.github_token)
    issue_data = gh.request_json(f"/repos/{cfg.tracker_repo}/issues/{tracker_issue_number}")
    meta, diff_text = parse_candidate_issue_body(str(issue_data.get("body") or ""))

    target_repo = str(meta["target_repo"])
    issue_number = int(meta["issue_number"])
    default_branch = str(meta.get("default_branch") or "main")
    pr_title = str(meta.get("pr_title") or f"fix: resolve #{issue_number}")
    requires_disclosure = bool(meta.get("requires_ai_disclosure", False))

    me = gh.request_json("/user")
    my_login = str(me["login"])
    my_email = str(me.get("email") or f"{my_login}@users.noreply.github.com")

    print(f"[submit] Forking {target_repo} into {my_login}...")
    fork_data = gh.request_json(f"/repos/{target_repo}/forks", method="POST", payload={})
    fork_full_name = str(fork_data["full_name"])
    # Wait briefly for GitHub fork provisioning.
    time.sleep(5)

    branch_name = f"fix/issue-{issue_number}"
    with tempfile.TemporaryDirectory(prefix="oss-submit-") as tmp:
        repo_dir = Path(tmp) / "repo"
        fork_url = f"https://x-access-token:{cfg.github_token}@github.com/{fork_full_name}.git"
        upstream_url = f"https://github.com/{target_repo}.git"

        subprocess.run(["git", "clone", "--depth=1", upstream_url, str(repo_dir)], check=True)
        subprocess.run(["git", "config", "user.name", my_login], cwd=repo_dir, check=True)
        subprocess.run(["git", "config", "user.email", my_email], cwd=repo_dir, check=True)
        subprocess.run(["git", "checkout", "-b", branch_name], cwd=repo_dir, check=True)

        patch_file = Path(tmp) / "fix.patch"
        patch_file.write_text(diff_text, encoding="utf-8")
        subprocess.run(["git", "apply", "--check", str(patch_file)], cwd=repo_dir, check=True)
        subprocess.run(["git", "apply", str(patch_file)], cwd=repo_dir, check=True)

        subprocess.run(["git", "add", "-A"], cwd=repo_dir, check=True)
        subprocess.run(["git", "commit", "-m", pr_title], cwd=repo_dir, check=True)
        subprocess.run(["git", "remote", "add", "fork", fork_url], cwd=repo_dir, check=True)
        subprocess.run(["git", "push", "-u", "fork", branch_name, "--force"], cwd=repo_dir, check=True)

    disclosure_line = (
        "\n\n_Note: This fix was prepared with AI assistance and verified locally against the repository test suite._"
        if requires_disclosure
        else ""
    )
    pr_body = (
        f"Fixes #{issue_number}\n\n"
        f"This PR addresses #{issue_number} with a minimal fix and passing test verification.{disclosure_line}"
    )

    pr = gh.request_json(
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
    print(f"[submit] Opened PR: {pr_url}")

    gh.request_json(
        f"/repos/{cfg.tracker_repo}/issues/{tracker_issue_number}/comments",
        method="POST",
        payload={"body": f"Submitted upstream PR: {pr_url}"},
    )
    gh.request_json(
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
