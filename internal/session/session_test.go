package session

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/tianbot/tb-verify/internal/hostcap"
	"github.com/tianbot/tb-verify/internal/plugincheck"
	"github.com/tianbot/tb-verify/internal/probe"
	"github.com/tianbot/tb-verify/internal/protocol"
)

const fixture = "../../product-plugins/sim-base"

func TestMain(tests *testing.M) {
	if len(os.Args) == 2 && os.Args[1] == "runtime-worker" {
		if marker := os.Getenv("TB_VERIFY_TEST_CRASH_MARKER"); marker != "" {
			if _, err := os.Stat(marker); err == nil {
				os.Exit(13)
			}
		}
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

func localManager(t *testing.T, root string) *Manager {
	t.Helper()
	executable, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	manager, err := Open(root, executable)
	if err != nil {
		t.Fatal(err)
	}
	return manager
}

func testPackage(t *testing.T) plugincheck.SessionPackage {
	t.Helper()
	result, err := plugincheck.Check(fixture, "linux/amd64")
	if err != nil {
		t.Fatal(err)
	}
	root, err := os.OpenRoot(fixture)
	if err != nil {
		t.Fatal(err)
	}
	defer root.Close()
	pkg, err := plugincheck.LoadForRun(root, "linux/amd64", result, "sim-base", "simulation", "fixture")
	if err != nil {
		t.Fatal(err)
	}
	return pkg
}

func testDevice() Device {
	return Device{
		ID:               "fixture",
		ProductID:        "sim-base",
		HardwareRevision: "fixture",
		Stop:             func(context.Context) error { return nil },
		Close:            func(context.Context) error { return nil },
		Operations: map[string]hostcap.Operation{"sim.base": {
			Read: func(context.Context) (json.RawMessage, error) { return json.RawMessage(`{"label":"reply"}`), nil },
		}},
	}
}

func request(pkg plugincheck.SessionPackage, device Device) Request {
	return Request{
		Package: pkg, DeviceID: device.ID, HardwareRevision: "fixture", PublicInputs: json.RawMessage(`{"label":"public"}`),
		Connect: func(context.Context) (Device, error) { return device, nil },
	}
}

func wait(t *testing.T, run *Run) Snapshot {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	snapshot, err := run.Wait(ctx)
	if err != nil {
		t.Fatalf("wait: %v (%+v)", err, snapshot)
	}
	return snapshot
}

func start(t *testing.T, manager *Manager, req Request) *Run {
	t.Helper()
	run, err := manager.Start(context.Background(), req)
	if err != nil {
		t.Fatal(err)
	}
	return run
}

const invoke = `const sample = await host.device.invoke({handle: input.deviceHandle, capability:"sim.base", operation:"read", params:null, timeoutMs:1000});
  const message: string = sample.value.label;`

func TestSessionRoundTripAndEvents(t *testing.T) {
	manager := localManager(t, t.TempDir())
	if manager.Snapshot().State != Idle {
		t.Fatal("workstation did not start idle")
	}
	pkg := testPackage(t)
	pkg.Source = strings.Replace(pkg.Source, `const message: string = await Promise.resolve(input.step.params.label);`, invoke, 1)
	pkg.Source = strings.Replace(pkg.Source, "artifactIds: []", `artifactIds: [await host.artifacts.saveJson({
		name:"derived", data:{message}, derivedFrom:sample.artifactIds
	})]`, 1)
	run := start(t, manager, request(pkg, testDevice()))
	snapshot := wait(t, run)
	if snapshot.State != Completed || snapshot.Cancelled || snapshot.PlanDigest == "" ||
		len(snapshot.Results) != 1 || !bytes.Contains(snapshot.Results[0], []byte(`"message":"reply"`)) {
		t.Fatalf("unexpected completion: %+v", snapshot)
	}
	if run.Cancel() {
		t.Fatal("completion can no longer be cancelled")
	}
	var states []State
	var progress bool
	for index, event := range run.Events(0) {
		if event.Seq != strconv.Itoa(index+1) || event.RunID != snapshot.RunID {
			t.Fatalf("sequence broken: %+v", event)
		}
		if err := protocol.Validate("Event", marshal(event)); err != nil {
			t.Fatal(err)
		}
		if event.Type == "run.state_changed" {
			var payload struct{ State State }
			if err := json.Unmarshal(event.Payload, &payload); err != nil {
				t.Fatal(err)
			}
			states = append(states, payload.State)
		}
		if event.Type == "host.progress" {
			progress = bytes.Contains(event.Payload, []byte(`"reply"`))
		}
	}
	if !progress || !slices.Equal(states, []State{Connecting, Running, Stopping, Completed}) {
		t.Fatalf("states=%v progress=%v", states, progress)
	}
	if _, err := os.Stat(manager.marker()); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("lease survived completion: %v", err)
	}
	archive, err := manager.History().Load(snapshot.RunID)
	if err != nil || len(archive.Manifest.Artifacts) != 2 || len(archive.Checks()[0].References()) != 1 {
		t.Fatalf("archive: %+v %v", archive, err)
	}
}

func TestArchiveFailureClosesDevice(t *testing.T) {
	root := t.TempDir()
	manager := localManager(t, root)
	device := testDevice()
	stopped := false
	device.Stop = func(context.Context) error { stopped = true; return nil }
	device.Close = func(context.Context) error {
		entries, err := manager.History().List()
		if err == nil && len(entries) == 1 {
			path := filepath.Join(root, "sessions", entries[0].Metadata.RunID, "results.json")
			if err = os.Remove(path); err == nil {
				err = os.Mkdir(path, 0700)
			}
		}
		return err
	}
	final := wait(t, start(t, manager, request(testPackage(t), device)))
	if !stopped || final.State != Failed || final.RecoveryRequired || final.ArchiveError == "" {
		t.Fatalf("did not expose archive failure after safe stop: %+v", final)
	}
}

func TestCancellationRevokesOutputAndHoldsLeaseThroughClose(t *testing.T) {
	root := t.TempDir()
	manager, peer := localManager(t, root), localManager(t, root)
	pkg := testPackage(t)
	pkg.Source = strings.Replace(pkg.Source, `const message: string = await Promise.resolve(input.step.params.label);`, invoke, 1)
	pkg.Source = strings.Replace(pkg.Source, "timeoutMs: 1000", "timeoutMs: 5000", 1)
	entered, returned := make(chan struct{}), make(chan struct{})
	cleanup, released := make(chan struct{}), make(chan struct{})
	device := testDevice()
	device.Operations["sim.base"] = hostcap.Operation{Read: func(ctx context.Context) (json.RawMessage, error) {
		close(entered)
		<-ctx.Done()
		<-cleanup
		close(returned)
		return json.RawMessage(`{"label":"late"}`), nil
	}}
	device.Stop = func(ctx context.Context) error {
		close(cleanup)
		select {
		case <-released:
			return nil
		case <-ctx.Done():
			return ctx.Err()
		}
	}
	req := request(pkg, device)
	run := start(t, manager, req)
	await(t, entered)
	if !run.Cancel() || !run.Cancel() || run.Snapshot().State != Stopping {
		t.Fatal("cancellation was not applied idempotently")
	}
	await(t, returned)
	await(t, cleanup)
	if _, err := peer.Start(context.Background(), req); !errors.Is(err, ErrBusy) {
		t.Fatalf("another manager acquired the active lease: %v", err)
	}
	close(released)
	out := wait(t, run)
	if out.State != Failed || !out.Cancelled || out.RecoveryRequired || len(out.Results) != 0 {
		t.Fatalf("cancel result: %+v", out)
	}
	if got := wait(t, start(t, peer, request(testPackage(t), testDevice()))); got.State != Completed {
		t.Fatalf("successor session failed: %+v", got)
	}
}

func await(t *testing.T, channel <-chan struct{}) {
	t.Helper()
	select {
	case <-channel:
	case <-time.After(5 * time.Second):
		t.Fatal("expected lifecycle signal")
	}
}

func TestDeniedTimeoutAndProcessCrashReleaseLease(t *testing.T) {
	manager := localManager(t, t.TempDir())
	crashMarker := filepath.Join(t.TempDir(), "crash")
	t.Setenv("TB_VERIFY_TEST_CRASH_MARKER", crashMarker)
	for _, scenario := range []struct{ name, action, expected string }{
		{"denied", strings.Replace(invoke, "input.deviceHandle", `"foreign-device"`, 1), "host capability denied"},
		{"timeout", `for (;;) {} const message = "late";`, "context deadline exceeded"},
		{"crash", "", "worker handshake"},
	} {
		t.Run(scenario.name, func(t *testing.T) {
			pkg := testPackage(t)
			device := testDevice()
			req := request(pkg, device)
			if scenario.name == "crash" {
				req.Connect = func(context.Context) (Device, error) {
					return device, os.WriteFile(crashMarker, nil, 0600)
				}
				defer os.Remove(crashMarker)
			} else {
				req.Package.Source = strings.Replace(pkg.Source, `const message: string = await Promise.resolve(input.step.params.label);`, scenario.action, 1)
				if scenario.name == "timeout" {
					req.Package.Source = strings.Replace(req.Package.Source, "timeoutMs: 1000", "timeoutMs: 250", 1)
				}
			}
			out := wait(t, start(t, manager, req))
			if out.State != Failed || out.RecoveryRequired || len(out.Results) != 0 || !strings.Contains(out.Error, scenario.expected) {
				t.Fatalf("failure result: %+v", out)
			}
			if _, err := os.Stat(manager.marker()); !errors.Is(err, os.ErrNotExist) {
				t.Fatalf("lease survived %s: %v", scenario.name, err)
			}
		})
	}
	if out := wait(t, start(t, manager, request(testPackage(t), testDevice()))); out.State != Completed {
		t.Fatalf("successor session failed: %+v", out)
	}
}

func TestFailedStopRequiresVerifiedRecoveryAcrossManagers(t *testing.T) {
	root := t.TempDir()
	manager := localManager(t, root)
	pkg, device := testPackage(t), testDevice()
	closed := false
	device.Stop = func(context.Context) error { return errors.New("not confirmed") }
	device.Close = func(context.Context) error { closed = true; return nil }
	out := wait(t, start(t, manager, request(pkg, device)))
	if out.State != Failed || !out.RecoveryRequired || !closed {
		t.Fatalf("expected persisted stop uncertainty: %+v", out)
	}
	reopened := localManager(t, root)
	if snapshot := reopened.Snapshot(); snapshot.RunID != out.RunID || !snapshot.RecoveryRequired {
		t.Fatalf("reopened workstation lost recovery state: %+v", snapshot)
	}
	ready := request(pkg, testDevice())
	if _, err := reopened.Start(context.Background(), ready); !errors.Is(err, ErrRecoveryRequired) {
		t.Fatalf("unsafe restart: %v", err)
	}
	if err := reopened.Recover(context.Background(), func(context.Context, RecoveryRecord) error {
		return errors.New("still unsafe")
	}); !errors.Is(err, ErrRecoveryRequired) {
		t.Fatalf("unsafe recovery: %v", err)
	}
	if err := reopened.Recover(context.Background(), func(_ context.Context, record RecoveryRecord) error {
		if record.RunID != out.RunID || record.DeviceID != device.ID || record.PluginDigest != pkg.ContentDigest {
			return errors.New("recovery record lost the device or plugin binding")
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	if out := wait(t, start(t, reopened, ready)); out.State != Completed {
		t.Fatalf("run after verified recovery: %+v", out)
	}
}

func TestInvalidPlanDoesNotConnect(t *testing.T) {
	pkg := testPackage(t)
	pkg.Source = strings.Replace(pkg.Source, `dependsOn: []`, `dependsOn: ["identity"]`, 1)
	req := request(pkg, testDevice())
	req.Connect = func(context.Context) (Device, error) { return Device{}, errors.New("unexpected connection") }
	out := wait(t, start(t, localManager(t, t.TempDir()), req))
	if out.State != Failed || !strings.Contains(out.Error, "dependency cycle") {
		t.Fatalf("cycle was not rejected before connecting: %+v", out)
	}
}

func TestMismatchedDeviceIsClosedBeforeExecution(t *testing.T) {
	pkg, device := testPackage(t), testDevice()
	device.HardwareRevision = "unexpected"
	closed := false
	device.Close = func(context.Context) error { closed = true; return nil }
	out := wait(t, start(t, localManager(t, t.TempDir()), request(pkg, device)))
	if out.State != Failed || out.RecoveryRequired || !closed || len(out.Results) != 0 ||
		!strings.Contains(out.Error, "device identity") {
		t.Fatalf("mismatched connection was not safely rejected: %+v", out)
	}
}
