package main

import (
	"encoding/json"
	"errors"
	"flag"
	"io"
	"os"
	"path/filepath"
	"runtime"

	"github.com/tianbot/tb-verify/internal/pluginregistry"
)

func runPlugin(args []string, output io.Writer) error {
	flags := flag.NewFlagSet("plugin", flag.ContinueOnError)
	flags.SetOutput(io.Discard)
	dir := flags.String("root", "", "plugin registry directory")
	if err := flags.Parse(args); err != nil {
		return err
	}
	args = flags.Args()
	if len(args) == 0 {
		return errors.New(usage)
	}
	command := args[0]
	count := len(args) - 1
	switch command {
	case "install":
		if count != 1 {
			return errors.New(usage)
		}
	case "list":
		if count != 0 {
			return errors.New(usage)
		}
	case "resolve":
		if count < 1 || count > 2 {
			return errors.New(usage)
		}
	case "uninstall":
		if count != 2 {
			return errors.New(usage)
		}
	default:
		return errors.New(usage)
	}
	if *dir == "" {
		config, err := os.UserConfigDir()
		if err != nil {
			return err
		}
		*dir = filepath.Join(config, "tb-verify", "plugins")
	}
	registry, err := pluginregistry.Open(*dir, runtime.GOOS+"/"+runtime.GOARCH)
	if err != nil {
		return err
	}
	encode := json.NewEncoder(output).Encode
	switch command {
	case "install":
		result, err := registry.Install(args[1])
		if err != nil {
			return err
		}
		return encode(result)
	case "list":
		results, err := registry.List()
		if err != nil {
			return err
		}
		return encode(results)
	case "resolve":
		version := ""
		if count == 2 {
			version = args[2]
		}
		result, err := registry.Resolve(args[1], version)
		if err != nil {
			return err
		}
		return encode(result)
	default:
		return registry.Uninstall(args[1], args[2])
	}
}
