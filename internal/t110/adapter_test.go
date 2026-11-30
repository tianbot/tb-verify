package t110

import (
	"bytes"
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/tianbot/tb-verify/internal/plugincheck"
	"github.com/tianbot/tb-verify/internal/probe"
	"github.com/tianbot/tb-verify/internal/session"
)

func TestMain(tests *testing.M) {
	if len(os.Args) == 2 && os.Args[1] == "runtime-worker" {
		if err := probe.ServeRuntime(os.Stdin, os.Stdout); err != nil {
			os.Exit(1)
		}
		os.Exit(0)
	}
	if err := os.Setenv("GORACE", "atexit_sleep_ms=0"); err != nil {
		panic(err)
	}
	os.Exit(tests.Run())
}

func TestIdentity(t *testing.T) {
	const serial = "0123456789abcdef"
	for _, sample := range []struct {
		json string
		want bool
	}{
		{`{"model":"D-Robotics X5","serial":"0123456789ABCDEF"}`, true},
		{`{"compatible":"d-robotics, x5","serial":"0123456789abcdef"}`, true},
		{`{"model":"D-Robotics X5","serial":"1111111111111111"}`, false},
		{`{"model":"D-Robotics X50","serial":"0123456789abcdef"}`, false},
	} {
		if matchesIdentity(json.RawMessage(sample.json), serial) != sample.want {
			t.Errorf("unexpected identity decision for %s", sample.json)
		}
	}
}

func TestT110ReplayArchive(t *testing.T) {
	const path = "../../product-plugins/t110-rdk"
	const target = "linux/amd64"
	verified, err := plugincheck.Check(path, target)
	if err != nil {
		t.Fatal(err)
	}
	root, err := os.OpenRoot(path)
	if err != nil {
		t.Fatal(err)
	}
	defer root.Close()
	pkg, err := plugincheck.LoadForRun(root, target, verified, ProductID, "pilot", Revision)
	if err != nil {
		t.Fatal(err)
	}
	executable, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	workstation := t.TempDir()
	manager, err := session.Open(workstation, executable)
	if err != nil {
		t.Fatal(err)
	}
	for _, scenario := range []struct {
		name, branch, protocol, capture, motion, imu, voltage, source string
		cancel, cancelRead, missingVoltage, wrongTurn, noReplay       bool
	}{
		{name: "cancel pending prompt releases workstation", cancel: true},
		{name: "cancel active capture releases workstation", cancelRead: true},
		{name: "low voltage and slip", protocol: "PASS", voltage: "FAIL", source: "PASS", motion: "WARN", imu: "PASS"},
		{name: "missing voltage and wrong turn", branch: "unpublished", capture: "short-frame", protocol: "FAIL",
			missingVoltage: true, wrongTurn: true, voltage: "PENDING", source: "FAIL", motion: "FAIL", imu: "PENDING"},
		{name: "approved branch without replay opt in", branch: "feat/serial-tap-recording", capture: "missing", noReplay: true,
			protocol: "SKIP", voltage: "FAIL", source: "WARN", motion: "PENDING", imu: "PENDING"},
	} {
		t.Run(scenario.name, func(t *testing.T) {
			var raw struct {
				SSH           map[string]any
				Serial        map[string]any
				SerialDelayMS int
			}
			if err := json.Unmarshal(fixture, &raw); err != nil {
				t.Fatal(err)
			}
			if scenario.branch != "" {
				raw.SSH["source"].(map[string]any)["tianbot_core"] = map[string]string{"state": "unpushed", "branch": scenario.branch}
			}
			if scenario.missingVoltage {
				delete(raw.SSH["ros"].(map[string]any), "voltage")
			}
			if scenario.wrongTurn {
				raw.SSH["motion"].(map[string]any)["turns"].([]any)[1].(map[string]any)["odom"] = 360
			}
			if scenario.cancelRead {
				raw.SerialDelayMS = 8000
			}
			switch scenario.capture {
			case "short-frame":
				raw.Serial["down"] = "55aa020001c0c1"
			case "missing":
				raw.Serial = map[string]any{"state": "unavailable"}
			}
			data, err := json.Marshal(raw)
			if err != nil {
				t.Fatal(err)
			}
			custom := filepath.Join(t.TempDir(), "fixture.json")
			if err := os.WriteFile(custom, data, 0600); err != nil {
				t.Fatal(err)
			}
			req := session.Request{Package: pkg, HardwareRevision: Revision, Interactive: true,
				PublicInputs: json.RawMessage(`{"label":"test","replay":true}`)}
			if scenario.noReplay {
				req.PublicInputs = json.RawMessage(`{"label":"test","replay":false}`)
			}
			if err := BindFixture(pkg, Revision, &req, custom); err != nil {
				t.Fatal(err)
			}
			ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
			defer cancel()
			run, err := manager.Start(ctx, req)
			if err != nil {
				t.Fatal(err)
			}
			if scenario.cancelRead {
				ticker := time.NewTicker(10 * time.Millisecond)
				defer ticker.Stop()
				for len(run.Snapshot().Results) < 11 {
					select {
					case <-ticker.C:
					case <-ctx.Done():
						t.Fatal(ctx.Err())
					}
				}
				select {
				case <-time.After(150 * time.Millisecond):
					run.Cancel()
				case <-ctx.Done():
					t.Fatal(ctx.Err())
				}
			} else if !scenario.noReplay {
				ticker := time.NewTicker(time.Millisecond)
				defer ticker.Stop()
				for run.Snapshot().Prompt == nil {
					select {
					case <-ticker.C:
						if out := run.Snapshot(); out.State == session.Failed || out.State == session.Completed {
							t.Fatalf("finished before prompt: %+v", out)
						}
					case <-ctx.Done():
						t.Fatal(ctx.Err())
					}
				}
				if scenario.cancel {
					run.Cancel()
				} else if err := run.Answer(run.Snapshot().Prompt.ID, json.RawMessage(`{}`)); err != nil {
					t.Fatal(err)
				}
			}
			out, err := run.Wait(ctx)
			if err != nil || out.RecoveryRequired || out.Conclusion != "NOT_ELIGIBLE" {
				t.Fatalf("unexpected outcome %s (%v): %+v", out.State, err, out)
			}
			archive, err := manager.History().Load(out.RunID)
			if err != nil {
				t.Fatal(err)
			}
			artifacts, retained := 4, 17
			if scenario.cancelRead {
				artifacts, retained = 1, 11
			}
			if len(archive.Manifest.Artifacts) != artifacts || archive.Metadata.DeviceID != "t110-fixture" {
				t.Fatalf("missing fixture evidence: %+v", archive.Manifest)
			}
			checks := archive.Checks()
			if scenario.cancel || scenario.cancelRead {
				if out.State != session.Failed || !out.Cancelled || len(checks) != retained {
					t.Fatalf("expected retained pre-cancellation results, found %s and %d checks", out.State, len(checks))
				}
				return
			}
			if out.State != session.Completed || len(checks) != 20 {
				t.Fatalf("expected completed replay, found %s and %d checks", out.State, len(checks))
			}
			expected := map[string]string{"voltage": scenario.voltage, "motion": scenario.motion,
				"imu": scenario.imu, "source": scenario.source, "protocol": scenario.protocol}
			for _, check := range checks {
				if want, ok := expected[check.CheckID]; ok && check.Verdict != want {
					t.Errorf("%s: got %s, want %s", check.CheckID, check.Verdict, want)
				}
				if len(check.ArtifactIDs) != 1 {
					t.Errorf("%s is missing a reference to its adapter evidence", check.CheckID)
				}
			}
			html, err := archive.HTML()
			if err != nil || !bytes.Contains(html, []byte("t110-fixture")) ||
				!strings.Contains(string(archive.Markdown()), `NOT\_ELIGIBLE`) {
				t.Fatalf("evidence report was not rendered: %v", err)
			}
		})
	}
}
