package session

import (
	"encoding/json"
	"errors"
	"fmt"
	"slices"

	"github.com/tianbot/tb-verify/internal/plugincheck"
	"github.com/tianbot/tb-verify/internal/protocol"
)

type step struct {
	ID, Effect                          string
	CheckIDs, DependsOn, Resources      []string
	RequiredCapabilities, RequiredGates []string
	TimeoutMS                           uint64
	raw                                 json.RawMessage
}

func validatePlan(raw json.RawMessage, pkg plugincheck.SessionPackage, resources []string) ([]step, error) {
	if err := protocol.Validate("Plan", raw); err != nil {
		return nil, err
	}
	var plan struct {
		Steps          []json.RawMessage
		RequiredChecks []string
		DeliveryGates  []struct {
			ID       string
			CheckIDs []string
		}
	}
	if err := json.Unmarshal(raw, &plan); err != nil {
		return nil, err
	}
	if len(plan.Steps) == 0 || len(plan.Steps) > 64 {
		return nil, errors.New("plan must contain between 1 and 64 steps")
	}
	for _, check := range pkg.RequiredChecks {
		if !slices.Contains(plan.RequiredChecks, check) {
			return nil, fmt.Errorf("plan omits required product check %q", check)
		}
	}
	capabilities := make(map[string]bool, len(pkg.Requirements))
	for _, requirement := range pkg.Requirements {
		capabilities[requirement.ID] = true
	}
	steps := make(map[string]step, len(plan.Steps))
	covered := make(map[string]bool)
	order := make([]string, 0, len(plan.Steps))
	for _, rawStep := range plan.Steps {
		item := step{raw: rawStep}
		if err := json.Unmarshal(rawStep, &item); err != nil {
			return nil, err
		}
		if _, exists := steps[item.ID]; exists {
			return nil, fmt.Errorf("duplicate step %q", item.ID)
		}
		if item.Effect != "read" || len(item.RequiredGates) != 0 || item.TimeoutMS > 60_000 {
			return nil, fmt.Errorf("step %q is outside runtime safety or deadline limits", item.ID)
		}
		for _, resource := range item.Resources {
			if !slices.Contains(resources, resource) {
				return nil, fmt.Errorf("step %q requests an unleased resource", item.ID)
			}
		}
		for _, capability := range item.RequiredCapabilities {
			if !capabilities[capability] {
				return nil, fmt.Errorf("step %q requests an undeclared capability", item.ID)
			}
		}
		for _, check := range item.CheckIDs {
			if covered[check] || !slices.Contains(pkg.Checks, check) {
				return nil, fmt.Errorf("step %q has an unknown or duplicate check %q", item.ID, check)
			}
			covered[check] = true
		}
		order = append(order, item.ID)
		steps[item.ID] = item
	}
	for _, check := range plan.RequiredChecks {
		if !covered[check] {
			return nil, fmt.Errorf("required check %q is not covered", check)
		}
	}
	gates := make(map[string]bool)
	for _, gate := range plan.DeliveryGates {
		if gates[gate.ID] || len(gate.CheckIDs) == 0 {
			return nil, fmt.Errorf("empty or duplicate delivery gate %q", gate.ID)
		}
		gates[gate.ID] = true
		for _, check := range gate.CheckIDs {
			if !covered[check] {
				return nil, fmt.Errorf("delivery gate %q references uncovered check %q", gate.ID, check)
			}
		}
	}
	result := make([]step, 0, len(order))
	visited := make(map[string]bool)
	visiting := make(map[string]bool)
	var visit func(string) error
	visit = func(id string) error {
		if visited[id] {
			return nil
		}
		if visiting[id] {
			return fmt.Errorf("plan dependency cycle at %q", id)
		}
		item, exists := steps[id]
		if !exists {
			return fmt.Errorf("unknown plan dependency %q", id)
		}
		visiting[id] = true
		for _, dep := range item.DependsOn {
			if err := visit(dep); err != nil {
				return err
			}
		}
		visited[id] = true
		delete(visiting, id)
		result = append(result, item)
		return nil
	}
	for _, id := range order {
		if err := visit(id); err != nil {
			return nil, err
		}
	}
	return result, nil
}

func checkResults(result json.RawMessage, item step, hasArtifact func(string) bool) ([]json.RawMessage, error) {
	if err := protocol.Validate("StepResult", result); err != nil {
		return nil, err
	}
	var output struct{ Checks []json.RawMessage }
	if err := json.Unmarshal(result, &output); err != nil {
		return nil, err
	}
	seen := make(map[string]bool, len(output.Checks))
	for _, check := range output.Checks {
		var ref struct {
			CheckID      string
			ArtifactIDs  []string
			Measurements []struct{ ArtifactIDs []string }
		}
		if err := json.Unmarshal(check, &ref); err != nil {
			return nil, err
		}
		if seen[ref.CheckID] || !slices.Contains(item.CheckIDs, ref.CheckID) {
			return nil, fmt.Errorf("step %q returned an unknown or duplicate check", item.ID)
		}
		unknown := func(id string) bool { return !hasArtifact(id) }
		if slices.ContainsFunc(ref.ArtifactIDs, unknown) || slices.ContainsFunc(ref.Measurements, func(measurement struct{ ArtifactIDs []string }) bool {
			return slices.ContainsFunc(measurement.ArtifactIDs, unknown)
		}) {
			return nil, fmt.Errorf("step %q referenced an unknown artifact", item.ID)
		}
		seen[ref.CheckID] = true
	}
	if len(seen) != len(item.CheckIDs) {
		return nil, fmt.Errorf("step %q did not return all planned checks", item.ID)
	}
	return output.Checks, nil
}
