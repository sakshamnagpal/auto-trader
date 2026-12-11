---
description: Draft a feature spec (requirements, design, tasks) under specs/features/<name>
argument-hint: <feature-name> <one-line description>
---

Create a feature spec for: $ARGUMENTS

1. Read `CLAUDE.md`, `specs/00-product/requirements.md`, `specs/01-architecture/design.md` and any ADRs that apply.
2. Create `specs/features/<feature-name>/` from `specs/features/_template/`.
3. Write `requirements.md` first: user stories and EARS acceptance criteria that reference product requirement ids. Stop and show it to me for approval.
4. After approval, write `design.md`: modules, contract changes in `trader.schemas`, data flow, failure modes, test strategy.
5. After approval, write `tasks.md`: ordered, issue-sized tasks (one PR each), each with dependencies and checkbox acceptance criteria.
6. Do not write implementation code in this command. List open questions at the end of each file rather than guessing.
