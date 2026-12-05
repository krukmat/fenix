package flowinterop

import (
	"encoding/json"
	"errors"
	"testing"

	"github.com/matiasleandrokruk/fenix/internal/domain/tool"
)

func TestCatalog_ExposesOnlyW2ATransportNeutralCapabilities(t *testing.T) {
	catalog := Catalog()
	if len(catalog) != 4 {
		t.Fatalf("catalog size = %d, want 4", len(catalog))
	}

	expected := map[Operation]tool.SideEffectClass{
		OperationImport:   tool.SideEffectTransform,
		OperationExport:   tool.SideEffectTransform,
		OperationValidate: tool.SideEffectVerify,
		OperationCompare:  tool.SideEffectVerify,
	}
	for operation, sideEffect := range expected {
		spec, ok := Lookup(operation)
		if !ok {
			t.Fatalf("missing operation %s", operation)
		}
		if spec.Descriptor.Version != ContractVersion {
			t.Fatalf("%s version = %q, want %q", operation, spec.Descriptor.Version, ContractVersion)
		}
		if spec.Descriptor.SideEffectClass != sideEffect {
			t.Fatalf("%s side effect = %q, want %q", operation, spec.Descriptor.SideEffectClass, sideEffect)
		}
	}
}

func TestRequestValidate_EnforcesOperationFormats(t *testing.T) {
	valid := Request{
		ContractVersion: ContractVersion,
		Operation:       OperationImport,
		Input: Artifact{
			Format:  FormatSalesforceFlowXML,
			Content: "<Flow />",
		},
	}
	if err := valid.Validate(); err != nil {
		t.Fatalf("valid import rejected: %v", err)
	}

	invalid := valid
	invalid.Input.Format = FormatMermaid
	if err := invalid.Validate(); !errors.Is(err, ErrArtifactFormat) {
		t.Fatalf("expected ErrArtifactFormat, got %v", err)
	}
}

func TestRequestValidate_RejectsUnknownContractVersion(t *testing.T) {
	request := Request{
		ContractVersion: "2",
		Operation:       OperationValidate,
		Input: Artifact{
			Format:  FormatMermaid,
			Content: "flowchart TD",
		},
	}
	if err := request.Validate(); !errors.Is(err, ErrContractVersion) {
		t.Fatalf("expected ErrContractVersion, got %v", err)
	}
}

func TestMaxSupport_ReflectsMermaid2SFPublishedCeiling(t *testing.T) {
	families := []FlowFamily{
		FlowFamilyAutolaunched,
		FlowFamilyScreen,
		FlowFamilyRecordTriggeredAfterSave,
		FlowFamilyRecordTriggeredBeforeSave,
		FlowFamilyRecordTriggeredBeforeDelete,
		FlowFamilyScheduleTriggered,
		FlowFamilyPlatformEventTriggered,
	}
	for _, family := range families {
		if got := MaxSupport(OperationExport, family).Level; got != FidelityGuaranteed {
			t.Fatalf("export support for %s = %q, want guaranteed", family, got)
		}
		if got := MaxSupport(OperationImport, family).Level; got != FidelityGuaranteed {
			t.Fatalf("import support for %s = %q, want guaranteed", family, got)
		}
	}

	if got := MaxSupport(OperationImport, FlowFamilyOrchestrated).Level; got != FidelityPartial {
		t.Fatalf("orchestrated import = %q, want partial", got)
	}
	if got := MaxSupport(OperationExport, FlowFamilyOrchestrated).Level; got != FidelityUnsupported {
		t.Fatalf("orchestrated export = %q, want unsupported", got)
	}
	if got := MaxSupport(OperationCompare, FlowFamilyAutolaunched).Level; got != FidelityGuaranteed {
		t.Fatalf("autolaunched compare = %q, want guaranteed", got)
	}
	if got := MaxSupport(OperationCompare, FlowFamilyOrchestrated).Level; got != FidelityUnsupported {
		t.Fatalf("orchestrated compare = %q, want unsupported", got)
	}
}

func TestFidelityReport_GuaranteedCannotHideUnsupportedFeatures(t *testing.T) {
	report := FidelityReport{
		ContractVersion:     ContractVersion,
		Level:               FidelityGuaranteed,
		FlowFamily:          FlowFamilyAutolaunched,
		UnsupportedFeatures: []string{"apex_action"},
	}
	if err := report.Validate(); !errors.Is(err, ErrFidelity) {
		t.Fatalf("expected ErrFidelity, got %v", err)
	}
}

func TestFidelityReport_PartialCanExposeBoundary(t *testing.T) {
	report := FidelityReport{
		ContractVersion:     ContractVersion,
		Level:               FidelityPartial,
		FlowFamily:          FlowFamilyAutolaunched,
		SupportedFeatures:   []string{"assignment", "decision"},
		UnsupportedFeatures: []string{"apex_action"},
		Warnings:            []string{"unsupported metadata was detected"},
	}
	if err := report.Validate(); err != nil {
		t.Fatalf("partial fidelity report rejected: %v", err)
	}
}

func TestRequestValidate_CompareRequiresSecondArtifact(t *testing.T) {
	request := Request{
		ContractVersion: ContractVersion,
		Operation:       OperationCompare,
		Input: Artifact{
			Format:  FormatSalesforceFlowXML,
			Content: "<Flow />",
		},
	}
	if err := request.Validate(); !errors.Is(err, ErrComparisonArtifact) {
		t.Fatalf("expected ErrComparisonArtifact, got %v", err)
	}

	request.CompareTo = &Artifact{
		Format:  FormatMermaid,
		Content: "flowchart TD",
	}
	if err := request.Validate(); err != nil {
		t.Fatalf("valid compare rejected: %v", err)
	}
}

func TestSemanticDiff_RejectsContradictoryState(t *testing.T) {
	diff := SemanticDiff{
		Equal: true,
		Changes: []SemanticChange{
			{Path: "elements.Assignment_1", Kind: SemanticChangeChanged},
		},
	}
	if err := diff.Validate(); !errors.Is(err, ErrSemanticDiff) {
		t.Fatalf("expected ErrSemanticDiff, got %v", err)
	}

	diff = SemanticDiff{
		Equal: false,
		Changes: []SemanticChange{
			{Path: "elements.Assignment_1", Kind: SemanticChangeChanged},
		},
	}
	if err := diff.Validate(); err != nil {
		t.Fatalf("valid semantic diff rejected: %v", err)
	}
}

func TestDiagnosticValidate_PreservesStableProviderCodes(t *testing.T) {
	diagnostic := Diagnostic{
		Code:        "M2SF-SF-008",
		Severity:    DiagnosticError,
		Stage:       DiagnosticStageValidate,
		Message:     "RecordBeforeSave element is not allowed.",
		ElementID:   "Update_Account",
		Recoverable: true,
	}
	if err := diagnostic.Validate(); err != nil {
		t.Fatalf("valid diagnostic rejected: %v", err)
	}

	diagnostic.Stage = "unknown"
	if err := diagnostic.Validate(); !errors.Is(err, ErrDiagnostic) {
		t.Fatalf("expected ErrDiagnostic, got %v", err)
	}
}

func TestAgentSurface_SeparatesInvocationFromResultTrust(t *testing.T) {
	for _, operation := range []Operation{
		OperationImport,
		OperationExport,
		OperationValidate,
		OperationCompare,
	} {
		if !AgentCallable(operation) {
			t.Fatalf("operation %s should be agent-callable", operation)
		}
	}

	guaranteed := Result{
		Status: ResultSucceeded,
		Fidelity: FidelityReport{
			Level: FidelityGuaranteed,
		},
	}
	if got := EvaluateAgentResult(guaranteed).Disposition; got != AgentUse {
		t.Fatalf("guaranteed disposition = %q, want use", got)
	}

	partial := guaranteed
	partial.Fidelity.Level = FidelityPartial
	if got := EvaluateAgentResult(partial).Disposition; got != AgentReviewOnly {
		t.Fatalf("partial disposition = %q, want review_only", got)
	}

	unsupported := guaranteed
	unsupported.Fidelity.Level = FidelityUnsupported
	if got := EvaluateAgentResult(unsupported).Disposition; got != AgentAbstain {
		t.Fatalf("unsupported disposition = %q, want abstain", got)
	}
}

func compareResultJSON(t *testing.T, mutate func(map[string]any)) json.RawMessage {
	t.Helper()
	result := map[string]any{
		"contract_version": ContractVersion,
		"operation":        string(OperationCompare),
		"status":           string(ResultSucceeded),
		"fidelity": map[string]any{
			"contract_version": ContractVersion,
			"level":            string(FidelityGuaranteed),
			"flow_family":      string(FlowFamilyRecordTriggeredAfterSave),
			"verification_scopes": []string{
				string(VerificationSemanticRoundTrip),
				string(VerificationCanonicalOrgDryRun),
			},
		},
		"diff": map[string]any{"equal": true, "changes": []any{}},
	}
	if mutate != nil {
		mutate(result)
	}
	raw, err := json.Marshal(result)
	if err != nil {
		t.Fatalf("marshal compare result: %v", err)
	}
	return raw
}

func setFidelityLevel(level FidelityLevel) func(map[string]any) {
	return func(result map[string]any) {
		fidelity := result["fidelity"].(map[string]any)
		fidelity["level"] = string(level)
		delete(fidelity, "verification_scopes")
	}
}

func TestEvaluateCompareResult_NeverReturnsUse(t *testing.T) {
	oneChange := map[string]any{"equal": false, "changes": []any{
		map[string]any{"path": "$.label", "kind": "changed", "before": "A", "after": "B"},
	}}
	cases := []struct {
		name        string
		raw         json.RawMessage
		disposition AgentDisposition
		reason      string
		equal       *bool
		changes     int
	}{
		{"not json", json.RawMessage(`{`), AgentAbstain, CompareReasonUndecodable, nil, 0},
		{"wrong operation", compareResultJSON(t, func(r map[string]any) { r["operation"] = string(OperationValidate) }), AgentAbstain, CompareReasonUndecodable, nil, 0},
		{"unknown status", compareResultJSON(t, func(r map[string]any) { r["status"] = "pending" }), AgentAbstain, CompareReasonUndecodable, nil, 0},
		{"rejected with equal diff", compareResultJSON(t, func(r map[string]any) { r["status"] = string(ResultRejected) }), AgentAbstain, CompareReasonRejected, nil, 0},
		{"unsupported status", compareResultJSON(t, func(r map[string]any) { r["status"] = string(ResultUnsupported) }), AgentAbstain, CompareReasonUnsupported, nil, 0},
		{"unsupported fidelity", compareResultJSON(t, setFidelityLevel(FidelityUnsupported)), AgentAbstain, CompareReasonUnsupported, nil, 0},
		{"succeeded without diff", compareResultJSON(t, func(r map[string]any) { delete(r, "diff") }), AgentAbstain, CompareReasonNoDiff, nil, 0},
		{"inconsistent diff", compareResultJSON(t, func(r map[string]any) {
			r["diff"] = map[string]any{"equal": true, "changes": oneChange["changes"]}
		}), AgentAbstain, CompareReasonInvalidDiff, nil, 0},
		{"partial fidelity", compareResultJSON(t, setFidelityLevel(FidelityPartial)), AgentReviewOnly, CompareReasonPartial, boolPtr(true), 0},
		{"optimistic v1 verdict", compareResultJSON(t, nil), AgentReviewOnly, CompareReasonUnverified, boolPtr(true), 0},
		{"one change", compareResultJSON(t, func(r map[string]any) { r["diff"] = oneChange }), AgentReviewOnly, CompareReasonUnverified, boolPtr(false), 1},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			review := EvaluateCompareResult(tc.raw)
			if review.Disposition == AgentUse {
				t.Fatal("compare result must never be used without review under contract v1")
			}
			if review.Disposition != tc.disposition || review.Reason != tc.reason {
				t.Fatalf("review = %+v, want %s / %q", review, tc.disposition, tc.reason)
			}
			if review.FidelityStatus != CompareFidelityUnverified {
				t.Fatalf("fidelity_status = %q, want %q", review.FidelityStatus, CompareFidelityUnverified)
			}
			assertCompareSummary(t, review, tc.equal, tc.changes)
		})
	}
}

func assertCompareSummary(t *testing.T, review CompareReview, equal *bool, changes int) {
	t.Helper()
	if equal == nil {
		if review.NormalizedEqual != nil || review.ChangeCount != nil {
			t.Fatalf("abstain review must not carry a comparison summary: %+v", review)
		}
		return
	}
	if review.NormalizedEqual == nil || *review.NormalizedEqual != *equal {
		t.Fatalf("normalized_equal = %v, want %v", review.NormalizedEqual, *equal)
	}
	if review.ChangeCount == nil || *review.ChangeCount != changes {
		t.Fatalf("change_count = %v, want %d", review.ChangeCount, changes)
	}
}

func TestEvaluateCompareResult_AbstainJSONHasNoEquality(t *testing.T) {
	raw, err := json.Marshal(EvaluateCompareResult(compareResultJSON(t, func(r map[string]any) {
		r["status"] = string(ResultRejected)
	})))
	if err != nil {
		t.Fatalf("marshal review: %v", err)
	}
	var fields map[string]any
	if err := json.Unmarshal(raw, &fields); err != nil {
		t.Fatalf("unmarshal review: %v", err)
	}
	if _, ok := fields["normalized_equal"]; ok {
		t.Fatalf("abstain review JSON must omit normalized_equal: %s", raw)
	}
}

func boolPtr(value bool) *bool { return &value }
