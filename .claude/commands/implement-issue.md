---
description: Implement a GitHub issue end to end and open a PR
argument-hint: <issue number>
---

Implement issue #$ARGUMENTS.

1. `gh issue view $ARGUMENTS`. Read the linked spec sections and `CLAUDE.md` rules again.
2. Check dependencies are closed. If not, stop and comment on the issue.
3. If anything is ambiguous, comment a specific question on the issue and stop. Do not invent requirements.
4. Create a branch `feat/$ARGUMENTS-<slug>` (or `fix/`, `chore/`).
5. Write failing tests for each acceptance criterion, then implement until they pass.
6. Run: `uv run ruff check .`, `uv run ruff format --check .`, `uv run mypy src`, `uv run pytest -q`, `uv run lint-imports`. Fix everything.
7. Commit with a conventional message referencing the issue.
8. Open a PR with `gh pr create` using `.github/pull_request_template.md`. Include `Closes #$ARGUMENTS`, tick each acceptance criterion, and list anything not done.
9. If you touched a protected path, say so on the first line of the PR body.
