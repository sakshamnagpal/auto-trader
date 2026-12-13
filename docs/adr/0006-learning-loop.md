# 0006. A learning loop that proposes and tests, but never promotes on its own

- Status: Accepted (owner decision, 2026-12-13)
- Date: 2026-12-13
- Deciders: Sak Nagpal

## Context

The owner wants a self-learning agent that keeps learning from trades and outcomes and works out new patterns as they emerge. Three facts shape how to do that safely:

1. **Small samples.** The portfolio holds about 12 names and makes a few hundred trades a year. Most patterns found in its own trades will be noise.
2. **Many tests.** An agent that keeps testing ideas will find false positives at a predictable rate unless every test is counted.
3. **Contamination.** An LLM may already know which historical patterns worked, so its ideas look good on old data for the wrong reason.

ADR 0001 (deterministic code disposes) and ADR 0005 (numbers come from formulas) also apply. A learning agent that edits live behaviour would bypass both.

## Options considered

1. **Online self-modifying agent.** It updates its own prompts, weights or rules after each outcome. Most "agentic", but it is unreproducible, overfits quickly and breaks the guardrails.
2. **Automatic promotion behind a statistical gate.** Hypotheses that pass go live without a human. Faster, but a gate tuned on small samples will let noise through, and the system would change its own strategy without review.
3. **Propose, test, human promotes.** The agent generates structured hypotheses and lessons, deterministic code tests them with trial counting and contamination checks, and passing ideas become GitHub issues for a human to merge. Feature weights keep refitting automatically through the already-approved quarterly method.

## Decision

Option 3. The design is in section 13 of the design spec, and the requirements are FR-LRN-1 to 10:

- The Research Analyst runs weekly, outside the trading run.
- It learns from counterfactual outcomes for every candidate and universe ticker, not just executed trades.
- It expresses ideas in a bounded grammar, never as code.
- Every test is logged and counted in the deflated Sharpe ratio.
- Results on pre-cutoff data are marked contaminated.
- Promotion happens through a human-merged change.

## Consequences

- The system improves over time without any path from an LLM to live behaviour that skips review.
- Promotions are slow by design: a contaminated hypothesis needs post-cutoff evidence, which usually means months of forward data.
- New work, probably in M5 and M6: outcome labelling, the learning report, the grammar and compiler, the evaluator, the Research Analyst agent and its evals, and a `learning` issue label.
- The learning loop's precision can be measured: of the hypotheses promoted, how many keep a positive IC in forward data.
