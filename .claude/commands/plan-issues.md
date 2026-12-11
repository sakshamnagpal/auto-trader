---
description: Turn an approved tasks.md into GitHub issues
argument-hint: <path to tasks.md>
---

Create GitHub issues from: $ARGUMENTS

1. Confirm the spec's status is Approved. If not, stop and say so.
2. Run `gh issue list --state all --limit 200` and skip tasks that already have an issue with the same title.
3. For each task, create an issue with `gh issue create` using the Agent task template structure: context, linked spec section, acceptance criteria as checkboxes, dependencies as issue links.
4. Labels: `agent-ready` unless the task needs an account, credential or decision (`needs-human`). Add `human-review` if it touches `src/trader/risk/`, `src/trader/execution/`, `config/limits.yaml` or `.github/`. Add one `area:*` and one `type:*` label.
5. Assign the milestone named in the spec.
6. Print a table of created issues: number, title, labels, dependencies.
