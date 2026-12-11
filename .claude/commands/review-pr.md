---
description: Review a PR against its issue, the specs and CLAUDE.md
argument-hint: <pr number>
---

Review PR #$ARGUMENTS.

1. `gh pr view $ARGUMENTS` and `gh pr diff $ARGUMENTS`. Open the linked issue and spec sections.
2. Check, in this order:
   - Any breach of the non-negotiable rules in `CLAUDE.md` section 2 (blocking)
   - Acceptance criteria actually met, each one, with tests that would fail without the change
   - Look-ahead risk in any data access
   - Money handled as `Decimal` in risk, portfolio and execution
   - Secrets, logging of sensitive values
   - Scope creep beyond the issue
3. Post one review comment with `gh pr comment`: a verdict (approve, changes requested, blocking) and numbered findings with file and line. Do not merge.
