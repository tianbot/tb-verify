package pluginregistry

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"time"

	"github.com/gofrs/flock"
	"github.com/tianbot/tb-verify/internal/plugincheck"
	"golang.org/x/mod/semver"
)

var (
	ErrNotInstalled = errors.New("plugin is not installed")
	ErrConflict     = errors.New("plugin version already contains different content")
	pluginID        = regexp.MustCompile(`^[a-z][a-z0-9-]*(\.[a-z][a-z0-9-]*){2,}$`)
)

type Registry struct {
	path   string
	target string
}

type Package struct {
	plugincheck.Result
	CodeDir string `json:"codeDir"`
	DataDir string `json:"dataDir"`
}

func Open(dir, target string) (*Registry, error) {
	absolute, err := filepath.Abs(dir)
	if err != nil {
		return nil, err
	}
	if err := os.MkdirAll(absolute, 0700); err != nil {
		return nil, err
	}
	return &Registry{path: absolute, target: target}, nil
}

func (r *Registry) locked() (*os.Root, func(), error) {
	lock := flock.New(filepath.Join(r.path, ".lock"), flock.SetPermissions(0600))
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	acquired, err := lock.TryLockContext(ctx, 25*time.Millisecond)
	if err != nil || !acquired {
		lock.Close()
		if err != nil {
			return nil, nil, fmt.Errorf("lock plugin registry: %w", err)
		}
		return nil, nil, errors.New("plugin registry is busy")
	}
	root, err := os.OpenRoot(r.path)
	if err != nil {
		lock.Close()
		return nil, nil, err
	}
	return root, func() {
		root.Close()
		lock.Close()
	}, nil
}

func pluginDir(id string) string {
	return filepath.Join("code", "p-"+id)
}

func versionDir(id, version string) string {
	return filepath.Join(pluginDir(id), fmt.Sprintf("%x", sha256.Sum256([]byte(version))))
}

func dataDir(id string) string {
	return filepath.Join("data", "p-"+id)
}

func (r *Registry) Install(source string) (Package, error) {
	stage, err := os.MkdirTemp(r.path, ".install-")
	if err != nil {
		return Package{}, err
	}
	defer os.RemoveAll(stage)
	staging, err := os.OpenRoot(stage)
	if err != nil {
		return Package{}, err
	}
	result, err := plugincheck.Stage(source, r.target, staging)
	closeErr := staging.Close()
	if err != nil || closeErr != nil {
		return Package{}, errors.Join(err, closeErr)
	}
	root, unlock, err := r.locked()
	if err != nil {
		return Package{}, err
	}
	defer unlock()
	current, err := r.readVersion(root, versionDir(result.ID, result.Version))
	switch {
	case err == nil:
		if current.Result != result {
			return Package{}, fmt.Errorf("%w: %s@%s", ErrConflict, result.ID, result.Version)
		}
		return current, nil
	case !errors.Is(err, ErrNotInstalled):
		return Package{}, err
	}

	version := versionDir(result.ID, result.Version)
	if err := root.MkdirAll(version, 0700); err != nil {
		return Package{}, err
	}
	if err := root.MkdirAll(dataDir(result.ID), 0700); err != nil {
		return Package{}, err
	}
	destination := filepath.Join(version, result.ContentDigest)
	if err := root.Rename(filepath.Base(stage), destination); err != nil {
		return Package{}, err
	}
	return r.installed(result, destination), nil
}

func (r *Registry) installed(result plugincheck.Result, code string) Package {
	return Package{
		Result:  result,
		CodeDir: filepath.Join(r.path, code),
		DataDir: filepath.Join(r.path, dataDir(result.ID)),
	}
}

func (r *Registry) readVersion(root *os.Root, version string) (Package, error) {
	code, err := registeredCode(root, version)
	if err != nil {
		return Package{}, err
	}
	codeRoot, err := root.OpenRoot(code)
	if err != nil {
		return Package{}, err
	}
	defer codeRoot.Close()
	result, err := plugincheck.CheckRoot(codeRoot, r.target)
	if err != nil {
		return Package{}, fmt.Errorf("check installed package %s: %w", code, err)
	}
	if versionDir(result.ID, result.Version) != version || filepath.Base(code) != result.ContentDigest {
		return Package{}, fmt.Errorf("installed package identity mismatch: %s", code)
	}
	return r.installed(result, code), nil
}

func registeredCode(root *os.Root, version string) (string, error) {
	entries, err := fs.ReadDir(root.FS(), filepath.ToSlash(version))
	if errors.Is(err, fs.ErrNotExist) || (err == nil && len(entries) == 0) {
		return "", ErrNotInstalled
	}
	if err != nil {
		return "", err
	}
	if len(entries) != 1 || !entries[0].IsDir() || !isDigest(entries[0].Name()) {
		return "", fmt.Errorf("invalid registry directory: %s", version)
	}
	return filepath.Join(version, entries[0].Name()), nil
}

func isDigest(name string) bool {
	_, err := hex.DecodeString(name)
	return len(name) == sha256.Size*2 && err == nil && strings.ToLower(name) == name
}

func (r *Registry) Resolve(id, version string) (Package, error) {
	if !pluginID.MatchString(id) {
		return Package{}, fmt.Errorf("invalid plugin ID %q", id)
	}
	root, unlock, err := r.locked()
	if err != nil {
		return Package{}, err
	}
	defer unlock()
	if version != "" {
		return r.readVersion(root, versionDir(id, version))
	}
	packages, err := r.versions(root, pluginDir(id))
	if err != nil {
		return Package{}, err
	}
	if len(packages) == 0 {
		return Package{}, ErrNotInstalled
	}
	return packages[0], nil
}

func (r *Registry) List() ([]Package, error) {
	root, unlock, err := r.locked()
	if err != nil {
		return nil, err
	}
	defer unlock()
	dirs, err := fs.ReadDir(root.FS(), "code")
	if err != nil && !errors.Is(err, fs.ErrNotExist) {
		return nil, err
	}
	packages := []Package{}
	for _, dir := range dirs {
		if !dir.IsDir() || !strings.HasPrefix(dir.Name(), "p-") || !pluginID.MatchString(strings.TrimPrefix(dir.Name(), "p-")) {
			return nil, fmt.Errorf("invalid registry plugin directory: %s", dir.Name())
		}
		versions, err := r.versions(root, filepath.Join("code", dir.Name()))
		if err != nil {
			return nil, err
		}
		packages = append(packages, versions...)
	}
	return packages, nil
}

func (r *Registry) versions(root *os.Root, plugin string) ([]Package, error) {
	dirs, err := fs.ReadDir(root.FS(), filepath.ToSlash(plugin))
	if err != nil && !errors.Is(err, fs.ErrNotExist) {
		return nil, err
	}
	packages := make([]Package, 0, len(dirs))
	for _, dir := range dirs {
		if !dir.IsDir() || !isDigest(dir.Name()) {
			return nil, fmt.Errorf("invalid registry version directory: %s", filepath.Join(plugin, dir.Name()))
		}
		installed, err := r.readVersion(root, filepath.Join(plugin, dir.Name()))
		if errors.Is(err, ErrNotInstalled) {
			continue
		}
		if err != nil {
			return nil, err
		}
		packages = append(packages, installed)
	}
	slices.SortFunc(packages, func(first, second Package) int {
		if order := semver.Compare("v"+second.Version, "v"+first.Version); order != 0 {
			return order
		}
		return strings.Compare(second.Version, first.Version)
	})
	return packages, nil
}

func (r *Registry) Uninstall(id, version string) error {
	if !pluginID.MatchString(id) || version == "" {
		return errors.New("uninstall requires a valid plugin ID and an exact version")
	}
	root, unlock, err := r.locked()
	if err != nil {
		return err
	}
	defer unlock()
	registered := versionDir(id, version)
	if _, err := registeredCode(root, registered); err != nil {
		return err
	}
	trash, err := os.MkdirTemp(r.path, ".uninstall-")
	if err != nil {
		return err
	}
	if err := root.Rename(registered, filepath.Join(filepath.Base(trash), "version")); err != nil {
		return errors.Join(err, os.Remove(trash))
	}
	if err := os.RemoveAll(trash); err != nil {
		return fmt.Errorf("plugin unregistered; could not remove detached code in %s: %w", trash, err)
	}
	return nil
}
