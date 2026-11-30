package session

import (
	"bytes"
	"encoding/json"
	"strings"
	"testing"
	"time"
)

func TestInteractivePrompt(t *testing.T) {
	for _, scenario := range []struct {
		name, purpose, timeout string
		interactive            bool
	}{
		{"answer", "observation", "5000", true},
		{"cancel", "observation", "5000", true},
		{"expire", "observation", "100", true},
		{"headless", "observation", "5000", false},
		{"safety", "safety_confirmation", "5000", true},
	} {
		t.Run(scenario.name, func(t *testing.T) {
			manager := localManager(t, t.TempDir())
			pkg := testPackage(t)
			pkg.Source = strings.Replace(pkg.Source, "timeoutMs: 1000", "timeoutMs: 8000", 1)
			pkg.Source = strings.Replace(pkg.Source, `const message: string = await Promise.resolve(input.step.params.label);`,
				`const response = await host.prompt({purpose: "`+scenario.purpose+`", title:"Verify", body:{schemaVersion:1,blocks:[]},timeoutMs:`+scenario.timeout+`});
				 const message = response.values.confirmed;`, 1)
			req := request(pkg, testDevice())
			req.Interactive = scenario.interactive
			run := start(t, manager, req)
			if scenario.name == "answer" || scenario.name == "cancel" {
				deadline := time.Now().Add(5 * time.Second)
				prompt := run.Snapshot().Prompt
				for prompt == nil && time.Now().Before(deadline) {
					time.Sleep(time.Millisecond)
					prompt = run.Snapshot().Prompt
				}
				if prompt == nil || manager.Current() != run || len(run.Events(1)) == 0 {
					t.Fatalf("unable to attach to pending prompt: %+v", run.Snapshot())
				}
				values := json.RawMessage(`{"confirmed":"operator confirmed"}`)
				if err := run.Answer("expired-prompt", values); err == nil {
					t.Fatal("accepted wrong prompt ID")
				}
				if scenario.name == "cancel" {
					run.Cancel()
				} else if err := run.Answer(prompt.ID, values); err != nil {
					t.Fatal(err)
				}
				if err := run.Answer(prompt.ID, values); err == nil {
					t.Fatal("accepted a stale answer")
				}
			}
			final := wait(t, run)
			if final.Prompt != nil || final.RecoveryRequired || final.Conclusion != "NOT_ELIGIBLE" {
				t.Fatalf("unexpected shutdown: %+v", final)
			}
			if scenario.name == "answer" {
				if final.State != Completed || len(final.Results) != 1 || !bytes.Contains(final.Results[0], []byte("operator confirmed")) {
					t.Fatalf("missing operator answer: %+v", final)
				}
			} else if final.State != Failed || len(final.Results) != 0 {
				t.Fatalf("expected interrupted run: %+v", final)
			}
		})
	}
}
