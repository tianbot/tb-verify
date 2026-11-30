package plugincheck

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path"
	"strings"

	"github.com/tianbot/tb-verify/internal/hostcap"
)

type SessionPackage struct {
	Result
	Entry, Source, ProductID string
	InputSchema, Baseline    json.RawMessage
	Checks, RequiredChecks   []string
	HardwareRevisions        []string
	Requirements             []hostcap.Requirement
	Permissions              hostcap.Permissions
	HelperDigests            map[string]string
}

type ProductOption struct {
	ID, Title string
	Baselines []BaselineOption
}

type BaselineOption struct {
	ID, Revision string
}

type Catalog struct {
	Name     string
	Products []ProductOption
}

func Inspect(root *os.Root, target string, expected Result) (Catalog, error) {
	s, m, err := verifiedManifest(root, target, expected)
	if err != nil {
		return Catalog{}, err
	}
	out := Catalog{Name: m.Name}
	for _, name := range m.Products {
		p, err := readAs[product](s, name, "ProductDefinition")
		if err != nil {
			return Catalog{}, err
		}
		entry := ProductOption{ID: p.ID, Title: p.Title}
		for _, ref := range p.Baselines {
			entry.Baselines = append(entry.Baselines, BaselineOption{ref.ID, ref.Revision})
		}
		out.Products = append(out.Products, entry)
	}
	return out, nil
}

func verifiedManifest(root *os.Root, target string, expected Result) (*snapshot, manifest, error) {
	s := newSnapshot()
	if err := scanDir(root, s); err != nil {
		return nil, manifest{}, err
	}
	result, err := checkSnapshot(s, target)
	if err != nil {
		return nil, manifest{}, err
	}
	if result != expected {
		return nil, manifest{}, errors.New("installed plugin changed during resolution")
	}
	m, err := readAs[manifest](s, "plugin.json", "Manifest")
	return s, m, err
}

func LoadForRun(root *os.Root, target string, expected Result, productID, baselineID, revision string) (SessionPackage, error) {
	s, m, err := verifiedManifest(root, target, expected)
	if err != nil {
		return SessionPackage{}, err
	}
	loaded := SessionPackage{
		Result: expected, Entry: strings.TrimPrefix(path.Ext(m.Entry), "."), Source: string(s.files[m.Entry]),
		ProductID: productID, Requirements: m.Requires.Capabilities, Permissions: m.Permissions,
		HelperDigests: make(map[string]string),
	}
	for _, helper := range m.Helpers {
		if helper.Platform == target {
			if len(helper.Files) != 1 {
				return SessionPackage{}, errors.New("runtime helper must be a standalone executable")
			}
			loaded.HelperDigests[helper.ID] = hash(s.files[helper.Entry])
		}
	}
	for _, name := range m.Products {
		p, err := readAs[product](s, name, "ProductDefinition")
		if err != nil {
			return SessionPackage{}, err
		}
		if p.ID != productID {
			continue
		}
		if len(p.RequiredSafetyGates) != 0 {
			return SessionPackage{}, errors.New("product requires safety gates unavailable in this runtime")
		}
		loaded.InputSchema = s.files[p.InputSchema]
		loaded.HardwareRevisions = p.HardwareRevisions
		for _, check := range p.Checks {
			if len(check.ApplicableWhen) != 0 {
				return SessionPackage{}, errors.New("conditional product checks are unavailable in this runtime")
			}
			loaded.Checks = append(loaded.Checks, check.ID)
			if check.Required {
				loaded.RequiredChecks = append(loaded.RequiredChecks, check.ID)
			}
		}
		for _, ref := range p.Baselines {
			if ref.ID == baselineID && ref.Revision == revision {
				loaded.Baseline = s.files[ref.Path]
				return loaded, nil
			}
		}
		return SessionPackage{}, fmt.Errorf("baseline %s@%s is unavailable for %s", baselineID, revision, productID)
	}
	return SessionPackage{}, fmt.Errorf("unknown product %q", productID)
}
