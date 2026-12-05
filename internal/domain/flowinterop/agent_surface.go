package flowinterop

import "encoding/json"

// AgentDisposition controls whether an agent may consume a semantic result automatically.
type AgentDisposition string

const (
	AgentUse        AgentDisposition = "use"
	AgentReviewOnly AgentDisposition = "review_only"
	AgentAbstain    AgentDisposition = "abstain"
)

// AgentPolicyDecision explains how an agent may consume a capability result.
type AgentPolicyDecision struct {
	Disposition AgentDisposition `json:"disposition"`
	Reason      string           `json:"reason"`
}

// AgentCallable reports whether the operation is safe for autonomous invocation.
// W2 deliberately exposes only VERIFY and TRANSFORM capabilities; no Salesforce mutation is present.
func AgentCallable(operation Operation) bool {
	spec, ok := Lookup(operation)
	if !ok {
		return false
	}
	return spec.Descriptor.SideEffectClass == "verify" ||
		spec.Descriptor.SideEffectClass == "transform"
}

// EvaluateAgentResult separates capability invocation safety from result trust.
func EvaluateAgentResult(result Result) AgentPolicyDecision {
	if result.Status == ResultRejected {
		return AgentPolicyDecision{Disposition: AgentAbstain, Reason: "semantic operation was rejected"}
	}
	if result.Status == ResultUnsupported || result.Fidelity.Level == FidelityUnsupported {
		return AgentPolicyDecision{Disposition: AgentAbstain, Reason: "semantic boundary is unsupported"}
	}
	if result.Fidelity.Level == FidelityPartial {
		return AgentPolicyDecision{Disposition: AgentReviewOnly, Reason: "semantic fidelity is partial"}
	}
	if result.Status == ResultSucceeded && result.Fidelity.Level == FidelityGuaranteed {
		return AgentPolicyDecision{Disposition: AgentUse, Reason: "semantic fidelity is guaranteed"}
	}
	return AgentPolicyDecision{Disposition: AgentReviewOnly, Reason: "result requires explicit review"}
}

// Compare review reasons. Contract v1 never lets a compare result be used without a person.
const (
	CompareReasonUndecodable = "compare result could not be decoded"
	CompareReasonRejected    = "semantic comparison was rejected"
	CompareReasonUnsupported = "semantic boundary is unsupported"
	CompareReasonNoDiff      = "compare result has no semantic diff"
	CompareReasonInvalidDiff = "semantic diff is inconsistent"
	CompareReasonPartial     = "semantic fidelity is partial"
	CompareReasonUnverified  = "artifact fidelity is unverified for contract v1"

	// CompareFidelityUnverified says the provider did not prove that both source files
	// were converted without loss. Under contract v1 this is always the case.
	CompareFidelityUnverified = "unverified"
)

// CompareReview is the Fenix verdict on one salesforce.flow.compare result.
// NormalizedEqual compares the provider's normalized snapshots, never the original files.
type CompareReview struct {
	Disposition     AgentDisposition `json:"disposition"`
	Reason          string           `json:"reason"`
	FidelityStatus  string           `json:"fidelity_status"`
	NormalizedEqual *bool            `json:"normalized_equal,omitempty"`
	ChangeCount     *int             `json:"change_count,omitempty"`
}

// EvaluateCompareResult labels a raw compare result as review_only or abstain.
// It is a pure function: no I/O. It never returns AgentUse under contract v1.
func EvaluateCompareResult(raw json.RawMessage) CompareReview {
	var result Result
	if err := json.Unmarshal(raw, &result); err != nil || result.Operation != OperationCompare {
		return abstainCompare(CompareReasonUndecodable)
	}
	if reason := compareAbstainReason(result); reason != "" {
		return abstainCompare(reason)
	}
	reason := CompareReasonUnverified
	if result.Fidelity.Level == FidelityPartial {
		reason = CompareReasonPartial
	}
	equal := result.Diff.Equal
	count := len(result.Diff.Changes)
	return CompareReview{
		Disposition:     AgentReviewOnly,
		Reason:          reason,
		FidelityStatus:  CompareFidelityUnverified,
		NormalizedEqual: &equal,
		ChangeCount:     &count,
	}
}

func compareAbstainReason(result Result) string {
	switch {
	case result.Status == ResultRejected:
		return CompareReasonRejected
	case result.Status == ResultUnsupported || result.Fidelity.Level == FidelityUnsupported:
		return CompareReasonUnsupported
	case result.Status != ResultSucceeded:
		return CompareReasonUndecodable
	case result.Diff == nil:
		return CompareReasonNoDiff
	case result.Diff.Validate() != nil:
		return CompareReasonInvalidDiff
	default:
		return ""
	}
}

func abstainCompare(reason string) CompareReview {
	return CompareReview{
		Disposition:    AgentAbstain,
		Reason:         reason,
		FidelityStatus: CompareFidelityUnverified,
	}
}
