//go:build !linux && !darwin && !windows

package hostcap

import (
	"errors"
	"os/exec"
)

func runHelper(*exec.Cmd) error { return errors.New("helper containment is unavailable") }
