"""GitHub multi-track high-impact issue discovery, scoring, and policy checks."""

from __future__ import annotations

import base64
import datetime as dt
import json
import math
import re
import time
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

RELAY_GATE_PATTERNS = (
    re.compile(r"\bhivecommons\b", re.I),
    re.compile(r"\bcontributor\s+relay\b", re.I),
    re.compile(r"\bshared\s+pool\s+of\s+contributors\b", re.I),
)

AI_DISCLOSURE_PATTERNS = (
    re.compile(r"\bdisclose\b.{0,40}\b(ai|llm|copilot|chatgpt|claude)\b", re.I),
    re.compile(r"\b(ai|llm)\b.{0,40}\b(disclos|mention|declar|state)\b", re.I),
)

TRACK_BONUS = {
    "security_perf": 40,
    "heavy_bug": 30,
    "feature": 20,
    "good_first_bug": 10,
}

TRACK_DISPLAY = {
    "security_perf": "Security / Performance",
    "heavy_bug": "Heavy Bug / Regression",
    "feature": "Requested Feature",
    "good_first_bug": "Good First Bug",
}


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
    track: str = "good_first_bug"
    impact_score: float = 0.0
    reactions: int = 0


def compute_impact_score(stars: int, recent_merged_prs: int, track: str, reactions: int = 0) -> float:
    """Rank issues by real-world impact: repo reach, maintainer velocity, severity track, community demand."""
    star_score = math.log10(max(stars, 1) + 1) * 20.0
    velocity_score = min(recent_merged_prs, 15) * 3.0
    track_score = float(TRACK_BONUS.get(track, 10))
    reaction_score = min(reactions, 20) * 1.5
    return round(star_score + velocity_score + track_score + reaction_score, 1)


def build_track_queries(tracks: tuple[str, ...], languages: tuple[str, ...]) -> list[tuple[str, str]]:
    """Return round-robin interleaved (track_name, github_search_query) pairs across tracks and languages."""
    langs = languages or ("Python", "JavaScript", "TypeScript", "Go")
    per_track: list[list[tuple[str, str]]] = []

    for track in tracks:
        bucket: list[tuple[str, str]] = []
        for lang in langs:
            l_tok = f"language:{lang.lower()}"
            base = f"is:issue is:open no:assignee -linked:pr {l_tok}"
            if track == "good_first_bug":
                bucket.append((track, f'{base} label:bug label:"good first issue"'))
                bucket.append((track, f'{base} label:bug label:"help wanted"'))
            elif track == "heavy_bug":
                bucket.append((track, f'{base} label:bug label:confirmed'))
                bucket.append((track, f'{base} label:bug label:regression'))
                bucket.append((track, f'{base} label:bug'))
            elif track == "security_perf":
                bucket.append((track, f'{base} label:security'))
                bucket.append((track, f'{base} label:performance'))
            elif track == "feature":
                bucket.append((track, f'{base} label:enhancement label:"help wanted"'))
        if bucket:
            per_track.append(bucket)

    queries: list[tuple[str, str]] = []
    max_len = max((len(b) for b in per_track), default=0)
    for idx in range(max_len):
        for bucket in per_track:
            if idx < len(bucket):
                queries.append(bucket[idx])
    return queries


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

    for pat in RELAY_GATE_PATTERNS:
        m = pat.search(text)
        if m:
            return PolicyCheck(
                allows_ai_assisted=False,
                requires_ai_disclosure=False,
                contributing_excerpt=text[:1500],
                reason=f"Repository requires external contributor relay (matched: '{m.group(0)}').",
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
            "User-Agent": "oss-fix-hunter/0.2",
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
        tracks: tuple[str, ...] = ("security_perf", "heavy_bug", "feature", "good_first_bug"),
        min_stars: int = 10,
        active_pr_days: int = 30,
        max_scan: int = 24,
        max_per_repo: int = 1,
        already_tracked: set[str] | None = None,
    ) -> list[IssueCandidate]:
        """Search GitHub across high-impact tracks with repo diversity and impact scoring."""
        tracked = already_tracked or set()
        candidates: list[IssueCandidate] = []
        seen_urls: set[str] = set()
        repo_counts: dict[str, int] = {}
        repo_cache: dict[str, dict[str, Any]] = {}
        policy_cache: dict[str, PolicyCheck] = {}
        merged_cache: dict[str, int] = {}
        stats = {
            "scanned": 0,
            "low_stars": 0,
            "inactive": 0,
            "has_pr": 0,
            "policy_skip": 0,
            "repo_cap": 0,
            "errors": 0,
        }

        queries = build_track_queries(tracks, languages)
        for q_idx, (track, q_raw) in enumerate(queries):
            if len(candidates) >= max_scan:
                break
            if q_idx > 0:
                time.sleep(1.5)
            q = urllib.parse.quote(q_raw)
            try:
                data = self.request_json(
                    f"/search/issues?q={q}&sort=updated&order=desc&per_page=10"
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
                author = item.get("user") or {}
                author_login = str(author.get("login") or "").lower()
                if author.get("type") == "Bot" or author_login.endswith("[bot]"):
                    continue
                body_preview = str(item.get("body") or "")
                if any(pat.search(body_preview) for pat in RELAY_GATE_PATTERNS):
                    stats["policy_skip"] += 1
                    continue
                seen_urls.add(url)
                stats["scanned"] += 1

                repo_url = str(item.get("repository_url") or "")
                if "/repos/" not in repo_url:
                    continue
                repo = repo_url.split("/repos/", 1)[1]

                if repo_counts.get(repo, 0) >= max_per_repo:
                    stats["repo_cap"] += 1
                    continue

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

                if repo not in policy_cache:
                    policy_cache[repo] = self.check_repo_policy(repo)
                policy = policy_cache[repo]
                if not policy.allows_ai_assisted:
                    stats["policy_skip"] += 1
                    continue

                reactions = int((item.get("reactions") or {}).get("total_count") or 0)
                score = compute_impact_score(stars, recent_merged, track, reactions)
                repo_counts[repo] = repo_counts.get(repo, 0) + 1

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
                        track=track,
                        impact_score=score,
                        reactions=reactions,
                    )
                )

        candidates.sort(key=lambda c: c.impact_score, reverse=True)
        print(f"[discover] Stats: {stats} -> eligible={len(candidates)}", flush=True)
        return candidates
