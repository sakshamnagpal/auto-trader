# Feature specs

One folder per feature, created with `/spec <feature-name>` in Claude Code. Copy `_template/` if creating by hand.

Each feature has three files, written in this order and approved before code:

1. `requirements.md`: user stories and EARS acceptance criteria, referencing ids in `specs/00-product/requirements.md`.
2. `design.md`: modules, contracts, data flow, error handling, test strategy.
3. `tasks.md`: ordered, issue-sized tasks with acceptance criteria. `/plan-issues` turns these into GitHub issues.
