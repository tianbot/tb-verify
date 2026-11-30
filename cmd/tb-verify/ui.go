package main

import (
	"errors"
	"flag"
	"os"
	"path/filepath"
	"runtime"

	"github.com/tianbot/tb-verify/internal/desktop"
	"github.com/tianbot/tb-verify/internal/pluginregistry"
	"github.com/tianbot/tb-verify/internal/session"
)

func runUI(args []string) error {
	flags := flag.NewFlagSet("tb-verify ui", flag.ContinueOnError)
	theme := flags.String("theme", "system", "system, light or dark")
	page := flags.String("page", "connection", "connection, checks or history")
	width := flags.Int("width", 1180, "initial window width")
	height := flags.Int("height", 780, "initial window height")
	exit := flags.Duration("auto-close", 0, "close automatically after this duration")
	root := flags.String("root", "", "configuration directory containing plugins and workstation")
	simulation := flags.Bool("simulation", false, "enable the synthetic read-only device adapter")
	if err := flags.Parse(args); err != nil {
		if errors.Is(err, flag.ErrHelp) {
			return nil
		}
		return err
	}
	if flags.NArg() != 0 {
		return errors.New("tb-verify ui accepts flags only")
	}
	if (*theme != "system" && *theme != "light" && *theme != "dark") ||
		(*page != "connection" && *page != "checks" && *page != "history") || *width < 960 || *height < 640 || *exit < 0 {
		return errors.New("invalid theme, page, size or auto-close")
	}
	if *root == "" {
		config, err := os.UserConfigDir()
		if err != nil {
			return err
		}
		*root = filepath.Join(config, "tb-verify")
	}
	target := runtime.GOOS + "/" + runtime.GOARCH
	registry, err := pluginregistry.Open(filepath.Join(*root, "plugins"), target)
	if err != nil {
		return err
	}
	executable, err := os.Executable()
	if err != nil {
		return err
	}
	manager, err := session.Open(filepath.Join(*root, "workstation"), executable)
	if err != nil {
		return err
	}
	var bind desktop.BindDevice
	if *simulation {
		bind = bindSimulation
	}
	return desktop.Run(*theme, *page, *width, *height, *exit, target, registry, manager, bind)
}
