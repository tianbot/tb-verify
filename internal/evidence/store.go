package evidence

import (
	"crypto/rand"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"runtime"
	"slices"
	"strings"
	"time"
)

var (
	ErrIncomplete = errors.New("session archive is incomplete")
	ErrIntegrity  = errors.New("session archive integrity check failed")
	runID         = regexp.MustCompile(`^run-[a-zA-Z0-9]{1,80}$`)
	artifactID    = regexp.MustCompile(`^artifact-[A-Z2-7]{16,40}$`)
)

const maxFile = 32 << 20

type Store struct{ path string }

type Metadata struct {
	RunID          string          `json:"runId"`
	ProductID      string          `json:"productId"`
	DeviceID       string          `json:"deviceId"`
	Revision       string          `json:"hardwareRevision"`
	PluginID       string          `json:"pluginId"`
	PluginVersion  string          `json:"pluginVersion"`
	PluginDigest   string          `json:"pluginDigest"`
	BaselineDigest string          `json:"baselineDigest"`
	PlanDigest     string          `json:"planDigest,omitempty"`
	Inputs         json.RawMessage `json:"publicInputs"`
	Started        time.Time       `json:"started"`
}

type Results struct {
	State            string            `json:"state"`
	Conclusion       string            `json:"conclusion"`
	Reason           string            `json:"reason,omitempty"`
	Error            string            `json:"error,omitempty"`
	Cancelled        bool              `json:"cancelled"`
	RecoveryRequired bool              `json:"recoveryRequired"`
	Finished         time.Time         `json:"finished"`
	Checks           []json.RawMessage `json:"checks"`
}

type Artifact struct {
	ID          string   `json:"id"`
	Name        string   `json:"name"`
	StepID      string   `json:"stepId"`
	Kind        string   `json:"kind"`
	DerivedFrom []string `json:"derivedFrom,omitempty"`
}

type File struct {
	Path   string `json:"path"`
	Size   int    `json:"size"`
	SHA256 string `json:"sha256"`
}

type Manifest struct {
	Version   int        `json:"version"`
	RunID     string     `json:"runId"`
	Files     []File     `json:"files"`
	Artifacts []Artifact `json:"artifacts"`
}

type Archive struct {
	Metadata Metadata
	Results  Results
	Manifest Manifest
	Digest   string
	Reviews  []Review
}

type Recorder struct {
	store     *Store
	meta      Metadata
	files     []File
	artifacts []Artifact
	total     int
}

func Open(path string) (*Store, error) {
	path, err := filepath.Abs(path)
	if err != nil {
		return nil, err
	}
	if err := os.MkdirAll(path, 0700); err != nil {
		return nil, err
	}
	return &Store{path: path}, nil
}

func Digest(data []byte) string { return fmt.Sprintf("%x", sha256.Sum256(data)) }

func (s *Store) root(id string) (*os.Root, error) {
	if !runID.MatchString(id) {
		return nil, ErrIntegrity
	}
	parent, err := os.OpenRoot(s.path)
	if err != nil {
		return nil, err
	}
	defer parent.Close()
	info, err := parent.Lstat(id)
	if err != nil {
		return nil, err
	}
	if !info.IsDir() {
		return nil, ErrIntegrity
	}
	return parent.OpenRoot(id)
}

func (s *Store) Begin(meta Metadata) (*Recorder, error) {
	if !runID.MatchString(meta.RunID) {
		return nil, ErrIntegrity
	}
	if err := os.Mkdir(filepath.Join(s.path, meta.RunID), 0700); err != nil {
		return nil, err
	}
	parent, err := os.OpenRoot(s.path)
	if err != nil {
		return nil, err
	}
	if err := errors.Join(syncDir(parent, "."), parent.Close()); err != nil {
		return nil, err
	}
	root, err := s.root(meta.RunID)
	if err != nil {
		return nil, err
	}
	defer root.Close()
	if err := root.Mkdir("artifacts", 0700); err != nil {
		return nil, err
	}
	meta.Inputs = Filter(meta.Inputs)
	data, err := json.Marshal(meta)
	if err != nil {
		return nil, err
	}
	if err := write(root, "session.json", data); err != nil {
		return nil, err
	}
	return &Recorder{store: s, meta: meta}, nil
}

func (r *Recorder) Plan(data json.RawMessage) error {
	root, err := r.store.root(r.meta.RunID)
	if err != nil {
		return err
	}
	defer root.Close()
	if err := r.save(root, "plan.json", Filter(data)); err != nil {
		return err
	}
	r.meta.PlanDigest = Digest(data)
	return nil
}

func (r *Recorder) Has(id string) bool {
	return slices.ContainsFunc(r.artifacts, func(value Artifact) bool { return value.ID == id })
}

func (r *Recorder) Capture(step, kind, name string, data json.RawMessage, sources []string) (string, error) {
	if len(data) > 64<<10 || len(r.artifacts) >= 1024 || r.total+len(data) > 16<<20 || len(name) > 160 ||
		(kind != "raw" && kind != "derived") {
		return "", errors.New("artifact exceeds capture limits")
	}
	for _, source := range sources {
		if !r.Has(source) {
			return "", errors.New("unknown artifact source")
		}
	}
	id := "artifact-" + rand.Text()
	root, err := r.store.root(r.meta.RunID)
	if err != nil {
		return "", err
	}
	defer root.Close()
	if err := r.save(root, artifactPath(id), Filter(data)); err != nil {
		return "", err
	}
	r.artifacts = append(r.artifacts, Artifact{id, name, step, kind, slices.Clone(sources)})
	r.total += len(data)
	return id, nil
}

func artifactPath(id string) string { return "artifacts/" + id + ".json" }

func (r *Recorder) save(root *os.Root, path string, data []byte) error {
	if err := write(root, path, data); err != nil {
		return err
	}
	r.files = append(r.files, File{path, len(data), Digest(data)})
	return nil
}

func (r *Recorder) Finish(results Results, events, logs []byte) error {
	root, err := r.store.root(r.meta.RunID)
	if err != nil {
		return err
	}
	defer root.Close()
	for index, check := range results.Checks {
		results.Checks[index] = Filter(check)
	}
	for _, entry := range []struct {
		name  string
		value any
	}{{"session.json", r.meta}, {"results.json", results}} {
		data, err := json.Marshal(entry.value)
		if err != nil {
			return err
		}
		if err := r.save(root, entry.name, data); err != nil {
			return err
		}
	}
	for _, entry := range []struct {
		name string
		data []byte
	}{{"events.jsonl", events}, {"raw.log", logs}} {
		if err := r.save(root, entry.name, entry.data); err != nil {
			return err
		}
	}
	data, err := json.Marshal(Manifest{1, r.meta.RunID, r.files, r.artifacts})
	if err != nil {
		return err
	}
	if err := write(root, "manifest.json", data); err != nil {
		if removeErr := root.Remove("manifest.json"); !errors.Is(removeErr, os.ErrNotExist) {
			return errors.Join(err, removeErr)
		}
		return err
	}
	return nil
}

func (r *Recorder) Checkpoint(checks []json.RawMessage, events, logs []byte) error {
	root, err := r.store.root(r.meta.RunID)
	if err != nil {
		return err
	}
	defer root.Close()
	for _, entry := range []struct {
		name string
		data []byte
	}{{"events.jsonl", events}, {"raw.log", logs}} {
		file, err := root.OpenFile(entry.name, os.O_CREATE|os.O_WRONLY|os.O_APPEND, 0600)
		if err != nil {
			return err
		}
		_, writeErr := file.Write(entry.data)
		if err := errors.Join(writeErr, file.Sync(), file.Close()); err != nil {
			return err
		}
	}
	for index, check := range checks {
		checks[index] = Filter(check)
	}
	data, err := json.Marshal(Results{Checks: checks})
	if err != nil {
		return err
	}
	return write(root, "results.json", data)
}

func write(root *os.Root, name string, data []byte) error {
	if len(data) > maxFile {
		return errors.New("archive file exceeds size limit")
	}
	temp := filepath.Join(filepath.Dir(name), ".tmp-"+rand.Text())
	file, err := root.OpenFile(temp, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
	if err != nil {
		return err
	}
	defer root.Remove(temp)
	_, writeErr := file.Write(data)
	if err := errors.Join(writeErr, file.Sync(), file.Close()); err != nil {
		return err
	}
	if err := root.Rename(temp, name); err != nil {
		return err
	}
	return syncDir(root, filepath.Dir(name))
}

func syncDir(root *os.Root, dir string) error {
	if runtime.GOOS == "windows" {
		return nil
	}
	file, err := root.Open(dir)
	if err != nil {
		return err
	}
	return errors.Join(file.Sync(), file.Close())
}

func read(root *os.Root, name string) ([]byte, error) {
	info, err := root.Lstat(name)
	if err != nil {
		return nil, err
	}
	if !info.Mode().IsRegular() || info.Size() > maxFile {
		return nil, ErrIntegrity
	}
	file, err := root.Open(name)
	if err != nil {
		return nil, err
	}
	defer file.Close()
	data, err := io.ReadAll(io.LimitReader(file, maxFile+1))
	if len(data) > maxFile {
		return nil, ErrIntegrity
	}
	return data, err
}

// Filter removes common credential fields; adapters are responsible for redacting free-form data before capture.
func Filter(data json.RawMessage) json.RawMessage {
	if len(data) == 0 {
		return nil
	}
	decoder := json.NewDecoder(strings.NewReader(string(data)))
	decoder.UseNumber()
	var value any
	if err := decoder.Decode(&value); err != nil {
		return json.RawMessage(`null`)
	}
	redact(value)
	out, err := json.Marshal(value)
	if err != nil {
		return json.RawMessage(`null`)
	}
	return out
}

func redact(value any) {
	switch item := value.(type) {
	case map[string]any:
		for key, child := range item {
			switch strings.ToLower(strings.NewReplacer("_", "", "-", "").Replace(key)) {
			case "password", "passwd", "passphrase", "secret", "token", "apikey", "privatekey", "authorization", "credential", "credentials", "accesstoken", "refreshtoken", "cookie", "setcookie":
				item[key] = "[REDACTED]"
			default:
				redact(child)
			}
		}
	case []any:
		for _, child := range item {
			redact(child)
		}
	}
}
