package evidence

import (
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"slices"
	"strings"
)

type Entry struct {
	Metadata Metadata
	Ready    bool
}

func (s *Store) List() ([]Entry, error) {
	dirs, err := os.ReadDir(s.path)
	if err != nil {
		return nil, err
	}
	var entries []Entry
	for _, dir := range dirs {
		if !dir.IsDir() || !runID.MatchString(dir.Name()) {
			continue
		}
		entry := Entry{Metadata: Metadata{RunID: dir.Name()}}
		if root, err := s.root(dir.Name()); err == nil {
			if data, err := read(root, "session.json"); err == nil {
				var meta Metadata
				if json.Unmarshal(data, &meta) == nil && meta.RunID == dir.Name() {
					entry.Metadata = meta
				}
			}
			_, err := root.Lstat("manifest.json")
			entry.Ready = err == nil
			root.Close()
		}
		entries = append(entries, entry)
	}
	slices.SortFunc(entries, func(first, second Entry) int {
		if order := second.Metadata.Started.Compare(first.Metadata.Started); order != 0 {
			return order
		}
		return strings.Compare(first.Metadata.RunID, second.Metadata.RunID)
	})
	return entries, nil
}

func (s *Store) Load(id string) (Archive, error) {
	root, err := s.root(id)
	if err != nil {
		return Archive{}, err
	}
	defer root.Close()
	return load(root, id)
}

func load(root *os.Root, id string) (Archive, error) {
	data, err := read(root, "manifest.json")
	if errors.Is(err, fs.ErrNotExist) {
		return Archive{}, ErrIncomplete
	}
	var archive Archive
	if err != nil || json.Unmarshal(data, &archive.Manifest) != nil || archive.Manifest.Version != 1 ||
		archive.Manifest.RunID != id || len(archive.Manifest.Artifacts) > 1024 {
		return Archive{}, ErrIntegrity
	}
	archive.Digest = Digest(data)
	allowed := map[string]bool{"session.json": true, "results.json": true, "raw.log": true, "events.jsonl": true, "plan.json": false}
	known := make(map[string]bool)
	for _, item := range archive.Manifest.Artifacts {
		if !artifactID.MatchString(item.ID) || known[item.ID] || (item.Kind != "raw" && item.Kind != "derived") {
			return Archive{}, ErrIntegrity
		}
		for _, source := range item.DerivedFrom {
			if !known[source] || item.Kind != "derived" {
				return Archive{}, ErrIntegrity
			}
		}
		known[item.ID] = true
		allowed[artifactPath(item.ID)] = true
	}
	seen := make(map[string]bool)
	if len(archive.Manifest.Files) > len(allowed) {
		return Archive{}, ErrIntegrity
	}
	total := 0
	for _, file := range archive.Manifest.Files {
		if _, ok := allowed[file.Path]; !ok || seen[file.Path] {
			return Archive{}, ErrIntegrity
		}
		if file.Size < 0 || file.Size > maxFile || total+file.Size > 2*maxFile {
			return Archive{}, ErrIntegrity
		}
		total += file.Size
		seen[file.Path] = true
		content, err := read(root, file.Path)
		if err != nil || len(content) != file.Size || Digest(content) != file.SHA256 {
			return Archive{}, fmt.Errorf("%w: %s", ErrIntegrity, file.Path)
		}
		switch file.Path {
		case "session.json":
			err = json.Unmarshal(content, &archive.Metadata)
		case "results.json":
			err = json.Unmarshal(content, &archive.Results)
		}
		if err != nil {
			return Archive{}, ErrIntegrity
		}
	}
	for path, required := range allowed {
		if required && !seen[path] {
			return Archive{}, fmt.Errorf("%w: %s", ErrIntegrity, path)
		}
	}
	if archive.Metadata.RunID != id || seen["plan.json"] != (archive.Metadata.PlanDigest != "") ||
		(archive.Results.State != "Completed" && archive.Results.State != "Failed") {
		return Archive{}, ErrIntegrity
	}
	checks := make(map[string]bool)
	for _, raw := range archive.Results.Checks {
		var check Check
		if json.Unmarshal(raw, &check) != nil || check.CheckID == "" || checks[check.CheckID] {
			return Archive{}, ErrIntegrity
		}
		checks[check.CheckID] = true
		for _, id := range check.References() {
			if !known[id] {
				return Archive{}, fmt.Errorf("%w: missing artifact %s", ErrIntegrity, id)
			}
		}
	}
	var reviewErr error
	archive.Reviews, _, reviewErr = loadReviews(root, archive)
	return archive, reviewErr
}

type Check struct {
	CheckID      string
	Verdict      string
	ReasonCode   string
	Message      string
	Criteria     json.RawMessage
	Measurements []Measurement
	ArtifactIDs  []string
}

type Measurement struct {
	Key, Unit, Quality, ObservedAt string
	Value                          json.RawMessage
	ArtifactIDs                    []string
}

func (c Check) References() []string {
	ids := slices.Clone(c.ArtifactIDs)
	for _, measurement := range c.Measurements {
		ids = append(ids, measurement.ArtifactIDs...)
	}
	slices.Sort(ids)
	return slices.Compact(ids)
}

func (a Archive) Checks() []Check {
	var checks []Check
	for _, raw := range a.Results.Checks {
		var check Check
		if json.Unmarshal(raw, &check) == nil {
			checks = append(checks, check)
		}
	}
	return checks
}
