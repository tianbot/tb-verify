package session

import (
	"bytes"
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"sync"
	"time"

	"github.com/tianbot/tb-verify/internal/evidence"
	"github.com/tianbot/tb-verify/internal/hostcap"
	"github.com/tianbot/tb-verify/internal/plugincheck"
	"github.com/tianbot/tb-verify/internal/protocol"
)

type State string

const (
	Idle       State = "Idle"
	Connecting State = "Connecting"
	Running    State = "Running"
	Stopping   State = "Stopping"
	Completed  State = "Completed"
	Failed     State = "Failed"
)

type Event struct {
	Kind          string          `json:"kind"`
	ProtocolMajor int             `json:"protocolMajor"`
	RunID         string          `json:"runId"`
	Seq           string          `json:"seq"`
	Type          string          `json:"type"`
	OccurredAt    time.Time       `json:"occurredAt"`
	StepID        string          `json:"stepId,omitempty"`
	Attempt       int             `json:"attempt,omitempty"`
	Payload       json.RawMessage `json:"payload"`
}

type Snapshot struct {
	RunID            string            `json:"runId"`
	PluginDigest     string            `json:"pluginDigest,omitempty"`
	State            State             `json:"state"`
	PlanDigest       string            `json:"planDigest,omitempty"`
	Plan             json.RawMessage   `json:"plan,omitempty"`
	Results          []json.RawMessage `json:"results"`
	Cancelled        bool              `json:"cancelled"`
	RecoveryRequired bool              `json:"recoveryRequired"`
	Error            string            `json:"error,omitempty"`
	Conclusion       string            `json:"conclusion,omitempty"`
	ConclusionReason string            `json:"conclusionReason,omitempty"`
	ArchiveError     string            `json:"archiveError,omitempty"`
	Prompt           *Prompt           `json:"prompt,omitempty"`
}

type Device struct {
	ID, ProductID, HardwareRevision string
	Operations                      map[string]hostcap.Operation
	Stop                            func(context.Context) error
	Close                           func(context.Context) error
}

type Request struct {
	Package                    plugincheck.SessionPackage
	PublicInputs               json.RawMessage
	DeviceID, HardwareRevision string
	Resources                  []string
	Connect                    func(context.Context) (Device, error)
	Interactive                bool
}

type Manager struct {
	root, executable string
	mu               sync.Mutex
	current          *Run
	history          *evidence.Store
}

type Run struct {
	id          string
	cancel      context.CancelFunc
	done        chan struct{}
	mu          sync.Mutex
	value       Snapshot
	events      []Event
	interactive bool
	reply       *promptReply
	archive     *evidence.Recorder
	archived    int
}

func (m *Manager) Current() *Run {
	m.mu.Lock()
	defer m.mu.Unlock()
	return m.current
}

func Open(root, executable string) (*Manager, error) {
	if root == "" || !filepath.IsAbs(executable) {
		return nil, errors.New("workstation root and absolute worker executable are required")
	}
	absolute, err := filepath.Abs(root)
	if err != nil {
		return nil, err
	}
	if err := os.MkdirAll(absolute, 0700); err != nil {
		return nil, err
	}
	history, err := evidence.Open(filepath.Join(absolute, "sessions"))
	if err != nil {
		return nil, err
	}
	return &Manager{root: absolute, executable: executable, history: history}, nil
}

func (m *Manager) History() *evidence.Store { return m.history }

func (m *Manager) Snapshot() Snapshot {
	m.mu.Lock()
	run := m.current
	m.mu.Unlock()
	if run == nil {
		if _, err := os.Lstat(m.marker()); !errors.Is(err, os.ErrNotExist) {
			if lock, err := m.lock(); err == nil {
				defer lock.Close()
				record, err := m.recoveryRecord()
				if !errors.Is(err, os.ErrNotExist) {
					return Snapshot{RunID: record.RunID, State: Failed, RecoveryRequired: true, Error: ErrRecoveryRequired.Error()}
				}
			}
		}
		return Snapshot{State: Idle}
	}
	return run.Snapshot()
}

func (m *Manager) Start(ctx context.Context, req Request) (*Run, error) {
	if req.DeviceID == "" || req.Connect == nil || req.Package.ID == "" || req.Package.ContentDigest == "" ||
		len(req.PublicInputs) > 64<<10 {
		return nil, errors.New("session requires a device binding, verified package and bounded public inputs")
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	req = cloneRequest(req)
	if req.HardwareRevision == "" || !slices.Contains(req.Package.HardwareRevisions, req.HardwareRevision) {
		return nil, errors.New("hardware revision is not supported by the selected product")
	}
	if err := protocol.ValidateInputs(req.Package.InputSchema, req.PublicInputs); err != nil {
		return nil, errors.New("public inputs do not match the product input schema")
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.current != nil {
		select {
		case <-m.current.done:
		default:
			return nil, ErrBusy
		}
	}
	lock, err := m.lock()
	if err != nil {
		return nil, err
	}
	id := "run-" + rand.Text()
	if err := m.reserve(RecoveryRecord{id, req.DeviceID, req.Package.ContentDigest}); err != nil {
		_ = lock.Close()
		return nil, err
	}
	archive, err := m.history.Begin(evidence.Metadata{
		RunID: id, ProductID: req.Package.ProductID, DeviceID: req.DeviceID, Revision: req.HardwareRevision,
		PluginID: req.Package.ID, PluginVersion: req.Package.Version, PluginDigest: req.Package.ContentDigest,
		BaselineDigest: evidence.Digest(req.Package.Baseline), Inputs: req.PublicInputs, Started: time.Now().UTC(),
	})
	if err != nil {
		return nil, errors.Join(errors.New("could not initialize evidence archive"), err, os.Remove(m.marker()), lock.Close())
	}
	ctx, cancel := context.WithTimeout(ctx, 10*time.Minute)
	run := &Run{id: id, cancel: cancel, done: make(chan struct{}), interactive: req.Interactive, archive: archive, value: Snapshot{
		RunID: id, PluginDigest: req.Package.ContentDigest, Results: []json.RawMessage{},
	}}
	run.transition(Connecting)
	m.current = run
	go func() {
		defer close(run.done)
		defer cancel()
		shutdown, runErr := m.execute(ctx, run, req)
		run.mu.Lock()
		if run.value.State != Stopping {
			run.transition(Stopping)
		}
		run.mu.Unlock()
		cleanupErr := shutdown.cleanup()
		if cleanupErr == nil {
			cleanupErr = os.Remove(m.marker())
		}
		run.finish(ctx.Err(), runErr, cleanupErr)
		if err := lock.Close(); err != nil {
			run.mu.Lock()
			run.value.Error = errors.Join(runErr, cleanupErr, err).Error()
			run.mu.Unlock()
		}
	}()
	return run, nil
}

type shutdown struct {
	device  Device
	once    sync.Once
	stopErr error
}

func (s *shutdown) stop() {
	s.once.Do(func() {
		if s.device.Stop != nil {
			ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
			defer cancel()
			if err := s.device.Stop(ctx); err != nil || ctx.Err() != nil {
				s.stopErr = errors.New("device stop could not be verified")
			}
		}
	})
}

func (s *shutdown) cleanup() error {
	if s == nil {
		return nil
	}
	s.stop()
	device := s.device
	var closeErr error
	if device.Close != nil {
		ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		closeErr = device.Close(ctx)
		if closeErr != nil || ctx.Err() != nil {
			closeErr = errors.New("device close could not be verified")
		}
		cancel()
	}
	if device.ID != "" && (device.Stop == nil || device.Close == nil) {
		return errors.New("device binding has incomplete shutdown callbacks")
	}
	return errors.Join(s.stopErr, closeErr)
}

func cloneRequest(req Request) Request {
	req.PublicInputs = bytes.Clone(req.PublicInputs)
	pkg := &req.Package
	pkg.InputSchema, pkg.Baseline = bytes.Clone(pkg.InputSchema), bytes.Clone(pkg.Baseline)
	pkg.Checks, pkg.RequiredChecks = slices.Clone(pkg.Checks), slices.Clone(pkg.RequiredChecks)
	pkg.HardwareRevisions = slices.Clone(pkg.HardwareRevisions)
	pkg.Requirements, req.Resources = slices.Clone(pkg.Requirements), slices.Clone(req.Resources)
	pkg.Permissions.DeviceCapabilities = slices.Clone(pkg.Permissions.DeviceCapabilities)
	pkg.Permissions.NetworkHosts = slices.Clone(pkg.Permissions.NetworkHosts)
	pkg.Permissions.HelperIDs = slices.Clone(pkg.Permissions.HelperIDs)
	pkg.HelperDigests = maps.Clone(pkg.HelperDigests)
	return req
}

func (r *Run) Snapshot() Snapshot {
	r.mu.Lock()
	defer r.mu.Unlock()
	out := r.value
	if out.Prompt != nil {
		prompt := *out.Prompt
		prompt.Body = bytes.Clone(prompt.Body)
		out.Prompt = &prompt
	}
	out.Plan = bytes.Clone(out.Plan)
	out.Results = make([]json.RawMessage, len(r.value.Results))
	for index, result := range r.value.Results {
		out.Results[index] = bytes.Clone(result)
	}
	return out
}

func (r *Run) Events(after uint64) []Event {
	r.mu.Lock()
	defer r.mu.Unlock()
	if after >= uint64(len(r.events)) {
		return nil
	}
	out := slices.Clone(r.events[after:])
	for index := range out {
		out[index].Payload = bytes.Clone(out[index].Payload)
	}
	return out
}

func (r *Run) Wait(ctx context.Context) (Snapshot, error) {
	select {
	case <-r.done:
		return r.Snapshot(), nil
	case <-ctx.Done():
		return r.Snapshot(), ctx.Err()
	}
}

func (r *Run) Cancel() bool {
	r.mu.Lock()
	defer r.mu.Unlock()
	switch r.value.State {
	case Connecting, Running:
		r.value.Cancelled = true
		r.transition(Stopping)
		r.cancel()
		return true
	case Stopping:
		return r.value.Cancelled
	default:
		return false
	}
}

func (r *Run) transition(state State) {
	r.value.State = state
	r.record("run.state_changed", "", statePayload(r.value))
}

func nextSequence(count int) string { return strconv.Itoa(count + 1) }

func (r *Run) record(kind, stepID string, payload json.RawMessage) {
	attempt := 0
	if stepID != "" {
		attempt = 1
	}
	r.events = append(r.events, Event{
		Kind: "event", ProtocolMajor: 1, RunID: r.id, Seq: nextSequence(len(r.events)),
		Type: kind, OccurredAt: time.Now().UTC(), StepID: stepID, Attempt: attempt, Payload: bytes.Clone(payload),
	})
}

func (m *Manager) execute(ctx context.Context, r *Run, req Request) (*shutdown, error) {
	if err := r.checkpoint(); err != nil {
		return nil, err
	}
	plan, err := m.prepare(ctx, req.Package, req.PublicInputs)
	if err != nil {
		return nil, err
	}
	steps, err := validatePlan(plan, req.Package, req.Resources)
	if err != nil {
		return nil, err
	}
	if err := r.archive.Plan(plan); err != nil {
		return nil, fmt.Errorf("archive frozen plan: %w", err)
	}
	r.mu.Lock()
	if err := ctx.Err(); err != nil {
		r.mu.Unlock()
		return nil, err
	}
	r.value.Plan, r.value.PlanDigest = plan, fmt.Sprintf("%x", sha256.Sum256(plan))
	r.record("run.plan_frozen", "", marshal(r.value.PlanDigest))
	r.mu.Unlock()
	if err := r.checkpoint(); err != nil {
		return nil, err
	}
	device, err := req.Connect(ctx)
	safety := &shutdown{device: device}
	stopOnCancel := context.AfterFunc(ctx, safety.stop)
	defer stopOnCancel()
	if err != nil || device.ID != req.DeviceID || device.ProductID != req.Package.ProductID ||
		device.HardwareRevision != req.HardwareRevision || device.Stop == nil || device.Close == nil {
		return safety, errors.New("device identity or connection could not be verified")
	}
	device.Operations = maps.Clone(device.Operations)
	for _, requirement := range req.Package.Requirements {
		if device.Operations[requirement.ID].Read == nil {
			return safety, fmt.Errorf("required capability %q is unavailable on the device", requirement.ID)
		}
	}
	r.mu.Lock()
	if err := ctx.Err(); err != nil {
		r.mu.Unlock()
		return safety, err
	}
	r.transition(Running)
	r.mu.Unlock()
	gateway := hostcap.Gateway{
		Handle: "device-" + rand.Text(), Permissions: req.Package.Permissions,
		Operations: device.Operations, HelperDigests: req.Package.HelperDigests,
	}
	previous := []json.RawMessage{}
	total := 0
	for _, item := range steps {
		checks, err := m.executeStep(ctx, r, req.Package, gateway, safety, item, previous)
		if err != nil {
			return safety, err
		}
		for _, check := range checks {
			total += len(check)
		}
		if total > 512<<10 {
			r.mu.Lock()
			r.record("step.state_changed", item.ID, stepState("ERROR"))
			r.mu.Unlock()
			return safety, errors.New("session results exceed retention limit")
		}
		r.mu.Lock()
		if err := ctx.Err(); err != nil {
			r.record("step.state_changed", item.ID, stepState(stepFailure(err)))
			r.mu.Unlock()
			return safety, err
		}
		previous = append(previous, checks...)
		r.value.Results = previous
		r.record("step.state_changed", item.ID, stepState("SUCCEEDED"))
		r.mu.Unlock()
		if err := r.checkpoint(); err != nil {
			return safety, err
		}
	}
	return safety, nil
}

func marshal(value any) json.RawMessage {
	data, err := json.Marshal(value)
	if err != nil {
		panic(err)
	}
	return data
}
