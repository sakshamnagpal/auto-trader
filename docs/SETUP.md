# Setup: from zip to first agent-authored PR

## 1. Create and push the repo

Create an **empty private** repository on GitHub (no README, licence or .gitignore), then from the unzipped folder:

```bash
git remote add origin git@github.com:<you>/auto-trader.git
git push -u origin main
```

## 2. Repository settings (issue M0-2)

1. Settings > Branches > add a rule for `main`: require a pull request, 1 approval, review from Code Owners, status check `CI / checks`, block force pushes.
2. Install the Claude GitHub App on the repo. In Claude Code you can run `/install-github-app`, which also sets the secret.
3. Settings > Secrets and variables > Actions: add `ANTHROPIC_API_KEY`. Set a monthly spend limit in the Anthropic console.

## 3. Seed labels, milestones and issues

Requires the GitHub CLI (`gh auth login`).

```bash
uv sync --all-extras
uv run python scripts/bootstrap_github.py --dry-run   # preview
uv run python scripts/bootstrap_github.py
git add .github/CODEOWNERS && git commit -m "chore: set code owner" && git push
```

The script fills in your username in `CODEOWNERS`. Because `main` is protected, push that change through a PR if the push is refused.

## 4. Human decisions first

Close the `needs-human` issues in M0: approve the specs (M0-1), finish repo settings (M0-2) and choose data sources (M0-3).

## 5. Start the agents

- **Locally:** open Claude Code in the repo and run `/implement-issue <number>` on the first `agent-ready` issue (M0-5 has no dependencies).
- **On GitHub:** comment `@claude implement this issue following CLAUDE.md` on the issue. The Claude workflow opens a PR.
- Review PRs with `/review-pr <number>`, then merge yourself.

## 6. New features

`/spec <feature-name> <description>` drafts requirements, design and tasks for approval. `/plan-issues specs/features/<name>/tasks.md` turns approved tasks into issues.
