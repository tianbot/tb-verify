package main

import (
	"encoding/json"
	"errors"
	"flag"
	"os"
	"path/filepath"
	"runtime"

	"github.com/tianbot/tb-verify/internal/desktop"
	"github.com/tianbot/tb-verify/internal/plugincheck"
	"github.com/tianbot/tb-verify/internal/pluginregistry"
	"github.com/tianbot/tb-verify/internal/session"
	"github.com/tianbot/tb-verify/internal/t110"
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
	t110Config := flags.String("t110-config", "", "workstation JSON configuration for T110 read-only SSH and passive capture")
	t110Replay := flags.Bool("t110-replay", false, "enable the synthetic T110 replay adapter")
	t110Fixture := flags.String("t110-fixture", "", "optional synthetic records for T110 replay")
	if err := flags.Parse(args); err != nil {
		if errors.Is(err, flag.ErrHelp) {
			return nil
		}
		return err
	}
	if flags.NArg() != 0 {
		return errors.New("tb-verify ui accepts flags only")
	}
	if (*t110Replay && *t110Config != "") || (*t110Fixture != "" && !*t110Replay) {
		return errors.New("T110 live configuration and synthetic replay must be selected separately")
	}
	var config t110.Config
	if *t110Config != "" {
		file, err := os.Open(*t110Config)
		if err != nil {
			return err
		}
		decoder := json.NewDecoder(file)
		decoder.DisallowUnknownFields()
		err = decoder.Decode(&config)
		file.Close()
		if err != nil {
			return err
		}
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
	if *t110Replay || *t110Config != "" || *simulation {
		bind = func(pkg plugincheck.SessionPackage, revision string, req *session.Request) error {
			switch {
			case t110.Matches(pkg) && *t110Replay:
				return t110.BindFixture(pkg, revision, req, *t110Fixture)
			case t110.Matches(pkg) && *t110Config != "":
				return config.Bind(pkg, revision, req)
			case *simulation:
				return bindSimulation(pkg, revision, req)
			default:
				return errors.New("所选插件需要当前工作站未配置的设备适配器")
			}
		}
	}
	return desktop.Run(*theme, *page, *width, *height, *exit, target, registry, manager, bind)
}
