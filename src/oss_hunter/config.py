"""Configuration for oss-fix-hunter v2."""

from __future__ import annotations

import os
from dataclasses import dataclass, field

DEFAULT_TRACKS = ("security_perf", "heavy_bug", "feature", "good_first_bug")
DEFAULT_LANGUAGES = ("Python", "JavaScript", "TypeScript", "Go", "Rust")


@dataclass(frozen=True)
class HunterConfig:
    """Runtime configuration loaded from environment variables or CLI flags."""

    openrouter_api_key: str = ""
    github_token: str = ""
    tracker_repo: str = ""
    max_candidates_per_run: int = 2
    max_issues_to_scan: int = 24
    max_per_repo: int = 1
    max_repair_attempts: int = 2
    min_stars: int = 10
    active_pr_days: int = 30
    languages: tuple[str, ...] = DEFAULT_LANGUAGES
    tracks: tuple[str, ...] = DEFAULT_TRACKS
    test_timeout_seconds: int = 90
    model_timeout_seconds: int = 90
    max_run_seconds: int = 2100
    preferred_model_keywords: tuple[str, ...] = field(
        default_factory=lambda: (
            "coder",
            "deepseek",
            "qwen",
            "glm",
            "intellect",
            "nemotron",
            "gemma",
            "llama",
            "mistral",
        )
    )

    @classmethod
    def from_env(cls) -> HunterConfig:
        langs_raw = os.environ.get("HUNTER_LANGUAGES", "")
        languages = (
            tuple(x.strip() for x in langs_raw.split(",") if x.strip())
            if langs_raw.strip()
            else DEFAULT_LANGUAGES
        )
        tracks_raw = os.environ.get("HUNTER_TRACKS", "")
        tracks = (
            tuple(x.strip() for x in tracks_raw.split(",") if x.strip())
            if tracks_raw.strip()
            else DEFAULT_TRACKS
        )
        return cls(
            openrouter_api_key=os.environ.get("OPENROUTER_API_KEY", "").strip(),
            github_token=(
                os.environ.get("GH_CONTRIB_TOKEN")
                or os.environ.get("GITHUB_TOKEN")
                or os.environ.get("GH_TOKEN")
                or ""
            ).strip(),
            tracker_repo=os.environ.get(
                "HUNTER_TRACKER_REPO",
                os.environ.get("GITHUB_REPOSITORY", ""),
            ).strip(),
            max_candidates_per_run=int(os.environ.get("HUNTER_MAX_CANDIDATES", "2")),
            max_issues_to_scan=int(os.environ.get("HUNTER_MAX_SCAN", "24")),
            max_per_repo=int(os.environ.get("HUNTER_MAX_PER_REPO", "1")),
            max_repair_attempts=int(os.environ.get("HUNTER_MAX_REPAIRS", "2")),
            min_stars=int(os.environ.get("HUNTER_MIN_STARS", "10")),
            active_pr_days=int(os.environ.get("HUNTER_ACTIVE_PR_DAYS", "30")),
            languages=languages,
            tracks=tracks,
            test_timeout_seconds=int(os.environ.get("HUNTER_TEST_TIMEOUT", "90")),
            model_timeout_seconds=int(os.environ.get("HUNTER_MODEL_TIMEOUT", "90")),
            max_run_seconds=int(os.environ.get("HUNTER_MAX_RUN_SECONDS", "2100")),
        )
