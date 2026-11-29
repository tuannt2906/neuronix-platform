# ADR-0001: Record architecture decisions

**Status:** Accepted · **Date:** 2026-11-29

## Context
Spec §11.17 requires significant decisions to be recorded. The project will be developed over several phases and possibly by different people or agents.

## Decision
- Every significant decision gets an ADR in `docs/adr/NNNN-kebab-title.md`, with the sections **Context**, **Decision**, **Consequences** and **Alternatives considered**.
- ADRs are immutable once Accepted. To change a decision, write a new ADR that supersedes the old one.
- A change counts as "significant" when it alters a module boundary, adds or removes an infrastructure dependency, changes a public API or data contract, or changes the security posture.

## Consequences
Reviews can point to a specific ADR. A PR that changes a boundary must include an ADR.

## Alternatives considered
Only a design doc, with no ADRs. Rejected, because the decision history gets lost when docs are edited in place.
