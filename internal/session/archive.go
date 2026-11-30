package session

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"slices"
	"time"

	"github.com/tianbot/tb-verify/internal/evidence"
)

func (r *Run) checkpoint() error {
	r.mu.Lock()
	events, checks := slices.Clone(r.events[r.archived:]), slices.Clone(r.value.Results)
	r.mu.Unlock()
	eventData, logData := archiveLines(events)
	if err := r.archive.Checkpoint(checks, eventData, logData); err != nil {
		return fmt.Errorf("write archive checkpoint: %w", err)
	}
	r.archived += len(events)
	return nil
}

func (r *Run) finish(contextErr, runErr, cleanupErr error) {
	r.mu.Lock()
	final := r.value
	final.Cancelled = final.Cancelled || errors.Is(contextErr, context.Canceled)
	final.RecoveryRequired = cleanupErr != nil
	final.Conclusion = "NOT_ELIGIBLE"
	final.State, final.ConclusionReason = Completed, "PRODUCTION_DELIVERY_NOT_SUPPORTED"
	if err := errors.Join(contextErr, runErr, cleanupErr); err != nil || final.Cancelled {
		final.State, final.ConclusionReason = Failed, "SESSION_NOT_COMPLETED"
		if err != nil {
			final.Error = err.Error()
		}
	}
	events := slices.Clone(r.events)
	finished := time.Now().UTC()
	terminal := Event{
		Kind: "event", ProtocolMajor: 1, RunID: r.id, Seq: nextSequence(len(events)),
		Type: "run.state_changed", OccurredAt: finished,
		Payload: statePayload(final),
	}
	events = append(events, terminal)
	r.mu.Unlock()

	eventData, logData := archiveLines(events)
	archiveErr := r.archive.Finish(evidence.Results{
		State: string(final.State), Conclusion: final.Conclusion, Reason: final.ConclusionReason,
		Error: final.Error, Cancelled: final.Cancelled, RecoveryRequired: final.RecoveryRequired,
		Finished: finished, Checks: slices.Clone(final.Results),
	}, eventData, logData)
	r.mu.Lock()
	defer r.mu.Unlock()
	r.value = final
	if archiveErr != nil {
		r.value.ArchiveError = archiveErr.Error()
		r.value.ConclusionReason = "ARCHIVE_WRITE_FAILED"
		r.transition(Failed)
		return
	}
	r.events = append(r.events, terminal)
}

func archiveLines(events []Event) ([]byte, []byte) {
	var eventData, logData bytes.Buffer
	for _, event := range events {
		event.Payload = evidence.Filter(event.Payload)
		line := marshal(event)
		eventData.Write(line)
		eventData.WriteByte('\n')
		if event.Type == "host.log" || event.Type == "host.progress" {
			logData.Write(line)
			logData.WriteByte('\n')
		}
	}
	return eventData.Bytes(), logData.Bytes()
}

func statePayload(value Snapshot) json.RawMessage {
	return marshal(struct {
		State            State `json:"state"`
		Cancelled        bool  `json:"cancelled"`
		RecoveryRequired bool  `json:"recoveryRequired"`
	}{value.State, value.Cancelled, value.RecoveryRequired})
}
