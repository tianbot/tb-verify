package evidence

import (
	"bytes"
	"crypto/rand"
	"encoding/json"
	"errors"
	"io/fs"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"time"

	"github.com/gofrs/flock"
)

type Review struct {
	ID          string    `json:"id"`
	Digest      string    `json:"reportDigest"`
	CheckID     string    `json:"checkId"`
	Reviewed    bool      `json:"reviewed"`
	Operator    string    `json:"operator"`
	Reason      string    `json:"reason"`
	Time        time.Time `json:"time"`
	ArtifactIDs []string  `json:"artifactIds"`
}

func (s *Store) Review(id, digest, checkID, operator, reason string, reviewed bool) error {
	operator, reason = strings.TrimSpace(operator), strings.TrimSpace(reason)
	if operator == "" || reason == "" || len(operator) > 128 || len(reason) > 2048 {
		return errors.New("review requires an operator and reason within length limits")
	}
	root, err := s.root(id)
	if err != nil {
		return err
	}
	defer root.Close()
	lock := flock.New(filepath.Join(s.path, id, ".reviews.lock"), flock.SetPermissions(0600))
	defer lock.Close()
	ok, err := lock.TryLock()
	if err != nil || !ok {
		return errors.Join(errors.New("review log is busy"), err)
	}
	archive, err := load(root, id)
	if err != nil {
		return err
	}
	if archive.Digest != digest {
		return ErrIntegrity
	}
	var refs []string
	found := false
	for _, check := range archive.Checks() {
		if check.CheckID == checkID {
			found, refs = true, check.References()
			break
		}
	}
	if !found {
		return errors.New("unknown review check")
	}
	_, validEnd, err := loadReviews(root, archive)
	if err != nil {
		return err
	}
	event, err := json.Marshal(Review{"review-" + rand.Text(), digest, checkID, reviewed, operator, reason, time.Now().UTC(), refs})
	if err != nil {
		return err
	}
	if validEnd+len(event)+1 > maxFile {
		return errors.New("review log exceeds size limit")
	}
	file, err := root.OpenFile("reviews.jsonl", os.O_CREATE|os.O_WRONLY|os.O_APPEND, 0600)
	if err != nil {
		return err
	}
	if err := file.Truncate(int64(validEnd)); err != nil {
		return errors.Join(err, file.Close())
	}
	_, err = file.Write(append(event, '\n'))
	return errors.Join(err, file.Sync(), file.Close(), syncDir(root, "."))
}

func loadReviews(root *os.Root, archive Archive) ([]Review, int, error) {
	data, err := read(root, "reviews.jsonl")
	if errors.Is(err, fs.ErrNotExist) {
		return nil, 0, nil
	}
	if err != nil {
		return nil, 0, err
	}
	end := bytes.LastIndexByte(data, '\n') + 1
	checks := make(map[string][]string)
	for _, check := range archive.Checks() {
		checks[check.CheckID] = check.References()
	}
	var reviews []Review
	ids := make(map[string]bool)
	for line := range bytes.SplitSeq(data[:end], []byte{'\n'}) {
		if len(line) == 0 {
			continue
		}
		var event Review
		if err := json.Unmarshal(line, &event); err != nil {
			return nil, 0, ErrIntegrity
		}
		refs, exists := checks[event.CheckID]
		if !exists || !slices.Equal(refs, event.ArtifactIDs) || event.Digest != archive.Digest ||
			event.ID == "" || ids[event.ID] || event.Operator == "" || event.Reason == "" || event.Time.IsZero() {
			return nil, 0, ErrIntegrity
		}
		ids[event.ID] = true
		reviews = append(reviews, event)
	}
	return reviews, end, nil
}
