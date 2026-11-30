package session

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"slices"
	"strconv"
	"time"

	"github.com/tianbot/tb-verify/internal/hostcap"
	"github.com/tianbot/tb-verify/internal/plugincheck"
	"github.com/tianbot/tb-verify/internal/probe"
	"github.com/tianbot/tb-verify/internal/protocol"
	"github.com/tianbot/tb-verify/internal/worker"
)

func (m *Manager) DescribeForm(ctx context.Context, pkg plugincheck.SessionPackage) (json.RawMessage, error) {
	describeCtx, cancel := context.WithTimeout(ctx, 5*time.Second)
	described, err := probe.RunRuntime(describeCtx, m.executable, call(pkg, "describe", json.RawMessage(`null`)), nil)
	cancel()
	if err != nil {
		return nil, fmt.Errorf("describe plugin: %w", err)
	}
	if err := protocol.Validate("PluginDescriptor", described); err != nil {
		return nil, err
	}
	var descriptor struct {
		ID       string
		Products []struct {
			ID             string
			RequiredChecks []string
			Form           json.RawMessage
		}
	}
	if err := json.Unmarshal(described, &descriptor); err != nil {
		return nil, err
	}
	if descriptor.ID != pkg.ID {
		return nil, errors.New("descriptor disagrees with plugin identity")
	}
	var form json.RawMessage
	for _, product := range descriptor.Products {
		if product.ID == pkg.ProductID {
			if !slices.Equal(slices.Sorted(slices.Values(product.RequiredChecks)), slices.Sorted(slices.Values(pkg.RequiredChecks))) {
				return nil, errors.New("descriptor disagrees with required product checks")
			}
			if form != nil {
				return nil, errors.New("descriptor repeats the selected product")
			}
			form = product.Form
		}
	}
	if form == nil {
		return nil, errors.New("descriptor must contain the selected product once")
	}
	return form, nil
}

func (m *Manager) prepare(ctx context.Context, pkg plugincheck.SessionPackage, inputs json.RawMessage) (json.RawMessage, error) {
	if _, err := m.DescribeForm(ctx, pkg); err != nil {
		return nil, err
	}
	capabilities := make(map[string]string, len(pkg.Requirements))
	for _, capability := range pkg.Requirements {
		capabilities[capability.ID] = strconv.Itoa(capability.Major) + ".0"
	}
	input := marshal(struct {
		ProductID          string            `json:"productId"`
		Inputs             json.RawMessage   `json:"inputs"`
		Baseline           json.RawMessage   `json:"baseline"`
		CapabilityVersions map[string]string `json:"capabilityVersions"`
	}{pkg.ProductID, inputs, pkg.Baseline, capabilities})
	planCtx, cancel := context.WithTimeout(ctx, 5*time.Second)
	defer cancel()
	plan, err := probe.RunRuntime(planCtx, m.executable, call(pkg, "plan", input), nil)
	if err != nil {
		return nil, fmt.Errorf("prepare plan: %w", err)
	}
	return plan, nil
}

func (m *Manager) executeStep(ctx context.Context, r *Run, pkg plugincheck.SessionPackage,
	gateway hostcap.Gateway, safety *shutdown, item step, previous []json.RawMessage) (checks []json.RawMessage, err error) {
	ctx, cancel := context.WithTimeout(ctx, time.Duration(item.TimeoutMS)*time.Millisecond)
	gateway.Capture = func(capability string, value json.RawMessage) (string, error) {
		return r.archive.Capture(item.ID, "raw", capability, value, nil)
	}
	stopOnDeadline := context.AfterFunc(ctx, safety.stop)
	started := false
	defer func() {
		stopOnDeadline()
		if err == nil && ctx.Err() != nil {
			checks, err = nil, ctx.Err()
		}
		cancel()
		if started && err != nil {
			r.mu.Lock()
			r.record("step.state_changed", item.ID, stepState(stepFailure(err)))
			r.mu.Unlock()
		}
	}()
	r.mu.Lock()
	if err := ctx.Err(); err != nil {
		r.mu.Unlock()
		return nil, err
	}
	r.record("step.state_changed", item.ID, stepState("RUNNING"))
	started = true
	r.mu.Unlock()
	input := marshal(struct {
		RunID           string            `json:"runId"`
		Step            json.RawMessage   `json:"step"`
		Attempt         int               `json:"attempt"`
		DeviceHandle    string            `json:"deviceHandle"`
		PreviousResults []json.RawMessage `json:"previousResults"`
	}{r.id, item.raw, 1, gateway.Handle, previous})
	result, err := probe.RunRuntime(ctx, m.executable, call(pkg, "execute", input),
		func(ctx context.Context, method string, data json.RawMessage) (json.RawMessage, error) {
			return r.hostCall(ctx, gateway, item, method, data)
		})
	if err != nil {
		return nil, fmt.Errorf("execute step %q: %w", item.ID, err)
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	return checkResults(result, item, r.archive.Has)
}

func (r *Run) hostCall(ctx context.Context, gateway hostcap.Gateway, item step, method string, data json.RawMessage) (json.RawMessage, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	switch method {
	case "host.prompt":
		return r.ask(ctx, item.ID, data)
	case "host.device.invoke":
		return gateway.Invoke(ctx, item.RequiredCapabilities, data)
	case "host.artifacts.saveJson":
		if err := protocol.Validate("HostSaveJsonInput", data); err != nil {
			return nil, err
		}
		var input struct {
			Name        string
			Data        json.RawMessage
			DerivedFrom []string
		}
		if err := json.Unmarshal(data, &input); err != nil {
			return nil, err
		}
		id, err := r.archive.Capture(item.ID, "derived", input.Name, input.Data, input.DerivedFrom)
		if err != nil {
			return nil, err
		}
		return marshal(id), nil
	case "host.cancelled":
		if err := protocol.Validate("HostCancelledInput", data); err != nil {
			return nil, err
		}
		return json.RawMessage(`false`), nil
	case "host.progress", "host.log":
		if len(data) > 4096 {
			return nil, errors.New("host event exceeds limit")
		}
		def := "HostProgressInput"
		if method == "host.log" {
			def = "HostLogInput"
		}
		if err := protocol.Validate(def, data); err != nil {
			return nil, err
		}
		r.mu.Lock()
		defer r.mu.Unlock()
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		r.record(method, item.ID, data)
		return json.RawMessage(`null`), nil
	default:
		return nil, hostcap.ErrDenied
	}
}

func stepState(state string) json.RawMessage {
	return marshal(struct {
		State string `json:"state"`
	}{state})
}

func stepFailure(err error) string {
	switch {
	case errors.Is(err, context.DeadlineExceeded):
		return "TIMED_OUT"
	case errors.Is(err, context.Canceled):
		return "CANCELLED"
	default:
		return "ERROR"
	}
}

func call(pkg plugincheck.SessionPackage, method string, input json.RawMessage) worker.Call {
	return worker.Call{Method: method, Entry: pkg.Entry, Source: pkg.Source, Input: input}
}
