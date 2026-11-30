package session

import (
	"context"
	"crypto/rand"
	"encoding/json"
	"errors"
	"time"

	"github.com/tianbot/tb-verify/internal/hostcap"
	"github.com/tianbot/tb-verify/internal/protocol"
)

type Prompt struct {
	ID, Title string
	Body      json.RawMessage
}

type promptReply struct {
	ctx    context.Context
	values chan json.RawMessage
}

func (r *Run) ask(ctx context.Context, stepID string, data json.RawMessage) (json.RawMessage, error) {
	if !r.interactive || len(data) > 16<<10 {
		return nil, hostcap.ErrDenied
	}
	if err := protocol.Validate("HostPromptInput", data); err != nil {
		return nil, err
	}
	var spec struct {
		Purpose, Title string
		Body           json.RawMessage
		TimeoutMS      uint64
	}
	if err := json.Unmarshal(data, &spec); err != nil {
		return nil, err
	}
	if spec.Purpose != "observation" {
		return nil, hostcap.ErrDenied
	}
	ctx, cancel := context.WithTimeout(ctx, time.Duration(min(spec.TimeoutMS, 60_000))*time.Millisecond)
	defer cancel()
	prompt := &Prompt{ID: "prompt-" + rand.Text(), Title: spec.Title, Body: spec.Body}
	reply := &promptReply{ctx: ctx, values: make(chan json.RawMessage, 1)}
	r.mu.Lock()
	if r.value.State != Running || r.reply != nil || ctx.Err() != nil {
		r.mu.Unlock()
		return nil, hostcap.ErrDenied
	}
	r.value.Prompt, r.reply = prompt, reply
	r.record("step.state_changed", stepID, stepState("WAITING_INPUT"))
	r.mu.Unlock()
	defer func() {
		r.mu.Lock()
		defer r.mu.Unlock()
		r.value.Prompt, r.reply = nil, nil
		if r.value.State == Running && ctx.Err() == nil {
			r.record("step.state_changed", stepID, stepState("RUNNING"))
		}
	}()
	select {
	case <-ctx.Done():
		r.Cancel()
		return nil, ctx.Err()
	case values := <-reply.values:
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		return marshal(struct {
			PromptID string          `json:"promptId"`
			Values   json.RawMessage `json:"values"`
		}{prompt.ID, values}), nil
	}
}

func (r *Run) Answer(id string, values json.RawMessage) error {
	if len(values) > 16<<10 || !json.Valid(values) || protocol.Validate("HostPromptResult", marshal(struct {
		PromptID string          `json:"promptId"`
		Values   json.RawMessage `json:"values"`
	}{id, values})) != nil {
		return errors.New("invalid prompt response")
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.value.State != Running || r.value.Prompt == nil || r.value.Prompt.ID != id || r.reply == nil || r.reply.ctx.Err() != nil {
		return errors.New("prompt is no longer active")
	}
	r.reply.values <- append(json.RawMessage(nil), values...)
	r.reply = nil
	r.value.Prompt = nil
	return nil
}
