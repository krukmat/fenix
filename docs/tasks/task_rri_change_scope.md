---
doc_type: task
id: RRI-CHANGE-SCOPE
title: "Calibrate RRI to the effect of a change"
status: complete
phase: implementation
week: 2026-W49
tags: [rri, workflow]
fr_refs: []
uc_refs: []
blocked_by: []
blocks: []
files_affected: [scripts/rri.py, scripts/rri_test.py, docs/policies/RRI_POLICY.md, docs/playbooks/AGENT_WORKFLOW_GUIDE.md, docs/plans/personal_project_rri.md, docs/tasks/task_rri_change_scope.md, .gitignore]
criticality: standard
criticality_basis: "The change alters task triage. Production code, independent review requirements and unconditional human approval rules stay in force."
created: 2026-12-05
completed: 2026-12-05
---

# Task RRI-CHANGE-SCOPE

**Plan**: [Calibrate RRI for personal projects](../plans/personal_project_rri.md#delivery)

## Task card

Task: RRI-CHANGE-SCOPE
Task file: docs/tasks/task_rri_change_scope.md
Plan file: docs/plans/personal_project_rri.md
Summary: Score change effects and coupling for personal-project triage. Align decomposition output with the published threshold.
Code affected: scripts/rri.py, scripts/rri_test.py, docs/policies/RRI_POLICY.md, docs/playbooks/AGENT_WORKFLOW_GUIDE.md, task and plan records, and the plan's Git ignore exception.
Criticality: standard
Criticality basis: The calculator influences task routing. Production behavior and unconditional approval rules stay intact.
Effort/reasoning: Medium - bounded changes to an existing calculator and its policy.
Recommended model: OpenAI: gpt-5.4 | Anthropic: claude-sonnet-4-6
Estimated tokens: ~6000
Peer readiness review approval: reviewer=gemma4:26b-a4b-it-qat; artifact=logs/peer-workflow-review/task-readiness_codex_by_local-gemma4-26b_20261205T144623Z.json; status=PASS
Pseudocode: Count distinct affected files. Apply normal domain floors unless the caller explicitly marks a touched file as purely editorial. Charge the large-file penalty only when coupling is high. Emit the decomposition trigger at 56 and above.

## Acceptance criteria

- Add an optional repeatable editorial-path annotation for comments, formatting or message wording only. Count each annotated file in scope. Reject annotations outside the resolved path list. Keep floors for unannotated paths, tests that change assertions, migrations and mixed changes. Preserve manually supplied impact, risk penalties and explicitly required approvals.
- For the same simple change over 10 and 11 scripts, keep both in the low band. For 11 files with coupling of at least 3, retain the broad-change penalty and existing decomposition trigger.
- For an editorial wording edit in an auth test, demonstrate low triage with low input variables. For a real permissions change or changed security assertion, retain the normal auth signal and approval. Verify mixed paths and duplicate paths.
- Verify score boundaries 55, 56, 70 and 71 in both report formats. Keep CLI compatibility and run `make qa-rri`. Explain personal-project scope in policy and require a concrete consequence when declaring a task critical.

## Readiness evidence

Current calculator: RRI 47, med-high, standard signal. Seven expected paths, CC proxy 16 (branch count in the existing evaluator), D2, K2, P2, T1, A0, X2 and an architecture/process decision penalty of 12. The owner selected an independent local model for this task's two reviews.

## Result

The CLI now accepts per-file editorial declarations, charges the extra broad-change penalty at F ≥ 4 and K ≥ 3, and reports decomposition from 56. The owner approved implementation after readiness review.

Verification: `make qa-rri` passed (76 calculator and 10 preflight tests). CLI checks gave 0 for an editorial auth-test message, 34 for a behavioral edit to the same file, and 16/18 for 10/11 independent scripts. Eleven coupled scripts scored 33 and required decomposition. The Salesforce planning inputs still yielded 47. `git diff --check` passed. The global `make qa-docs` consistency check reported the same 19 ADR findings with and without the task changes.

Peer code review approval: reviewer=gemma4:26b-a4b-it-qat; artifact=logs/peer-workflow-review/post-code-review_codex_by_local-gemma4-26b_20261205T145210Z.json; status=PASS
