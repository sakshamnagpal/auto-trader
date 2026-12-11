# 0001. The LLM proposes; deterministic code disposes

- Status: Accepted
- Date: 2026-12-11
- Deciders: Sak Nagpal

## Context

LLM agents are useful for reading unstructured text and weighing signals, but they hallucinate, are non-deterministic and can be steered by injected text. This system can place orders.

## Options considered

1. Agent calls the broker directly with guardrails in the prompt: simple, but unsafe and untestable.
2. Agent proposes structured orders; a deterministic risk engine is the only path to the broker: more code, but testable and auditable.

## Decision

Option 2. Agents emit `OrderProposal` objects only. `trader.risk` evaluates every proposal against hard limits. `trader.execution` refuses any order without an approved verdict. `risk` and `execution` may not import LLM code; import-linter enforces this in CI. Risk and execution paths require human review via CODEOWNERS.

## Consequences

- Zero-bypass becomes a measurable, testable property.
- Agents cannot be given broker credentials or a placement tool.
- Limit changes are human decisions recorded in git history.
