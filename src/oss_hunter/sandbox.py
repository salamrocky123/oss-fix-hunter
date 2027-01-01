"""Isolated cloud-runner sandbox for cloning, patching, and running test suites."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class CommandResult:
    command: str
    returncode: int
    stdout: str
    stderr: str

    @property
    def combined_output(self) -> str:
        parts = [p for p in (self.stdout.strip(), self.stderr.strip()) if p]
        return "\n".join(parts)


@dataclass(frozen=True)
class FileEdit:
    path: str
    old_text: str
    new_text: str


class SandboxError(RuntimeError):
    """Raised when sandbox operations fail."""


def _run(cmd: list[str], cwd: Path, timeout: int = 90, env: dict[str, str] | None = None) -> CommandResult:
    proc_env = os.environ.copy()
    if env:
        proc_env.update(env)
    proc_env.setdefault("CI", "true")
    proc_env.setdefault("GIT_TERMINAL_PROMPT", "0")
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd),
        env=proc_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
        return CommandResult(
            command=" ".join(cmd),
            returncode=proc.returncode,
            stdout=(stdout or "")[-12000:],
            stderr=(stderr or "")[-12000:],
        )
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        stdout, stderr = proc.communicate()
        return CommandResult(
            command=" ".join(cmd),
            returncode=124,
            stdout=(stdout or "")[-6000:],
            stderr=((stderr or "") + f"\nTimed out after {timeout}s")[-6000:],
        )


def detect_test_command(repo_dir: Path) -> tuple[list[str], list[list[str]]]:
    """Return (test_cmd, setup_cmds) for common open-source ecosystems."""
    if (repo_dir / "go.mod").exists():
        return (["go", "test", "./..."], [])

    if (repo_dir / "Cargo.toml").exists():
        return (["cargo", "test", "--quiet"], [])

    pkg_json = repo_dir / "package.json"
    if pkg_json.exists():
        try:
            data = json.loads(pkg_json.read_text(encoding="utf-8", errors="replace"))
            scripts = data.get("scripts") or {}
            test_script = str(scripts.get("test") or "")
            if test_script and "no test specified" not in test_script.lower():
                install = ["npm", "ci", "--ignore-scripts"] if (repo_dir / "package-lock.json").exists() else ["npm", "install", "--ignore-scripts"]
                return (["npm", "test", "--", "--watchAll=false"] if "react-scripts" in test_script else ["npm", "test"], [install])
        except Exception:
            pass

    if (repo_dir / "pyproject.toml").exists() or (repo_dir / "pytest.ini").exists() or (repo_dir / "setup.py").exists():
        venv_dir = repo_dir / ".hunter-venv"
        venv_python = str(venv_dir / "bin" / "python")
        setup_cmds = [
            ["python3", "-m", "venv", str(venv_dir)],
            [venv_python, "-m", "pip", "install", "-q", "--upgrade", "pip", "pytest"],
            [venv_python, "-m", "pip", "install", "-q", "-e", ".[dev,test]"],
            [venv_python, "-m", "pip", "install", "-q", "-e", ".[test]"],
            [venv_python, "-m", "pip", "install", "-q", "-e", ".[dev]"],
            [venv_python, "-m", "pip", "install", "-q", "-e", "."],
        ]
        return ([venv_python, "-m", "pytest", "-q"], setup_cmds)

    if (repo_dir / "requirements.txt").exists():
        venv_dir = repo_dir / ".hunter-venv"
        venv_python = str(venv_dir / "bin" / "python")
        setup_cmds = [
            ["python3", "-m", "venv", str(venv_dir)],
            [venv_python, "-m", "pip", "install", "-q", "pytest", "-r", "requirements.txt"],
        ]
        return ([venv_python, "-m", "pytest", "-q"], setup_cmds)

    return ([], [])


def _replace_whitespace_tolerant(original: str, old_text: str, new_text: str) -> str | None:
    """Fallback matcher: finds a unique contiguous line block matching stripped lines."""
    old_lines = [ln.strip() for ln in old_text.splitlines()]
    # Strip leading/trailing blank lines from needle for robustness.
    while old_lines and not old_lines[0]:
        old_lines.pop(0)
    while old_lines and not old_lines[-1]:
        old_lines.pop()
    if not old_lines:
        return None

    orig_lines = original.splitlines(keepends=True)
    stripped_orig = [ln.strip() for ln in orig_lines]
    n = len(old_lines)
    matches: list[int] = []
    for i in range(len(orig_lines) - n + 1):
        if stripped_orig[i : i + n] == old_lines:
            matches.append(i)
            if len(matches) > 1:
                return None

    if len(matches) != 1:
        return None

    start = matches[0]
    replacement = new_text
    if orig_lines[start + n - 1].endswith("\n") and not replacement.endswith("\n"):
        replacement += "\n"
    return "".join(orig_lines[:start]) + replacement + "".join(orig_lines[start + n :])


def apply_edits(repo_dir: Path, edits: list[FileEdit]) -> list[str]:
    """Apply targeted file edits inside repo_dir. Returns list of modified relative paths."""
    root = repo_dir.resolve()
    changed: list[str] = []

    for edit in edits:
        rel = edit.path.strip().lstrip("/")
        if not rel or ".." in Path(rel).parts:
            raise SandboxError(f"Unsafe path rejected: {edit.path!r}")
        target = (root / rel).resolve()
        try:
            target.relative_to(root)
        except ValueError as exc:
            raise SandboxError(f"Path escapes repository root: {edit.path!r}") from exc

        if not edit.old_text and not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(edit.new_text, encoding="utf-8")
            changed.append(rel)
            continue

        if not target.exists():
            raise SandboxError(f"Target file does not exist: {rel}")

        if not edit.old_text:
            raise SandboxError(
                f"old_text cannot be empty when editing existing file {rel}; provide the exact snippet to replace"
            )

        original = target.read_text(encoding="utf-8", errors="replace")
        count = original.count(edit.old_text)
        if count == 1:
            updated = original.replace(edit.old_text, edit.new_text, 1)
        elif count == 0:
            fallback = _replace_whitespace_tolerant(original, edit.old_text, edit.new_text)
            if fallback is None:
                raise SandboxError(f"Could not find old_text snippet in {rel}")
            updated = fallback
        else:
            raise SandboxError(f"old_text matched {count} times in {rel}; must be unique")

        target.write_text(updated, encoding="utf-8")
        changed.append(rel)

    return changed


class RepoSandbox:
    """Context manager for a shallow-cloned temporary repository in the cloud runner."""

    def __init__(self, repo: str, timeout: int = 90) -> None:
        self.repo = repo
        self.timeout = timeout
        self._tmpdir: tempfile.TemporaryDirectory[str] | None = None
        self.repo_dir: Path | None = None
        self.test_cmd: list[str] = []

    def __enter__(self) -> RepoSandbox:
        self._tmpdir = tempfile.TemporaryDirectory(prefix="oss-hunter-")
        target = Path(self._tmpdir.name) / "repo"
        clone_url = f"https://github.com/{self.repo}.git"
        res = _run(
            ["git", "clone", "--depth=1", clone_url, str(target)],
            cwd=Path(self._tmpdir.name),
            timeout=self.timeout,
        )
        if res.returncode != 0:
            raise SandboxError(f"Failed to clone {self.repo}: {res.combined_output[:500]}")
        self.repo_dir = target
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._tmpdir is not None:
            tmp_path = self._tmpdir.name
            try:
                self._tmpdir.cleanup()
            except OSError:
                shutil.rmtree(tmp_path, ignore_errors=True)
            self._tmpdir = None

    def setup_and_baseline_test(self) -> CommandResult | None:
        assert self.repo_dir is not None
        test_cmd, setup_cmds = detect_test_command(self.repo_dir)
        if not test_cmd:
            return None
        self.test_cmd = test_cmd

        editable_installed = False
        for scmd in setup_cmds:
            joined = " ".join(scmd)
            if "pip install -q -e " in joined:
                if editable_installed:
                    continue
                res = _run(scmd, cwd=self.repo_dir, timeout=self.timeout)
                if res.returncode == 0:
                    editable_installed = True
                continue
            res = _run(scmd, cwd=self.repo_dir, timeout=self.timeout)
            if res.returncode != 0:
                return res

        return _run(self.test_cmd, cwd=self.repo_dir, timeout=self.timeout)

    def run_tests(self) -> CommandResult:
        assert self.repo_dir is not None
        if not self.test_cmd:
            raise SandboxError("No test command detected for repository.")
        return _run(self.test_cmd, cwd=self.repo_dir, timeout=self.timeout)

    def reset_changes(self) -> None:
        assert self.repo_dir is not None
        _run(["git", "checkout", "--", "."], cwd=self.repo_dir, timeout=30)
        _run(["git", "clean", "-fd", "-e", ".hunter-venv", "-e", "node_modules"], cwd=self.repo_dir, timeout=30)

    def git_diff(self) -> str:
        assert self.repo_dir is not None
        # Stage untracked test files with intent-to-add so git diff includes them cleanly.
        _run(["git", "add", "-N", "."], cwd=self.repo_dir, timeout=30)
        res = _run(
            ["git", "diff", "--", ".", ":!.hunter-venv", ":!node_modules"],
            cwd=self.repo_dir,
            timeout=30,
        )
        return res.stdout

    def list_files(self, limit: int = 300) -> list[str]:
        assert self.repo_dir is not None
        res = _run(["git", "ls-files"], cwd=self.repo_dir, timeout=30)
        return [line.strip() for line in res.stdout.splitlines() if line.strip()][:limit]

    def grep_repo(self, query: str, limit: int = 30) -> list[str]:
        """Search tracked text files using fixed-string git grep."""
        assert self.repo_dir is not None
        cleaned = query.strip()
        if not cleaned or len(cleaned) < 2:
            return []
        res = _run(
            ["git", "grep", "-n", "-I", "-F", "--max-count=5", cleaned],
            cwd=self.repo_dir,
            timeout=15,
        )
        if res.returncode not in (0, 1):
            return []
        lines = [line.strip()[:220] for line in res.stdout.splitlines() if line.strip()]
        return lines[:limit]
