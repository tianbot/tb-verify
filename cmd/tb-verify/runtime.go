package main

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"os"
	"os/signal"
	"path/filepath"
	"runtime"
	"time"

	"github.com/tianbot/tb-verify/internal/hostcap"
	"github.com/tianbot/tb-verify/internal/plugincheck"
	"github.com/tianbot/tb-verify/internal/pluginregistry"
	"github.com/tianbot/tb-verify/internal/session"
	"github.com/tianbot/tb-verify/internal/t110"
)

func runtimeSmoke(source string, output io.Writer) error {
	root, err := os.MkdirTemp("", "tb-verify-runtime-smoke-")
	if err != nil {
		return err
	}
	defer os.RemoveAll(root)
	target := runtime.GOOS + "/" + runtime.GOARCH
	registry, err := pluginregistry.Open(filepath.Join(root, "plugins"), target)
	if err != nil {
		return err
	}
	installed, err := registry.Install(source)
	if err != nil {
		return err
	}
	product, capability := "sim-base", "sim.base"
	baseline, revision := "simulation", "fixture"
	inputs := json.RawMessage(`{"label":"模拟工作站"}`)
	switch installed.ID {
	case "org.tianbot.demo-base":
	case "org.tianbot.demo-serial":
		product, capability = "sim-serial", "sim.serial"
		inputs = json.RawMessage(`{"channel":"virtual"}`)
	case t110.PluginID:
		product, baseline, revision = t110.ProductID, "pilot", t110.Revision
		inputs = json.RawMessage(`{"label":"T110 合成回放","replay":true}`)
	default:
		return errors.New("runtime-smoke accepts only products with a synthetic adapter")
	}
	code, err := os.OpenRoot(installed.CodeDir)
	if err != nil {
		return err
	}
	defer code.Close()
	pkg, err := plugincheck.LoadForRun(code, target, installed.Result, product, baseline, revision)
	if err != nil {
		return err
	}
	executable, err := os.Executable()
	if err != nil {
		return err
	}
	manager, err := session.Open(filepath.Join(root, "workstation"), executable)
	if err != nil {
		return err
	}
	ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt)
	defer cancel()
	request := session.Request{
		Package: pkg, PublicInputs: inputs, DeviceID: "simulated-device", HardwareRevision: revision,
		Connect: func(ctx context.Context) (session.Device, error) {
			return simulationDevice(ctx, pkg, capability, revision)
		},
	}
	if installed.ID == t110.PluginID {
		request.Interactive = true
		if err := t110.BindFixture(pkg, revision, &request, ""); err != nil {
			return err
		}
	}
	run, err := manager.Start(ctx, request)
	if err != nil {
		return err
	}
	if request.Interactive {
		ticker := time.NewTicker(10 * time.Millisecond)
		defer ticker.Stop()
		for range ticker.C {
			snapshot := run.Snapshot()
			if snapshot.State == session.Completed || snapshot.State == session.Failed {
				break
			}
			if snapshot.Prompt != nil {
				if err := run.Answer(snapshot.Prompt.ID, json.RawMessage(`{}`)); err != nil {
					run.Cancel()
				}
				break
			}
		}
	}
	snapshot, err := run.Wait(context.Background())
	if err != nil {
		return err
	}
	if err := json.NewEncoder(output).Encode(struct {
		Session session.Snapshot `json:"session"`
		Events  []session.Event  `json:"events"`
	}{snapshot, run.Events(0)}); err != nil {
		return err
	}
	if snapshot.State != session.Completed {
		return errors.New("simulated runtime did not complete")
	}
	return nil
}

func bindSimulation(pkg plugincheck.SessionPackage, revision string, req *session.Request) error {
	if len(pkg.Requirements) != 1 || (pkg.Requirements[0].ID != "sim.base" && pkg.Requirements[0].ID != "sim.serial") {
		return errors.New("所选插件需要当前工作站未配置的设备适配器")
	}
	req.DeviceID = "simulated-device"
	req.Connect = func(ctx context.Context) (session.Device, error) {
		return simulationDevice(ctx, pkg, pkg.Requirements[0].ID, revision)
	}
	return nil
}

func simulationDevice(ctx context.Context, pkg plugincheck.SessionPackage, capability, revision string) (session.Device, error) {
	return session.Device{
		ID: "simulated-device", ProductID: pkg.ProductID, HardwareRevision: revision,
		Operations: map[string]hostcap.Operation{
			capability: {Read: func(ctx context.Context) (json.RawMessage, error) {
				return json.RawMessage(`{"simulated":true}`), ctx.Err()
			}},
		},
		Stop: func(context.Context) error { return nil }, Close: func(context.Context) error { return nil },
	}, ctx.Err()
}
