# SENTINEL Documentation

This folder holds the **specifications**: what each part of the system is and
why. It does not hold a backlog, a plan or work-in-progress notes.

**Work is tracked in GitHub Issues as epics with sub-issues.** Start at
[#165 — SENTINEL v2 delivery roadmap (Phases 0–18)](https://github.com/Xore/SENTINEL/issues/165).
Each phase epic carries the goal, the ordered steps, the exit gate and the
current implementation status; each task issue under it carries the scope and
acceptance evidence. The master epic also holds the non-negotiable rules,
coding patterns, required test matrix and definition of done.

## Start here

| Need | Where |
|---|---|
| Something to work on | [Epic #165](https://github.com/Xore/SENTINEL/issues/165) and its sub-issues |
| Target system design | [Extended architecture](architecture/ARCHITECTURE-V2-EXTENDED.md) |
| Binding decisions | [ADRs](architecture/decisions/README.md) |
| API, metrics, events, enrollment, evidence rules | [Contracts](contracts/README.md) |
| Collector design | [Collector v2 refactor](collector/COLLECTOR-V2-REFACTOR.md) |
| Installation | [Setup guide](guides/00-setup.md) |
| Testing on Windows, CI and lab hosts | [Testing and installation](guides/08-testing-and-installation.md) |

## Directory map

| Directory | Contents |
|---|---|
| [`architecture/`](architecture/) | Architecture, deployment design, fleet monitoring and accepted ADRs |
| [`collector/`](collector/) | Collector design spec |
| [`contracts/`](contracts/) | Normative external and internal contracts |
| [`guides/`](guides/) | Setup, operations, testing and research guides |
| [`theory/`](theory/) | Research inputs behind features that are not yet built |
| [`ml/`](ml/) | ML baseline-learning design |

## Authority

1. `architecture/ARCHITECTURE-V2-EXTENDED.md` defines the target system.
2. Accepted ADRs and `contracts/` define binding implementation decisions.
3. `theory/` informs future work but does not override the above.
4. When a document and an open issue disagree about what is still to be built,
   the issue wins. Spec changes land in the same pull request as the code that
   needs them; a finished task is closed on GitHub, not archived here.
