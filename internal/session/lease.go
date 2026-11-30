package session

import (
	"context"
	"encoding/json"
	"errors"
	"io/fs"
	"os"
	"path/filepath"

	"github.com/gofrs/flock"
)

var (
	ErrBusy             = errors.New("workstation already has an active session")
	ErrRecoveryRequired = errors.New("workstation requires verified recovery")
)

type RecoveryRecord struct {
	RunID        string `json:"runId"`
	DeviceID     string `json:"deviceId"`
	PluginDigest string `json:"pluginDigest"`
}

func (m *Manager) lock() (*flock.Flock, error) {
	lock := flock.New(filepath.Join(m.root, ".workstation.lock"), flock.SetPermissions(0600))
	ok, err := lock.TryLock()
	if err != nil || !ok {
		_ = lock.Close()
		if err != nil {
			return nil, err
		}
		return nil, ErrBusy
	}
	return lock, nil
}

func (m *Manager) reserve(record RecoveryRecord) error {
	if _, err := os.Lstat(m.marker()); !errors.Is(err, fs.ErrNotExist) {
		if err == nil {
			return ErrRecoveryRequired
		}
		return err
	}
	file, err := os.CreateTemp(m.root, ".reservation-")
	if err != nil {
		return err
	}
	defer os.Remove(file.Name())
	writeErr := json.NewEncoder(file).Encode(record)
	syncErr := file.Sync()
	closeErr := file.Close()
	if err := errors.Join(writeErr, syncErr, closeErr); err != nil {
		return err
	}
	return os.Rename(file.Name(), m.marker())
}

func (m *Manager) marker() string { return filepath.Join(m.root, "active.json") }

func (m *Manager) Recover(ctx context.Context, verify func(context.Context, RecoveryRecord) error) error {
	if verify == nil {
		return ErrRecoveryRequired
	}
	lock, err := m.lock()
	if err != nil {
		return err
	}
	defer lock.Close()
	record, err := m.recoveryRecord()
	if err != nil {
		return err
	}
	if err := verify(ctx, record); err != nil {
		return errors.Join(ErrRecoveryRequired, err)
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	return os.Remove(m.marker())
}

func (m *Manager) recoveryRecord() (RecoveryRecord, error) {
	var record RecoveryRecord
	data, err := os.ReadFile(m.marker())
	if err != nil {
		return record, err
	}
	if err := json.Unmarshal(data, &record); err != nil || record.RunID == "" || record.DeviceID == "" || record.PluginDigest == "" {
		return RecoveryRecord{}, errors.New("invalid recovery record; preserve it for inspection")
	}
	return record, nil
}
