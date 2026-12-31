"""Configuration for oss-fix-hunter."""

from __future__ import annotations

import os
from dataclasses import dataclass, field


@dataclass(frozen=True)
class HunterConfig:
    """Runtime configuration loaded from environment variables or CLI flags."""

    openrouter_api_key: str = ""
    github_token: str = ""
    tracker_repo: str = ""
    max_candidates_per_run: int = 3
    max_issues_to_scan: int = 20
    max_repair_attempts: int = 2
    min_stars: int = 10
    active_pr_days: int = 30
    languages: tuple[str, ...] = ("Python", "JavaScript", "TypeScript", "Go", "Rust")
    labels: tuple[str, ...] = ("good first issue", "help wanted")
    test_timeout_seconds: int = 180
    model_timeout_seconds: int = 90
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
            else ("Python", "JavaScript", "TypeScript", "Go", "Rust")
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
            max_candidates_per_run=int(os.environ.get("HUNTER_MAX_CANDIDATES", "3")),
            max_issues_to_scan=int(os.environ.get("HUNTER_MAX_SCAN", "20")),
            max_repair_attempts=int(os.environ.get("HUNTER_MAX_REPAIRS", "2")),
            min_stars=int(os.environ.get("HUNTER_MIN_STARS", "10")),
            active_pr_days=int(os.environ.get("HUNTER_ACTIVE_PR_DAYS", "30")),
            languages=languages,
            test_timeout_seconds=int(os.environ.get("HUNTER_TEST_TIMEOUT", "180")),
            model_timeout_seconds=int(os.environ.get("HUNTER_MODEL_TIMEOUT", "90")),
        )
