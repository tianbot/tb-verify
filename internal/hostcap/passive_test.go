package hostcap

import (
	"bytes"
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

func TestPassiveCapture(t *testing.T) {
	dir := t.TempDir()
	up := filepath.Join(dir, "to_mcu.raw")
	if err := os.WriteFile(up, bytes.Repeat([]byte{0x55}, (12<<10)+1), 0600); err != nil {
		t.Fatal(err)
	}
	data, err := PassiveCapture(dir).Read(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	var capture struct {
		State, Up, Down string
		UpTruncated     bool
	}
	if err := json.Unmarshal(data, &capture); err != nil || capture.State != "captured" ||
		!capture.UpTruncated || len(capture.Up) != 24<<10 || capture.Down != "" {
		t.Fatalf("unexpected passive window: %v (%s; %d bytes)", err, capture.State, len(capture.Up))
	}
	down := filepath.Join(dir, "from_mcu.raw")
	if err := os.Mkdir(down, 0700); err != nil {
		t.Fatal(err)
	}
	data, err = PassiveCapture(dir).Read(context.Background())
	if err != nil || !bytes.Contains(data, []byte(`"read-error"`)) {
		t.Fatalf("invalid capture path was accepted: %s (%v)", data, err)
	}
}
