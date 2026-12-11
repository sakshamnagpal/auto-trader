# 0002. LangGraph orchestration over a single typed RunState

- Status: Accepted (revisit at M5 if friction appears)
- Date: 2026-12-11
- Deciders: Sak Nagpal

## Context

The daily loop has fan-out (parallel analysts), a strict sequence (propose, review, risk, execute) and must be replayable for audit.

## Options considered

1. LangGraph `StateGraph` with checkpoints: explicit graph, built-in checkpointing and replay.
2. Claude Agent SDK: strong agent loop, less explicit about multi-node state and replay.
3. Plain Python functions: simplest, but replay and parallelism are hand-built.

## Decision

LangGraph, with one Pydantic `RunState` defined in `trader.schemas` before any node is written. Nodes communicate only through it. Individual agents may use the Anthropic SDK directly inside a node.

## Consequences

- Schema changes come first and are reviewed carefully.
- Every run is checkpointed and replayable with cached LLM outputs.
