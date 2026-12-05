---
doc_type: plan
title: Salesforce Flow change review in Fenix
status: done
created: 2026-12-05
updated: 2026-12-05
tags: [fenix, mermaid2sf, salesforce, blackboard, fidelity]
---

# Salesforce Flow change review in Fenix

Fenix is a personal prototype with no commercial goals. This plan adds one small feature to it.

## Goal

Compare a Salesforce Flow (the original, as XML) with a proposed new version (as Mermaid). Show what changed and whether a person needs to look at the result. Use the Blackboard executor that already exists. The test runs on made-up Flow files against a running Mermaid2SF service. A screen to submit Flows by hand would be a later, separate step.

## Who does what

- **Fenix** sends the request, decides what to do with the answer, and stops the plan when a person must look.
- **Mermaid2SF** turns both Flows into its internal format (FlowIR), compares them, and reports how faithful that conversion is.

The Mermaid2SF version used is [`34d94c9d`](https://github.com/krukmat/Mermaid2SF/commit/34d94c9d476ba2d153ade4a74b1c099cd4bbc2eb). That version marks a result as `guaranteed` whenever the Flow type is known and validation has no warnings ([code](https://github.com/krukmat/Mermaid2SF/blob/34d94c9d476ba2d153ade4a74b1c099cd4bbc2eb/web/server/fenix-contract.js#L272-L290)). So it can tell us that the two converted versions are equal. It cannot tell us that nothing was lost from the original files. Fenix must therefore treat every comparison as "a person should check this".

## Task

[FLOW-REVIEW-001 — Review Salesforce Flow changes through Mermaid2SF](../tasks/task_salesforce_flow_change_review.md) holds the change, the risks, the checks and the test steps.

## Ideas for Mermaid2SF later

1. **Check the real files.** Spot unsupported parts of a Flow before converting it, and say which part and where.
2. **Smarter diff.** Match elements by name when their order does not matter. Keep order when it does matter.
3. **Clearer messages.** Say whether a warning comes from the original or the new version, and which element it is about.

These ideas belong to the Mermaid2SF project. The Fenix task works without them. Letting Fenix act on a comparison without a person would need Mermaid2SF to prove fidelity for both files, and that needs its own tests.

## Related notes

- [Fenix–Mermaid2SF contract](fenix-integration-w2-mermaid2sf-contract.md)
- [How Fenix runs tools and retries](fenix-integration-w6-functional-execution.md)
- [DigitalOcean online prototype plan](digitalocean_online_poc_readiness_plan.md)
