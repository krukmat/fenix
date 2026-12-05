# Fenix + Mermaid2SF + VEL

[← Back to README](../README.md)

## The idea

Fenix remains in charge of execution. It can use two external specialists:

- **[Mermaid2SF](https://github.com/krukmat/Mermaid2SF)** — bidirectional Salesforce Flow ↔ Mermaid tooling built around FlowIR and Salesforce-aware validation.
- **[Verifiable Event Ledger (VEL)](https://github.com/krukmat/verifiable-event-ledger)** — proof-of-concept ledger for audit evidence that can be independently verified rather than simply trusted because it is stored.

They are independent.

Mermaid2SF and VEL are internal projects, but Fenix is not limited to internal tools. The same
execution rules also apply when Fenix calls external APIs, services or platforms: Fenix keeps control
of permissions, execution identity, retries and failure handling.

```mermaid
flowchart LR
    A[Agent] --> B[Blackboard]
    B --> F[Fenix]
    F --> M[Mermaid2SF]
    M --> R[Flow result]
    R --> B

    F -. if evidence is needed .-> E[Evidence layer]
    E --> V[VEL]
```

## Salesforce Flow path

Mermaid2SF owns the translation layer; Fenix does not duplicate it.

```mermaid
flowchart LR
    SF[Salesforce Flow XML] <--> IR[FlowIR]
    IR <--> MM[Mermaid]
```

This supports both directions:

```text
Salesforce Flow → Mermaid
Mermaid         → Salesforce Flow
```

## Responsibilities

| Component | Responsibility |
|---|---|
| **Fenix** | coordination, governance, approvals, execution and operational audit |
| **Blackboard** | shared multi-agent work area |
| **ToolRegistry** | governed business-capability execution |
| **Mermaid2SF** | Salesforce Flow / FlowIR semantics |
| **Evidence Runtime / Outbox** | durable evidence delivery and recovery |
| **VEL** | cryptographic evidence and verification |

VEL is **not** a ToolRegistry tool. Agents do not call VEL directly.

VEL verifies integrity of recorded evidence; it does not prove that the business decision itself was correct.

## Optionality

| Mermaid2SF | VEL | Result |
|---|---|---|
| yes | no | Salesforce Flow work without cryptographic evidence |
| yes | yes | Salesforce Flow work plus evidence |
| no | yes | another governed Fenix action with evidence |
| no | no | ordinary governed Fenix execution |

## Failure behavior

```mermaid
flowchart TD
    A[Business action completed] --> B{Evidence needed?}
    B -->|no| C[Done]
    B -->|yes| D{VEL available?}
    D -->|yes| E[Record + verify]
    D -->|no| F[Keep business result]
    F --> G[Retry evidence later]
    G --> E
```

The central rule is: **evidence recovery never repeats the completed business action.**

| Situation | Behavior |
|---|---|
| Mermaid2SF temporarily fails | bounded retry with the same execution ID |
| Mermaid2SF keeps failing | explicit failure; no invented result |
| VEL unavailable | preserve business result; evidence unresolved |
| verification fails | preserve business result; never claim verified |
| Fenix restarts | resume evidence recovery without business replay |

## What is demonstrated

The W6 proof covers:

- Blackboard → plan → governed execution → Mermaid2SF;
- evidence on/off independently;
- multi-agent planning;
- stable execution identity across retries;
- provider and verification failure behavior;
- restart-safe evidence reconciliation.

Main proof file:

`internal/api/integration_runtime_w6_test.go`

## Flow change review

A plan can compare a Salesforce Flow (XML) with a proposed version (Mermaid) through `salesforce.flow.compare`. Fenix never acts on the comparison by itself:

| Compare result | Fenix label | Plan stops with |
|---|---|---|
| succeeded, with a valid diff | `review_only`: a person must look | `flow_review_required` |
| rejected, unsupported, no diff or a bad diff | `abstain`: do not trust it | `flow_abstained` |
| provider error or self-contradicting answer | no label | `tool_failure` (unchanged) |

Why a person must always look: Mermaid2SF `34d94c9d` reports `guaranteed` fidelity whenever the Flow type is known. It can say the two converted versions are equal, but not that nothing was lost from the original files. A test shows this: an XML file with an extra `<formulas>` block still comes back as "equal, guaranteed". So `normalized_equal` only means the converted snapshots match, and `fidelity_status` is always `unverified`.

Proof file: `internal/api/integration_flow_change_review_test.go`, with synthetic Flows and recorded provider answers in `internal/api/testdata/flow_change_review_fixtures.json`.

## Validation boundary

The technical integration is closed according to the W0-W6 scope, but this is not being represented as a fresh fully-green production validation:

- W5-C closed with an accepted 82.9% vs 83.0% coverage waiver;
- W6 proof changes did not trigger another global QA run;
- a live Fenix + Mermaid2SF + VEL three-process smoke remains an optional acceptance step.

## Detailed contracts

- [W2 — Mermaid2SF contract](plans/fenix-integration-w2-mermaid2sf-contract.md)
- [W3 — VEL contract](plans/fenix-integration-w3-vel-contract.md)
- [W4 — governance contract](plans/fenix-integration-w4-governance-contract.md)
- [W5-C — operational readiness](plans/fenix-integration-w5c-operational-readiness.md)
- [W6 — functional execution](plans/fenix-integration-w6-functional-execution.md)
