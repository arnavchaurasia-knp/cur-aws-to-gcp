package jobs

import (
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
	"sort"
	"strings"
	"testing"
)

const passthroughReasonsJSON = "../../skill/aws-gcp-cost-projection/data/passthrough_reasons.json"

func jsonIntentionalReasons(t *testing.T) []string {
	t.Helper()
	raw, err := os.ReadFile(passthroughReasonsJSON)
	if err != nil {
		t.Fatalf("read %s: %v", passthroughReasonsJSON, err)
	}
	var doc struct {
		Reasons map[string]struct {
			Kind string `json:"kind"`
		} `json:"reasons"`
	}
	if err := json.Unmarshal(raw, &doc); err != nil {
		t.Fatal(err)
	}
	var out []string
	for k, v := range doc.Reasons {
		if v.Kind == "intentional" {
			out = append(out, k)
		}
	}
	sort.Strings(out)
	return out
}

// The Go list is the gate's exemption set; it must equal the JSON enum's
// kind="intentional" entries (single source of truth lives in the JSON).
func TestIntentionalPassthroughReasonsMatchJSON(t *testing.T) {
	want := jsonIntentionalReasons(t)
	got := append([]string(nil), intentionalPassthroughReasons...)
	sort.Strings(got)
	if strings.Join(got, ",") != strings.Join(want, ",") {
		t.Fatalf("intentionalPassthroughReasons drifted from %s\n go:   %v\n json: %v", passthroughReasonsJSON, got, want)
	}
}

func TestIllegalPassthroughGateSQLStructure(t *testing.T) {
	cnt := illegalPassthroughCountSQL()
	keys := illegalPassthroughKeysSQL()
	where := illegalPassthroughWhere()
	if !strings.Contains(cnt, where) || !strings.Contains(keys, where) {
		t.Fatal("count and key-listing SQL must share the same WHERE predicate")
	}
	if strings.Contains(where, "<> 'unit_model_mismatch'") {
		t.Fatal("ad-hoc unit_model_mismatch exemption must be gone (superseded by reason list)")
	}
	for _, r := range jsonIntentionalReasons(t) {
		if !strings.Contains(where, "'"+r+"'") {
			t.Errorf("intentional reason %q missing from gate SQL", r)
		}
	}
	// Defect reasons must NOT be exempted.
	raw, _ := os.ReadFile(passthroughReasonsJSON)
	var doc struct {
		Reasons map[string]struct {
			Kind string `json:"kind"`
		} `json:"reasons"`
	}
	_ = json.Unmarshal(raw, &doc)
	for k, v := range doc.Reasons {
		if v.Kind == "defect" && strings.Contains(where, "'"+k+"'") {
			t.Errorf("defect reason %q must not be exempt", k)
		}
	}
	if !strings.Contains(where, "NULLIF(TRIM(m.passthrough_reason), '')") {
		t.Error("NULL/empty reasons must be treated as flagged")
	}
	if !strings.Contains(where, "c.is_workload") {
		t.Error("gate must keep the is_workload exclusion")
	}
	// Phase 3 wiring.
	found := false
	for _, ph := range phaseSpecs(".csv") {
		if ph.CheckName == "no_illegal_passthroughs" {
			found = true
			if ph.CheckSQL != cnt || ph.CheckKeysSQL != keys {
				t.Error("phase 3 must use the shared gate SQL builders")
			}
		}
	}
	if !found {
		t.Fatal("no_illegal_passthroughs phase not found")
	}
}

// The retry prompt builder is part of the rendered orchestrator; it must
// compile as Python and carry the unified protocol wording.
func TestReviewRetryPromptRendered(t *testing.T) {
	rendered, err := renderOrchestrator(".csv")
	if err != nil {
		t.Fatal(err)
	}
	for _, s := range []string{"_build_review_retry_prompt", "_gate_rows", "check_keys_sql",
		"Read-only inspection is allowed", "ONLY from the row's own gcp_region"} {
		if !strings.Contains(rendered, s) {
			t.Errorf("rendered orchestrator missing %q", s)
		}
	}
	py, err := exec.LookPath("python3")
	if err != nil {
		t.Skip("python3 not available")
	}
	p := filepath.Join(t.TempDir(), "run_all_rendered.py")
	if err := os.WriteFile(p, []byte(rendered), 0o644); err != nil {
		t.Fatal(err)
	}
	if out, err := exec.Command(py, "-c", "import sys; compile(open(sys.argv[1]).read(), sys.argv[1], 'exec')", p).CombinedOutput(); err != nil {
		t.Fatalf("rendered orchestrator does not compile: %s", out)
	}
}

// TestDumpIllegalPassthroughSQL writes the real gate SQL (count + keys) to the
// JSON file named by PASSTHROUGH_GATE_SQL_OUT. tests/test_auto_review_gate_parity.py
// runs it to execute the Go gate SQL on a DuckDB fixture. No-op otherwise.
func TestDumpIllegalPassthroughSQL(t *testing.T) {
	out := os.Getenv("PASSTHROUGH_GATE_SQL_OUT")
	if out == "" {
		t.Skip("PASSTHROUGH_GATE_SQL_OUT not set")
	}
	b, _ := json.Marshal(map[string]string{
		"count_sql": illegalPassthroughCountSQL(),
		"keys_sql":  illegalPassthroughKeysSQL(),
	})
	if err := os.WriteFile(out, b, 0o644); err != nil {
		t.Fatal(err)
	}
}
