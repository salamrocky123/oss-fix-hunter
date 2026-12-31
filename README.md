# OSS Fix Hunter (100% Cloud via GitHub Actions)

Cloud-native open-source bug-fix hunter and test verifier powered by **OpenRouter `:free` models**. Everything runs inside GitHub Actions cloud runners — **nothing is ever cloned on your local machine**.

## How It Works

1. **Scheduled Cloud Hunt (`hunt.yml`):** Runs every 2 hours in GitHub Actions (up to ~24 verified candidates/day).
2. **Active Repo & Policy Filtering:** Finds open, unassigned `bug` + `good first issue` / `help wanted` issues on actively reviewed repos (recent merged PRs, no linked open PR) and checks `CONTRIBUTING.md` to respect repository rules.
3. **OpenRouter Free Model Rotation:** Dynamically fetches live zero-cost (`:free`) models from OpenRouter and automatically falls back on rate limits (`429`).
4. **Strict Cloud Verification:** Clones into an ephemeral GitHub Actions temp directory, verifies baseline tests pass, applies a minimal fix + test, and keeps **only** patches where tests pass with real evidence.
5. **Human-in-the-Loop Cloud Submission (`submit-pr.yml`):** Verified fixes appear as Issues in this repository with full `git diff` and test logs. Review any candidate in the GitHub web/mobile UI and add the **`approved`** label — GitHub Actions forks the repo, applies the patch, and opens the PR 100% in the cloud.

## Cloud Setup (2 Minutes, Zero Local Cloning)

In this repository on GitHub, go to **Settings → Secrets and variables → Actions → New repository secret** and add:

1. `OPENROUTER_API_KEY` — Your OpenRouter API key.
2. `GH_CONTRIB_TOKEN` — A GitHub Personal Access Token (classic `public_repo` scope, needed only when you label a candidate `approved` to fork & open PRs on upstream repos).

Then open the **Actions** tab → **Cloud OSS Fix Hunter** → click **Run workflow** to trigger your first cloud run immediately (and it will keep running automatically every 2 hours).
