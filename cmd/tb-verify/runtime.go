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

	"github.com/tianbot/tb-verify/internal/hostcap"
	"github.com/tianbot/tb-verify/internal/plugincheck"
	"github.com/tianbot/tb-verify/internal/pluginregistry"
	"github.com/tianbot/tb-verify/internal/session"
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
	inputs := json.RawMessage(`{"label":"模拟工作站"}`)
	switch installed.ID {
	case "org.tianbot.demo-base":
	case "org.tianbot.demo-serial":
		product, capability = "sim-serial", "sim.serial"
		inputs = json.RawMessage(`{"channel":"virtual"}`)
	default:
		return errors.New("runtime-smoke accepts only the simulated product IDs")
	}
	code, err := os.OpenRoot(installed.CodeDir)
	if err != nil {
		return err
	}
	defer code.Close()
	pkg, err := plugincheck.LoadForRun(code, target, installed.Result, product, "simulation", "fixture")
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
	run, err := manager.Start(ctx, session.Request{
		Package: pkg, PublicInputs: inputs, DeviceID: "simulated-device", HardwareRevision: "fixture",
		Connect: func(context.Context) (session.Device, error) {
			return session.Device{
				ID: "simulated-device", ProductID: product, HardwareRevision: "fixture",
				Operations: map[string]hostcap.Operation{
					capability: {Read: func(context.Context) (json.RawMessage, error) {
						return json.RawMessage(`{"simulated":true}`), nil
					}},
				},
				Stop: func(context.Context) error { return nil }, Close: func(context.Context) error { return nil },
			}, nil
		},
	})
	if err != nil {
		return err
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
