package pluginregistry

import (
	"archive/zip"
	"bytes"
	"errors"
	"io/fs"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/tianbot/tb-verify/internal/plugincheck"
)

const fixtureDir = "../../product-plugins/sim-base"
const fixtureID = "org.tianbot.demo-base"

func openTestRegistry(t *testing.T) *Registry {
	t.Helper()
	registry, err := Open(t.TempDir(), "linux/amd64")
	if err != nil {
		t.Fatal(err)
	}
	return registry
}

func fixtureWith(t *testing.T, old, replacement string) string {
	t.Helper()
	dir := t.TempDir()
	if err := os.CopyFS(dir, os.DirFS(fixtureDir)); err != nil {
		t.Fatal(err)
	}
	filename := filepath.Join(dir, "plugin.json")
	manifest, err := os.ReadFile(filename)
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.Contains(manifest, []byte(old)) {
		t.Fatalf("fixture lacks %q", old)
	}
	if err := os.WriteFile(filename, bytes.Replace(manifest, []byte(old), []byte(replacement), 1), 0600); err != nil {
		t.Fatal(err)
	}
	var integrity bytes.Buffer
	if err := plugincheck.WriteIntegrity(dir, &integrity); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "integrity.json"), integrity.Bytes(), 0600); err != nil {
		t.Fatal(err)
	}
	return dir
}

func zipPackage(t *testing.T, dir, extra string) string {
	t.Helper()
	var contents bytes.Buffer
	archive := zip.NewWriter(&contents)
	files := os.DirFS(dir)
	if err := fs.WalkDir(files, ".", func(name string, entry fs.DirEntry, err error) error {
		if err != nil || entry.IsDir() {
			return err
		}
		data, err := fs.ReadFile(files, name)
		if err != nil {
			return err
		}
		writer, err := archive.CreateHeader(&zip.FileHeader{Name: name, Method: zip.Store})
		if err != nil {
			return err
		}
		_, err = writer.Write(data)
		return err
	}); err != nil {
		t.Fatal(err)
	}
	if extra != "" {
		if _, err := archive.Create(extra); err != nil {
			t.Fatal(err)
		}
	}
	if err := archive.Close(); err != nil {
		t.Fatal(err)
	}
	filename := filepath.Join(t.TempDir(), "bundle.zip")
	if err := os.WriteFile(filename, contents.Bytes(), 0600); err != nil {
		t.Fatal(err)
	}
	return filename
}

func TestInstallUpgradeAndUninstall(t *testing.T) {
	registry := openTestRegistry(t)
	original, err := registry.Install(fixtureDir)
	if err != nil {
		t.Fatal(err)
	}
	dataFile := filepath.Join(original.DataDir, "keep.txt")
	if err := os.WriteFile(dataFile, []byte("keep"), 0600); err != nil {
		t.Fatal(err)
	}
	zipped := zipPackage(t, fixtureWith(t, `"0.1.0"`, `"0.10.0"`), "")
	upgraded, err := registry.Install(zipped)
	if err != nil {
		t.Fatal(err)
	}
	if upgraded.CodeDir == original.CodeDir || upgraded.DataDir != original.DataDir {
		t.Fatalf("unexpected layout: original %v, upgrade %v", original, upgraded)
	}
	reopened, err := Open(registry.path, registry.target)
	if err != nil {
		t.Fatal(err)
	}
	for version, want := range map[string]Package{"": upgraded, original.Version: original} {
		if got, err := reopened.Resolve(fixtureID, version); err != nil || got != want {
			t.Fatalf("resolve version %q: %v %v", version, got, err)
		}
	}
	if got, err := reopened.List(); err != nil || len(got) != 2 || got[0] != upgraded || got[1] != original {
		t.Fatalf("list: %v %v", got, err)
	}
	if got, err := reopened.Install(zipped); err != nil || got != upgraded {
		t.Fatalf("reinstall: %v %v", got, err)
	}
	if err := reopened.Uninstall(fixtureID, upgraded.Version); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(upgraded.CodeDir); !errors.Is(err, fs.ErrNotExist) {
		t.Fatalf("uninstalled code still exists: %v", err)
	}
	if got, err := reopened.Resolve(fixtureID, ""); err != nil || got != original {
		t.Fatalf("fallback: %v %v", got, err)
	}
	if err := reopened.Uninstall(fixtureID, original.Version); err != nil {
		t.Fatal(err)
	}
	if got, err := os.ReadFile(dataFile); err != nil || string(got) != "keep" {
		t.Fatalf("data after uninstall: %q %v", got, err)
	}
	if got, err := reopened.List(); err != nil || len(got) != 0 {
		t.Fatalf("empty list: %v %v", got, err)
	}
}

func TestRejectedUpgradePreservesInstalledVersion(t *testing.T) {
	registry := openTestRegistry(t)
	original, err := registry.Install(fixtureDir)
	if err != nil {
		t.Fatal(err)
	}
	corrupt := fixtureWith(t, `"0.1.0"`, `"0.2.0"`)
	if err := os.WriteFile(filepath.Join(corrupt, "main.ts"), []byte("corrupt"), 0600); err != nil {
		t.Fatal(err)
	}
	for _, test := range []struct{ source, problem string }{
		{corrupt, "integrity mismatch"},
		{fixtureWith(t, `"1.0"`, `"1.1"`), "unsupported plugin API"},
		{zipPackage(t, fixtureDir, "../escape.txt"), "unsafe package path"},
	} {
		if _, err := registry.Install(test.source); err == nil || !strings.Contains(err.Error(), test.problem) {
			t.Fatalf("expected %q, got %v", test.problem, err)
		}
	}
	conflict := fixtureWith(t, `"底盘连接替身"`, `"同版不同内容"`)
	if _, err := registry.Install(conflict); !errors.Is(err, ErrConflict) {
		t.Fatalf("expected conflict, got %v", err)
	}
	if got, err := registry.Resolve(fixtureID, ""); err != nil || got != original {
		t.Fatalf("after rejected upgrade: %v %v", got, err)
	}
	if err := os.WriteFile(filepath.Join(original.CodeDir, "main.ts"), []byte("corrupt"), 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := registry.Resolve(fixtureID, original.Version); err == nil || !strings.Contains(err.Error(), "integrity mismatch") {
		t.Fatalf("expected tampered installation to fail, got %v", err)
	}
	if err := registry.Uninstall(fixtureID, original.Version); err != nil {
		t.Fatalf("uninstall tampered package: %v", err)
	}
}

func TestConcurrentInstallSameVersion(t *testing.T) {
	registry := openTestRegistry(t)
	conflict := fixtureWith(t, `"底盘连接替身"`, `"并发包"`)
	outcomes := make(chan error, 2)
	for _, dir := range []string{fixtureDir, conflict} {
		go func() {
			_, err := registry.Install(dir)
			outcomes <- err
		}()
	}
	successes, conflicts := 0, 0
	for range 2 {
		switch err := <-outcomes; {
		case err == nil:
			successes++
		case errors.Is(err, ErrConflict):
			conflicts++
		default:
			t.Fatal(err)
		}
	}
	if successes != 1 || conflicts != 1 {
		t.Fatalf("successes %d, conflicts %d", successes, conflicts)
	}
	if got, err := registry.List(); err != nil || len(got) != 1 {
		t.Fatalf("after concurrent install: %v %v", got, err)
	}
}
