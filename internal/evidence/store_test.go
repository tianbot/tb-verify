package evidence

import (
	"bytes"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func fixture(t *testing.T) (*Store, *Recorder, string) {
	t.Helper()
	dir := t.TempDir()
	store, err := Open(dir)
	if err != nil {
		t.Fatal(err)
	}
	recorder, err := store.Begin(Metadata{RunID: "run-sample", ProductID: "样例", Inputs: json.RawMessage(`{"password":"private","label":"公开值"}`), Started: time.Now()})
	if err != nil {
		t.Fatal(err)
	}
	return store, recorder, filepath.Join(dir, "run-sample")
}

func TestArchiveVerificationAndReviewRecovery(t *testing.T) {
	store, recorder, dir := fixture(t)
	if _, err := store.Load("run-sample"); !errors.Is(err, ErrIncomplete) {
		t.Fatalf("uncommitted archive: %v", err)
	}
	if err := recorder.Plan(json.RawMessage(`{"steps":[]}`)); err != nil {
		t.Fatal(err)
	}
	raw, err := recorder.Capture("identity", "raw", "fixture", json.RawMessage(`{"token":"private","value":42}`), nil)
	if err != nil {
		t.Fatal(err)
	}
	derived, err := recorder.Capture("identity", "derived", "../../ignored", json.RawMessage(`{"count":1}`), []string{raw})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := recorder.Capture("identity", "derived", "fake", json.RawMessage(`{}`), []string{"other-session"}); err == nil {
		t.Fatal("accepted foreign evidence")
	}
	check := json.RawMessage(`{"checkId":"identity","verdict":"FAIL","message":"<script>alert(1)</script>","artifactIds":["` + derived + `"]}`)
	if err := recorder.Finish(Results{State: "Completed", Conclusion: "NOT_ELIGIBLE", Checks: []json.RawMessage{check}, Finished: time.Now()}, nil, nil); err != nil {
		t.Fatal(err)
	}
	archive, err := store.Load("run-sample")
	if err != nil || len(archive.Manifest.Artifacts) != 2 || archive.Checks()[0].Verdict != "FAIL" {
		t.Fatalf("archive load: %+v %v", archive, err)
	}
	for _, path := range []string{"session.json", artifactPath(raw)} {
		content, err := os.ReadFile(filepath.Join(dir, path))
		if err != nil || bytes.Contains(content, []byte("private")) || !bytes.Contains(content, []byte("[REDACTED]")) {
			t.Fatalf("redaction of %s: %s %v", path, content, err)
		}
	}
	if err := store.Review("run-sample", "stale", "identity", "操作员", "已查看证据", true); !errors.Is(err, ErrIntegrity) {
		t.Fatalf("stale review was not rejected: %v", err)
	}
	if err := store.Review("run-sample", archive.Digest, "identity", "操作员", "已查看证据", true); err != nil {
		t.Fatal(err)
	}
	reviews := filepath.Join(dir, "reviews.jsonl")
	file, err := os.OpenFile(reviews, os.O_APPEND|os.O_WRONLY, 0600)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := file.WriteString(`{"id":"torn`); err != nil {
		t.Fatal(err)
	}
	if err := file.Close(); err != nil {
		t.Fatal(err)
	}
	reopened, err := Open(filepath.Dir(dir))
	if err != nil {
		t.Fatal(err)
	}
	loaded, err := reopened.Load("run-sample")
	if err != nil || loaded.Digest != archive.Digest || len(loaded.Reviews) != 1 || !loaded.Reviews[0].Reviewed {
		t.Fatalf("recovery: %+v %v", loaded, err)
	}
	if err := reopened.Review("run-sample", loaded.Digest, "identity", "操作员", "撤销记录", false); err != nil {
		t.Fatal(err)
	}
	final, err := reopened.Load("run-sample")
	if err != nil || len(final.Reviews) != 2 || final.Reviews[1].Reviewed || final.Digest != archive.Digest || final.Checks()[0].Verdict != "FAIL" {
		t.Fatalf("review altered original result: %+v %v", final, err)
	}
	html, err := final.HTML()
	if err != nil || !bytes.Contains(html, []byte(derived)) || !bytes.Contains(html, []byte("撤销记录")) || bytes.Contains(html, []byte("<script>")) {
		t.Fatalf("HTML report: %v", err)
	}
	if md := string(final.Markdown()); !strings.Contains(md, "NOT\\_ELIGIBLE") || !strings.Contains(md, "撤销记录") || strings.Contains(md, "<script>") {
		t.Fatalf("Markdown report: %s", md)
	}
	path := filepath.Join(dir, artifactPath(raw))
	if err := os.WriteFile(path, []byte(`{}`), 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := reopened.Load("run-sample"); !errors.Is(err, ErrIntegrity) {
		t.Fatalf("digest mismatch was not detected: %v", err)
	}
	if err := os.Remove(path); err != nil {
		t.Fatal(err)
	}
	if _, err := reopened.Load("run-sample"); !errors.Is(err, ErrIntegrity) {
		t.Fatalf("missing evidence was not detected: %v", err)
	}
}

func TestFailedWriteLeavesIncompleteArchive(t *testing.T) {
	store, recorder, dir := fixture(t)
	if err := os.Mkdir(filepath.Join(dir, "results.json"), 0700); err != nil {
		t.Fatal(err)
	}
	if err := recorder.Finish(Results{State: "Completed"}, nil, nil); err == nil {
		t.Fatal("expected write failure")
	}
	entries, err := store.List()
	if err != nil || len(entries) != 1 || entries[0].Ready {
		t.Fatalf("history presented partial archive as ready: %+v %v", entries, err)
	}
	if _, err := store.Load("run-sample"); !errors.Is(err, ErrIncomplete) {
		t.Fatalf("aborted archive was published: %v", err)
	}
}
