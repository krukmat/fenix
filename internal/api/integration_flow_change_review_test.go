package api

import (
	"context"
	"database/sql"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/matiasleandrokruk/fenix/internal/api/ctxkeys"
	"github.com/matiasleandrokruk/fenix/internal/domain/audit"
	"github.com/matiasleandrokruk/fenix/internal/domain/blackboard"
	"github.com/matiasleandrokruk/fenix/internal/domain/flowinterop"
	"github.com/matiasleandrokruk/fenix/internal/domain/tool"
)

// FLOW-REVIEW-001: a Flow comparison must always stop the plan for a person
// (review_only) or because the result cannot be trusted (abstain).

const (
	flowReviewFixturePath  = "testdata/flow_change_review_fixtures.json"
	flowReviewChangedPath  = "$.elements[1].outcomes[1].conditions[0].right.value"
	flowReviewDeferReview  = "flow_review_required"
	flowReviewDeferAbstain = "flow_abstained"
	flowReviewDeferFailure = "tool_failure"
)

type flowReviewFixtures struct {
	ProviderRevision string                     `json:"provider_revision"`
	ArtifactName     string                     `json:"artifact_name"`
	Artifacts        map[string]string          `json:"artifacts"`
	RecordedResults  map[string]json.RawMessage `json:"recorded_results"`
}

type flowReviewRun struct {
	db       *sql.DB
	outcome  *blackboard.ExecutionOutcome
	toolLogs *w6AuditStub
	traceID  string
}

// flowReviewProvider is an httptest substitute that replays one response and records calls.
type flowReviewProvider struct {
	mu     sync.Mutex
	calls  []w6ProviderCall
	status int
	body   json.RawMessage
}

func (p *flowReviewProvider) ServeHTTP(w http.ResponseWriter, request *http.Request) {
	var semanticRequest flowinterop.Request
	if err := json.NewDecoder(request.Body).Decode(&semanticRequest); err != nil {
		http.Error(w, "invalid request", http.StatusBadRequest)
		return
	}
	p.mu.Lock()
	p.calls = append(p.calls, w6ProviderCall{
		traceID:     request.Header.Get("X-Fenix-Trace-ID"),
		executionID: request.Header.Get("X-Fenix-Execution-ID"),
		request:     semanticRequest,
	})
	p.mu.Unlock()
	if p.status != http.StatusOK {
		http.Error(w, "provider unavailable", p.status)
		return
	}
	w.Header().Set("Content-Type", "application/json")
	_, _ = w.Write(p.body)
}

func (p *flowReviewProvider) recorded() []w6ProviderCall {
	p.mu.Lock()
	defer p.mu.Unlock()
	return append([]w6ProviderCall(nil), p.calls...)
}

func loadFlowReviewFixtures(t *testing.T) flowReviewFixtures {
	t.Helper()
	raw, err := os.ReadFile(flowReviewFixturePath)
	if err != nil {
		t.Fatalf("read fixtures: %v", err)
	}
	var fixtures flowReviewFixtures
	if err := json.Unmarshal(raw, &fixtures); err != nil {
		t.Fatalf("decode fixtures: %v", err)
	}
	return fixtures
}

func flowCompareParams(t *testing.T, fixtures flowReviewFixtures, baselineKey, candidateKey string) json.RawMessage {
	t.Helper()
	request := flowinterop.Request{
		ContractVersion: flowinterop.ContractVersion,
		Operation:       flowinterop.OperationCompare,
		Input:           flowReviewArtifact(fixtures, flowinterop.FormatSalesforceFlowXML, baselineKey),
		CompareTo:       ptrArtifact(flowReviewArtifact(fixtures, flowinterop.FormatMermaid, candidateKey)),
	}
	raw, err := json.Marshal(request)
	if err != nil {
		t.Fatalf("marshal compare request: %v", err)
	}
	return raw
}

func flowValidateParams(t *testing.T, fixtures flowReviewFixtures) json.RawMessage {
	t.Helper()
	raw, err := json.Marshal(flowinterop.Request{
		ContractVersion: flowinterop.ContractVersion,
		Operation:       flowinterop.OperationValidate,
		Input:           flowReviewArtifact(fixtures, flowinterop.FormatMermaid, "equivalent_mmd"),
	})
	if err != nil {
		t.Fatalf("marshal validate request: %v", err)
	}
	return raw
}

func flowReviewArtifact(fixtures flowReviewFixtures, format flowinterop.ArtifactFormat, key string) flowinterop.Artifact {
	return flowinterop.Artifact{Format: format, Name: fixtures.ArtifactName, Content: fixtures.Artifacts[key]}
}

func ptrArtifact(artifact flowinterop.Artifact) *flowinterop.Artifact { return &artifact }

func flowReviewSteps(t *testing.T, fixtures flowReviewFixtures, compare json.RawMessage, withSentinel bool) []blackboard.ToolSequenceStep {
	t.Helper()
	steps := []blackboard.ToolSequenceStep{{
		ToolName: string(flowinterop.OperationCompare),
		Reason:   "Compare the current Flow with the proposed change.",
		Params:   compare,
	}}
	if withSentinel {
		steps = append(steps, blackboard.ToolSequenceStep{
			ToolName: string(flowinterop.OperationValidate),
			Reason:   "Sentinel: must never run after a compare step.",
			Params:   flowValidateParams(t, fixtures),
		})
	}
	return steps
}

// runFlowChangeReview follows the staging harness steps in the task file.
func runFlowChangeReview(t *testing.T, baseURL, token, traceID string, steps []blackboard.ToolSequenceStep) flowReviewRun {
	t.Helper()
	db, workspace := setupW6FunctionalWorkspace(t)
	seedW6CollaborativePlanningState(t, db, workspace.ID, true)
	toolLogs := &w6AuditStub{}
	registry := flowReviewRegistry(t, db, toolLogs, baseURL, token)

	plan, err := blackboard.NewPlanner(db).BuildWorkspacePlan(context.Background(), workspace.ID, blackboard.PlanningConfig{
		Now:         time.Date(2026, 12, 5, 11, 0, 0, 0, time.UTC),
		ActionSteps: steps,
	})
	if err != nil {
		t.Fatalf("BuildWorkspacePlan: %v", err)
	}
	if plan.State != blackboard.PlanningStateReady || plan.SelectedProposal == nil {
		t.Fatalf("plan state = %q, want ready", plan.State)
	}

	ctx := ctxkeys.WithValue(context.Background(), ctxkeys.TraceID, traceID)
	ctx = ctxkeys.WithValue(ctx, ctxkeys.UserID, "agent-flow-review")
	ctx = ctxkeys.WithValue(ctx, ctxkeys.RunID, "run-"+traceID)
	executor := blackboard.NewPlannerExecutor(db, nil, nil, registry, audit.NewAuditService(db))
	outcome, err := executor.Execute(ctx, workspace, plan)
	if err != nil {
		t.Fatalf("PlannerExecutor.Execute: %v", err)
	}
	return flowReviewRun{db: db, outcome: outcome, toolLogs: toolLogs, traceID: traceID}
}

func flowReviewRegistry(t *testing.T, db *sql.DB, toolLogs *w6AuditStub, baseURL, token string) *tool.ToolRegistry {
	t.Helper()
	// The audit stub only captures the registry's execution_id for evidence; planner audit uses the real service.
	registry := tool.NewToolRegistryWithRuntime(db, nil, toolLogs)
	settings := crossPlatformRuntimeSettings{
		M2SF:    providerRuntimeSettings{BaseURL: baseURL, Token: token, Enabled: true},
		Timeout: 15 * time.Second,
	}
	if err := configureCrossPlatformRuntime(registry, settings); err != nil {
		t.Fatalf("configureCrossPlatformRuntime: %v", err)
	}
	governancePlanner, err := newCrossPlatformGovernancePlanner(crossPlatformPolicySelector{})
	if err != nil {
		t.Fatalf("newCrossPlatformGovernancePlanner: %v", err)
	}
	registry.SetCapabilityGovernancePlanner(governancePlanner)
	return registry
}

func replayFlowChangeReview(t *testing.T, status int, body json.RawMessage, steps []blackboard.ToolSequenceStep) (flowReviewRun, []w6ProviderCall) {
	t.Helper()
	provider := &flowReviewProvider{status: status, body: body}
	server := httptest.NewServer(provider)
	defer server.Close()
	run := runFlowChangeReview(t, server.URL, "test-token", "trace-flow-review", steps)
	return run, provider.recorded()
}

type flowReviewExpectation struct {
	deferral    string
	disposition flowinterop.AgentDisposition
	reason      string
	equal       *bool
	changes     int
}

func assertFlowReviewOutcome(t *testing.T, run flowReviewRun, want flowReviewExpectation) *flowinterop.CompareReview {
	t.Helper()
	outcome := run.outcome
	if outcome.DeferralReason != want.deferral {
		t.Fatalf("deferral_reason = %q, want %q", outcome.DeferralReason, want.deferral)
	}
	if len(outcome.Executed) != 1 || outcome.Executed[0].Step.ToolName != string(flowinterop.OperationCompare) {
		t.Fatalf("executed = %#v, want only the compare step (sentinel must not run)", outcome.Executed)
	}
	review := outcome.Executed[0].Review
	if review == nil || review.Disposition != want.disposition || review.Reason != want.reason {
		t.Fatalf("review = %#v, want %s / %q", review, want.disposition, want.reason)
	}
	if review.FidelityStatus != flowinterop.CompareFidelityUnverified {
		t.Fatalf("fidelity_status = %q, want unverified", review.FidelityStatus)
	}
	assertFlowReviewSummary(t, review, want)
	return review
}

func assertFlowReviewSummary(t *testing.T, review *flowinterop.CompareReview, want flowReviewExpectation) {
	t.Helper()
	if want.equal == nil {
		if review.NormalizedEqual != nil || review.ChangeCount != nil {
			t.Fatalf("abstain review carries a comparison summary: %#v", review)
		}
		return
	}
	if review.NormalizedEqual == nil || *review.NormalizedEqual != *want.equal {
		t.Fatalf("normalized_equal = %v, want %v", review.NormalizedEqual, *want.equal)
	}
	if review.ChangeCount == nil || *review.ChangeCount != want.changes {
		t.Fatalf("change_count = %v, want %d", review.ChangeCount, want.changes)
	}
}

func assertSingleCompareCall(t *testing.T, calls []w6ProviderCall) {
	t.Helper()
	if len(calls) != 1 || calls[0].request.Operation != flowinterop.OperationCompare {
		t.Fatalf("provider calls = %d, want exactly one compare request", len(calls))
	}
}

func plannerAuditActions(t *testing.T, db *sql.DB) map[string]string {
	t.Helper()
	rows, err := db.Query(`SELECT action, outcome FROM audit_event WHERE action LIKE 'planner.execution.%'`)
	if err != nil {
		t.Fatalf("query audit: %v", err)
	}
	defer rows.Close()
	actions := map[string]string{}
	for rows.Next() {
		var action, outcome string
		if err := rows.Scan(&action, &outcome); err != nil {
			t.Fatalf("scan audit: %v", err)
		}
		actions[action] = outcome
	}
	return actions
}

func assertPlannerAudit(t *testing.T, db *sql.DB, action string, outcome audit.Outcome) {
	t.Helper()
	actions := plannerAuditActions(t, db)
	if actions[action] != string(outcome) {
		t.Fatalf("audit actions = %#v, want %s=%s", actions, action, outcome)
	}
	if _, completed := actions["planner.execution.completed"]; completed {
		t.Fatalf("a stopped compare must not be logged as completed: %#v", actions)
	}
}

func boolValue(value bool) *bool { return &value }

func TestFlowChangeReview_RecordedProviderScenarios(t *testing.T) {
	fixtures := loadFlowReviewFixtures(t)
	cases := []struct {
		name      string
		candidate string
		baseline  string
		want      flowReviewExpectation
		audit     string
		outcome   audit.Outcome
	}{
		{"equivalent", "equivalent_mmd", "baseline_xml",
			flowReviewExpectation{flowReviewDeferReview, flowinterop.AgentReviewOnly, flowinterop.CompareReasonUnverified, boolValue(true), 0},
			"planner.execution.flow_review_required", audit.OutcomeSuccess},
		{"routing_change", "changed_mmd", "baseline_xml",
			flowReviewExpectation{flowReviewDeferReview, flowinterop.AgentReviewOnly, flowinterop.CompareReasonUnverified, boolValue(false), 1},
			"planner.execution.flow_review_required", audit.OutcomeSuccess},
		{"dropped_feature", "equivalent_mmd", "unsupported_xml",
			flowReviewExpectation{flowReviewDeferReview, flowinterop.AgentReviewOnly, flowinterop.CompareReasonUnverified, boolValue(true), 0},
			"planner.execution.flow_review_required", audit.OutcomeSuccess},
		{"semantic_rejection", "invalid_mmd", "baseline_xml",
			flowReviewExpectation{flowReviewDeferAbstain, flowinterop.AgentAbstain, flowinterop.CompareReasonRejected, nil, 0},
			"planner.execution.flow_abstained", audit.OutcomeDenied},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			steps := flowReviewSteps(t, fixtures, flowCompareParams(t, fixtures, tc.baseline, tc.candidate), true)
			run, calls := replayFlowChangeReview(t, http.StatusOK, fixtures.RecordedResults[tc.name], steps)
			assertFlowReviewOutcome(t, run, tc.want)
			assertSingleCompareCall(t, calls)
			assertPlannerAudit(t, run.db, tc.audit, tc.outcome)
			if string(run.outcome.Executed[0].Result) != string(fixtures.RecordedResults[tc.name]) {
				t.Fatal("provider result bytes must be kept unchanged in the outcome")
			}
		})
	}
}

func TestFlowChangeReview_RoutingChangeKeepsExactPath(t *testing.T) {
	fixtures := loadFlowReviewFixtures(t)
	steps := flowReviewSteps(t, fixtures, flowCompareParams(t, fixtures, "baseline_xml", "changed_mmd"), true)
	run, _ := replayFlowChangeReview(t, http.StatusOK, fixtures.RecordedResults["routing_change"], steps)

	var result flowinterop.Result
	if err := json.Unmarshal(run.outcome.Executed[0].Result, &result); err != nil {
		t.Fatalf("decode result: %v", err)
	}
	if result.Diff == nil || len(result.Diff.Changes) != 1 {
		t.Fatalf("diff = %#v, want one change", result.Diff)
	}
	change := result.Diff.Changes[0]
	if change.Path != flowReviewChangedPath || change.Kind != flowinterop.SemanticChangeChanged ||
		string(change.Before) != `"High"` || string(change.After) != `"Critical"` {
		t.Fatalf("change = %+v, want High -> Critical at %s", change, flowReviewChangedPath)
	}
}

func TestFlowChangeReview_DroppedFeatureNeverClaimsArtifactEquality(t *testing.T) {
	fixtures := loadFlowReviewFixtures(t)
	steps := flowReviewSteps(t, fixtures, flowCompareParams(t, fixtures, "unsupported_xml", "equivalent_mmd"), true)
	run, _ := replayFlowChangeReview(t, http.StatusOK, fixtures.RecordedResults["dropped_feature"], steps)

	raw, err := json.Marshal(run.outcome.Executed[0].Review)
	if err != nil {
		t.Fatalf("marshal review: %v", err)
	}
	var fields map[string]json.RawMessage
	if err := json.Unmarshal(raw, &fields); err != nil {
		t.Fatalf("decode review: %v", err)
	}
	allowed := map[string]bool{"disposition": true, "reason": true, "fidelity_status": true, "normalized_equal": true, "change_count": true}
	for key := range fields {
		if !allowed[key] {
			t.Fatalf("review has unexpected field %q: %s", key, raw)
		}
	}
	if string(fields["fidelity_status"]) != `"unverified"` {
		t.Fatalf("fidelity_status = %s, want unverified", fields["fidelity_status"])
	}
}

func TestFlowChangeReview_SucceededWithoutDiffAbstains(t *testing.T) {
	fixtures := loadFlowReviewFixtures(t)
	body := mutateRecordedResult(t, fixtures.RecordedResults["equivalent"], func(result map[string]any) {
		delete(result, "diff")
	})
	steps := flowReviewSteps(t, fixtures, flowCompareParams(t, fixtures, "baseline_xml", "equivalent_mmd"), true)
	run, calls := replayFlowChangeReview(t, http.StatusOK, body, steps)

	assertFlowReviewOutcome(t, run, flowReviewExpectation{
		deferral: flowReviewDeferAbstain, disposition: flowinterop.AgentAbstain, reason: flowinterop.CompareReasonNoDiff,
	})
	assertSingleCompareCall(t, calls)
	assertPlannerAudit(t, run.db, "planner.execution.flow_abstained", audit.OutcomeDenied)
}

func TestFlowChangeReview_InconsistentDiffStaysToolFailure(t *testing.T) {
	fixtures := loadFlowReviewFixtures(t)
	body := mutateRecordedResult(t, fixtures.RecordedResults["equivalent"], func(result map[string]any) {
		result["diff"] = map[string]any{"equal": true, "changes": []any{
			map[string]any{"path": "$.label", "kind": "changed", "before": "A", "after": "B"},
		}}
	})
	steps := flowReviewSteps(t, fixtures, flowCompareParams(t, fixtures, "baseline_xml", "equivalent_mmd"), true)
	run, _ := replayFlowChangeReview(t, http.StatusOK, body, steps)
	assertFlowToolFailure(t, run)
}

func TestFlowChangeReview_ProviderUnavailableRetriesOnceThenFails(t *testing.T) {
	fixtures := loadFlowReviewFixtures(t)
	steps := flowReviewSteps(t, fixtures, flowCompareParams(t, fixtures, "baseline_xml", "equivalent_mmd"), true)
	run, calls := replayFlowChangeReview(t, http.StatusServiceUnavailable, nil, steps)

	assertFlowToolFailure(t, run)
	if len(calls) != 2 || calls[0].executionID == "" || calls[1].executionID != calls[0].executionID {
		t.Fatalf("provider calls = %#v, want two attempts with the same execution id", calls)
	}
}

func TestFlowChangeReview_CompareAsLastStepStillStops(t *testing.T) {
	fixtures := loadFlowReviewFixtures(t)
	steps := flowReviewSteps(t, fixtures, flowCompareParams(t, fixtures, "baseline_xml", "equivalent_mmd"), false)
	run, _ := replayFlowChangeReview(t, http.StatusOK, fixtures.RecordedResults["equivalent"], steps)

	assertFlowReviewOutcome(t, run, flowReviewExpectation{
		flowReviewDeferReview, flowinterop.AgentReviewOnly, flowinterop.CompareReasonUnverified, boolValue(true), 0,
	})
	assertPlannerAudit(t, run.db, "planner.execution.flow_review_required", audit.OutcomeSuccess)
}

func assertFlowToolFailure(t *testing.T, run flowReviewRun) {
	t.Helper()
	outcome := run.outcome
	if outcome.DeferralReason != flowReviewDeferFailure || len(outcome.Executed) != 1 {
		t.Fatalf("outcome = %#v, want tool_failure after the compare step", outcome)
	}
	step := outcome.Executed[0]
	if step.Review != nil || len(step.Result) != 0 {
		t.Fatalf("tool failure must carry no review and no comparison: %#v", step)
	}
}

func mutateRecordedResult(t *testing.T, raw json.RawMessage, mutate func(map[string]any)) json.RawMessage {
	t.Helper()
	var result map[string]any
	if err := json.Unmarshal(raw, &result); err != nil {
		t.Fatalf("decode recorded result: %v", err)
	}
	mutate(result)
	out, err := json.Marshal(result)
	if err != nil {
		t.Fatalf("encode result: %v", err)
	}
	return out
}

// TestFlowChangeReview_StagingRealProvider runs the four scenarios against a real
// Mermaid2SF. It never runs in the pre-push gate.
func TestFlowChangeReview_StagingRealProvider(t *testing.T) {
	baseURL, token := os.Getenv(envM2SFURL), os.Getenv(envM2SFToken)
	if os.Getenv("FENIX_FLOW_REVIEW_STAGING") != "1" || baseURL == "" || token == "" {
		t.Skip("set FENIX_FLOW_REVIEW_STAGING=1, FENIX_M2SF_URL and FENIX_M2SF_TOKEN to run against a real provider")
	}
	fixtures := loadFlowReviewFixtures(t)
	scenarios := []struct{ name, baseline, candidate, deferral string }{
		{"equivalent", "baseline_xml", "equivalent_mmd", flowReviewDeferReview},
		{"routing_change", "baseline_xml", "changed_mmd", flowReviewDeferReview},
		{"dropped_feature", "unsupported_xml", "equivalent_mmd", flowReviewDeferReview},
		{"semantic_rejection", "baseline_xml", "invalid_mmd", flowReviewDeferAbstain},
	}
	for _, sc := range scenarios {
		t.Run(sc.name, func(t *testing.T) {
			steps := flowReviewSteps(t, fixtures, flowCompareParams(t, fixtures, sc.baseline, sc.candidate), true)
			run := runFlowChangeReview(t, baseURL, token, "trace-flow-review-staging-"+sc.name, steps)
			if run.outcome.DeferralReason != sc.deferral || len(run.outcome.Executed) != 1 {
				t.Fatalf("outcome = %#v, want %s with the sentinel not run", run.outcome, sc.deferral)
			}
			logStagingEvidence(t, sc.name, run)
		})
	}
}

func logStagingEvidence(t *testing.T, scenario string, run flowReviewRun) {
	t.Helper()
	var result flowinterop.Result
	_ = json.Unmarshal(run.outcome.Executed[0].Result, &result)
	executionID := ""
	for _, meta := range run.toolLogs.details {
		if id, ok := meta["execution_id"].(string); ok && strings.TrimSpace(id) != "" {
			executionID = id
		}
	}
	t.Logf("evidence scenario=%s disposition=%s deferral_reason=%s trace_id=%s execution_id=%s proposal_id=%s provider_reference=%s",
		scenario, run.outcome.Executed[0].Review.Disposition, run.outcome.DeferralReason,
		run.traceID, executionID, run.outcome.ProposalID, result.ProviderReference)
}
