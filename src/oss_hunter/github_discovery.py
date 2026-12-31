"""GitHub issue discovery and repository contribution-policy checks."""

from __future__ import annotations

import base64
import datetime as dt
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

GITHUB_API = "https://api.github.com"

# Phrases in CONTRIBUTING.md / AGENTS.md indicating the repo explicitly forbids AI-assisted PRs.
AI_BAN_PATTERNS = (
    re.compile(r"\bno\s+ai[\s-]*(generated|assisted)?\s*(prs?|pull\s+requests?|contributions?)\b", re.I),
    re.compile(r"\bdo\s+not\s+submit\s+ai[\s-]*(generated|assisted)?\s*(prs?|pull\s+requests?)\b", re.I),
    re.compile(r"\bai[\s-]*(generated|assisted)\s+(prs?|pull\s+requests?|code)\s+(are\s+)?(not\s+accepted|prohibited|banned|forbidden)\b", re.I),
    re.compile(r"\bstrictly\s+no\s+ai\b", re.I),
)

AI_DISCLOSURE_PATTERNS = (
    re.compile(r"\bdisclose\b.{0,40}\b(ai|llm|copilot|chatgpt|claude)\b", re.I),
    re.compile(r"\b(ai|llm)\b.{0,40}\b(disclos|mention|declar|state)\b", re.I),
)


@dataclass(frozen=True)
class PolicyCheck:
    allows_ai_assisted: bool
    requires_ai_disclosure: bool
    contributing_excerpt: str
    reason: str


@dataclass(frozen=True)
class IssueCandidate:
    repo: str
    number: int
    title: str
    body: str
    url: str
    default_branch: str
    language: str
    stars: int
    recent_merged_prs: int
    policy: PolicyCheck


def analyze_policy_text(text: str) -> PolicyCheck:
    """Inspect CONTRIBUTING.md / AGENTS.md text for AI contribution rules."""
    if not text.strip():
        return PolicyCheck(
            allows_ai_assisted=True,
            requires_ai_disclosure=False,
            contributing_excerpt="",
            reason="No CONTRIBUTING.md found; follow standard clean-PR etiquette.",
        )

    for pat in AI_BAN_PATTERNS:
        m = pat.search(text)
        if m:
            return PolicyCheck(
                allows_ai_assisted=False,
                requires_ai_disclosure=True,
                contributing_excerpt=text[:1500],
                reason=f"Repository policy forbids AI-assisted PRs (matched: '{m.group(0)}').",
            )

    requires_disclosure = any(pat.search(text) for pat in AI_DISCLOSURE_PATTERNS)
    reason = (
        "Repository requests AI assistance disclosure in PR description."
        if requires_disclosure
        else "No AI ban detected in CONTRIBUTING.md."
    )
    return PolicyCheck(
        allows_ai_assisted=True,
        requires_ai_disclosure=requires_disclosure,
        contributing_excerpt=text[:1500],
        reason=reason,
    )


class GitHubClient:
    """Minimal GitHub REST API client using stdlib urllib."""

    def __init__(self, token: str = "", timeout: int = 30) -> None:
        self.token = token
        self.timeout = timeout

    def request_json(
        self,
        path: str,
        method: str = "GET",
        payload: dict[str, Any] | None = None,
    ) -> Any:
        url = path if path.startswith("http") else f"{GITHUB_API}{path}"
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "oss-fix-hunter/0.1",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"

        data = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}

    def get_file_text(self, repo: str, path: str) -> str:
        try:
            data = self.request_json(f"/repos/{repo}/contents/{path}")
            content = data.get("content", "")
            if content and data.get("encoding") == "base64":
                return base64.b64decode(content).decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return ""
            raise
        except Exception:
            return ""
        return ""

    def check_repo_policy(self, repo: str) -> PolicyCheck:
        chunks: list[str] = []
        for candidate_path in (
            "CONTRIBUTING.md",
            ".github/CONTRIBUTING.md",
            "AGENTS.md",
            ".github/PULL_REQUEST_TEMPLATE.md",
        ):
            txt = self.get_file_text(repo, candidate_path)
            if txt:
                chunks.append(f"--- {candidate_path} ---\n{txt[:2500]}")
        return analyze_policy_text("\n\n".join(chunks))

    def count_recent_merged_prs(self, repo: str, days: int = 30) -> int:
        cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)
        try:
            pulls = self.request_json(
                f"/repos/{repo}/pulls?state=closed&sort=updated&direction=desc&per_page=15"
            )
        except Exception:
            return 0
        count = 0
        for pr in pulls:
            merged_at = pr.get("merged_at")
            if not merged_at:
                continue
            try:
                ts = dt.datetime.fromisoformat(merged_at.replace("Z", "+00:00"))
                if ts >= cutoff:
                    count += 1
            except ValueError:
                continue
        return count

    def has_open_linked_pr(self, repo: str, issue_number: int) -> bool:
        """Check if there is already an open PR mentioning this issue number."""
        q = urllib.parse.quote(f"repo:{repo} is:pr is:open {issue_number}")
        try:
            res = self.request_json(f"/search/issues?q={q}&per_page=5")
            return int(res.get("total_count", 0)) > 0
        except Exception:
            return False

    def get_already_tracked_urls(self, tracker_repo: str) -> set[str]:
        """Read existing issues in tracker_repo so we never duplicate work."""
        if not tracker_repo:
            return set()
        urls: set[str] = set()
        try:
            issues = self.request_json(
                f"/repos/{tracker_repo}/issues?state=all&per_page=100"
            )
            url_re = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/issues/\d+")
            for item in issues:
                body = item.get("body") or ""
                urls.update(url_re.findall(body))
        except Exception:
            pass
        return urls

    def discover_candidates(
        self,
        languages: tuple[str, ...],
        labels: tuple[str, ...],
        min_stars: int = 5,
        active_pr_days: int = 30,
        max_scan: int = 20,
        already_tracked: set[str] | None = None,
    ) -> list[IssueCandidate]:
        """Search GitHub for open, unassigned bug issues on actively reviewed repos."""
        tracked = already_tracked or set()
        candidates: list[IssueCandidate] = []
        seen_urls: set[str] = set()
        repo_cache: dict[str, dict[str, Any]] = {}
        policy_cache: dict[str, PolicyCheck] = {}
        merged_cache: dict[str, int] = {}
        stats = {"scanned": 0, "low_stars": 0, "inactive": 0, "has_pr": 0, "policy_skip": 0, "errors": 0}

        search_langs = languages or ("Python", "JavaScript", "TypeScript", "Go", "Rust")
        queries: list[str] = []
        for lang in search_langs:
            for label in labels:
                queries.append(f'is:issue is:open no:assignee label:bug label:"{label}" language:{lang.lower()}')

        for q_raw in queries:
            if len(candidates) >= max_scan:
                break
            q = urllib.parse.quote(q_raw)
            try:
                data = self.request_json(
                    f"/search/issues?q={q}&sort=updated&order=desc&per_page=15"
                )
            except Exception as exc:
                stats["errors"] += 1
                print(f"[discover] Search query failed ({q_raw}): {exc}", flush=True)
                continue

            for item in data.get("items", []):
                if len(candidates) >= max_scan:
                    break
                url = str(item.get("html_url") or "")
                if not url or url in seen_urls or url in tracked:
                    continue
                seen_urls.add(url)
                stats["scanned"] += 1

                repo_url = str(item.get("repository_url") or "")
                if "/repos/" not in repo_url:
                    continue
                repo = repo_url.split("/repos/", 1)[1]

                # Fetch repo metadata once per repo.
                if repo not in repo_cache:
                    try:
                        repo_cache[repo] = self.request_json(f"/repos/{repo}")
                    except Exception:
                        repo_cache[repo] = {}
                meta = repo_cache[repo]
                if not meta or meta.get("archived") or meta.get("disabled") or meta.get("fork"):
                    continue

                stars = int(meta.get("stargazers_count") or 0)
                if stars < min_stars:
                    stats["low_stars"] += 1
                    continue

                lang = str(meta.get("language") or "")
                if languages and lang not in languages:
                    continue

                if repo not in merged_cache:
                    merged_cache[repo] = self.count_recent_merged_prs(repo, days=active_pr_days)
                recent_merged = merged_cache[repo]
                if recent_merged < 1:
                    stats["inactive"] += 1
                    continue

                issue_number = int(item.get("number") or 0)
                if self.has_open_linked_pr(repo, issue_number):
                    stats["has_pr"] += 1
                    continue

                if repo not in policy_cache:
                    policy_cache[repo] = self.check_repo_policy(repo)
                policy = policy_cache[repo]
                if not policy.allows_ai_assisted:
                    stats["policy_skip"] += 1
                    continue

                candidates.append(
                    IssueCandidate(
                        repo=repo,
                        number=issue_number,
                        title=str(item.get("title") or "").strip(),
                        body=str(item.get("body") or "").strip()[:6000],
                        url=url,
                        default_branch=str(meta.get("default_branch") or "main"),
                        language=lang,
                        stars=stars,
                        recent_merged_prs=recent_merged,
                        policy=policy,
                    )
                )

        print(f"[discover] Stats: {stats} -> eligible={len(candidates)}", flush=True)
        return candidates
