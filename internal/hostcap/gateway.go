package hostcap

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"slices"
	"time"

	"github.com/tianbot/tb-verify/internal/protocol"
)

type Requirement struct {
	ID    string
	Major int
}

type Permissions struct {
	DeviceCapabilities []string
	NetworkHosts       []string
	HelperIDs          []string
}

var ErrDenied = errors.New("host capability denied")

func Supported(id string, major int) bool {
	if major != 1 {
		return false
	}
	switch id {
	case "sim.base", "sim.serial", "ssh", "serial", "http", "helper":
		return true
	default:
		return false
	}
}

type Reader func(context.Context) (json.RawMessage, error)

type Operation struct {
	Authority string
	Digest    string
	Read      Reader
}

type Gateway struct {
	Handle        string
	Permissions   Permissions
	Operations    map[string]Operation
	HelperDigests map[string]string
	Capture       func(capability string, value json.RawMessage) (string, error)
}

func (g Gateway) Invoke(ctx context.Context, required []string, data json.RawMessage) (json.RawMessage, error) {
	var req struct {
		Handle, Capability, Operation string
		Params                        json.RawMessage
		TimeoutMS                     uint64
	}
	if err := protocol.Validate("HostInvokeInput", data); err != nil {
		return nil, err
	}
	if err := json.Unmarshal(data, &req); err != nil {
		return nil, err
	}
	operation := g.Operations[req.Capability]
	if req.Handle == "" || req.Handle != g.Handle || req.Operation != "read" || !Supported(req.Capability, 1) || operation.Read == nil ||
		!slices.Contains(required, req.Capability) ||
		!slices.Contains(g.Permissions.DeviceCapabilities, req.Capability+".read") {
		return nil, ErrDenied
	}
	if (req.Capability == "http" && (operation.Authority == "" || !slices.Contains(g.Permissions.NetworkHosts, operation.Authority))) ||
		(req.Capability == "helper" && (operation.Authority == "" || !slices.Contains(g.Permissions.HelperIDs, operation.Authority) ||
			operation.Digest == "" || g.HelperDigests[operation.Authority] != operation.Digest)) {
		return nil, ErrDenied
	}
	if !bytes.Equal(bytes.TrimSpace(req.Params), []byte("null")) {
		return nil, fmt.Errorf("%w: read operations take no plugin-supplied parameters", ErrDenied)
	}
	ctx, cancel := context.WithTimeout(ctx, time.Duration(min(req.TimeoutMS, 30_000))*time.Millisecond)
	defer cancel()
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	value, err := operation.Read(ctx)
	if ctx.Err() != nil {
		return nil, ctx.Err()
	}
	if err != nil {
		return nil, errors.New("bound adapter failed")
	}
	if len(value) > 64<<10 {
		return nil, errors.New("adapter result exceeds limit")
	}
	if err := protocol.Validate("Json", value); err != nil {
		return nil, errors.New("adapter returned invalid JSON")
	}
	artifacts := []string{}
	if g.Capture != nil {
		id, err := g.Capture(req.Capability, value)
		if err != nil {
			return nil, err
		}
		artifacts = append(artifacts, id)
	}
	return json.Marshal(struct {
		Value       json.RawMessage `json:"value"`
		ArtifactIDs []string        `json:"artifactIds"`
	}{value, artifacts})
}
