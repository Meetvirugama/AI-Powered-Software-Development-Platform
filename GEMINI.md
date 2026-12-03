# Engineering & Verification Workflow

## 1. Deep Context & Architecture First
- Before building or changing UI, read `DESIGN.md` and `PRODUCT.md`.
- Trace the full end-to-end call chain across layers (UI, API, services, data/migrations, workers) before editing; never patch symptoms in isolation.
- Prefer clean, cohesive modules and shared abstractions over duplicated logic or special-case workarounds.
- When resolving merge conflicts or reviewing incoming branches/PRs, inspect the logic critically: keep genuinely stronger implementations, discard half-finished or broken code, and verify full integration afterward.

## 2. Plan-First & TDD for Significant Changes
- For multi-step or architectural changes, explore existing code first, propose a dependency-ordered, segmented plan with TDD steps (and better architectural alternatives if applicable), and align before coding.
- Keep models, schemas, and migrations in strict sync with a clean, single migration history.

## 3. Dual Verification (Runtime + Static)
Never rely on unit tests alone. Before claiming work is complete:
- **Static verification**: Run the project's syntax, type, lint, security, and schema/migration checks and inspect the diff statically for edge cases.
- **Runtime verification**: Write targeted regression tests for the change, then run the full test suites (unit, integration, E2E, and frontend builds/tests where affected).

## 4. Iterative Independent Audit & CI Parity
- After fixing or implementing, do 2–3 independent passes over connected code to catch logic bugs, contract mismatches, concurrency/resource issues, and security/isolation gaps.
- Check the repository's CI workflow definitions and ensure every CI gate passes locally before making clean, logical commits.
