//go:build linux || darwin

package hostcap

import (
	"errors"
	"os"
	"os/exec"
	"syscall"
)

func runHelper(cmd *exec.Cmd) error {
	cmd.SysProcAttr = helperProcessAttrs()
	cmd.Cancel = func() error {
		err := syscall.Kill(-cmd.Process.Pid, syscall.SIGKILL)
		if errors.Is(err, syscall.ESRCH) {
			return os.ErrProcessDone
		}
		return err
	}
	return cmd.Run()
}
