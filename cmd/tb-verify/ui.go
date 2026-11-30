package main

import (
	"errors"
	"flag"

	"github.com/tianbot/tb-verify/internal/desktop"
)

func runUI(args []string) error {
	flags := flag.NewFlagSet("tb-verify ui", flag.ContinueOnError)
	theme := flags.String("theme", "system", "system, light or dark")
	page := flags.String("page", "connection", "connection or checks")
	width := flags.Int("width", 1180, "initial window width")
	height := flags.Int("height", 780, "initial window height")
	exit := flags.Duration("auto-close", 0, "close automatically after this duration")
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
		(*page != "connection" && *page != "checks") || *width < 960 || *height < 640 || *exit < 0 {
		return errors.New("invalid theme, page, size or auto-close")
	}
	return desktop.Run(*theme, *page, *width, *height, *exit)
}
