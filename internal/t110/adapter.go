package t110

import (
	"context"
	_ "embed"
	"encoding/json"
	"errors"
	"net"
	"os"
	"regexp"
	"strings"
	"sync"
	"time"

	"github.com/tianbot/tb-verify/internal/hostcap"
	"github.com/tianbot/tb-verify/internal/plugincheck"
	"github.com/tianbot/tb-verify/internal/session"
	"golang.org/x/crypto/ssh"
	"golang.org/x/crypto/ssh/knownhosts"
)

const PluginID = "org.tianbot.t110-rdk"
const ProductID = "tianracer_t110_rdk"
const Revision = "rdk-x5"

//go:embed diagnostic.py
var diagnostic string

//go:embed fixture.json
var fixture []byte

var serialPattern = regexp.MustCompile(`^[a-fA-F0-9]{16,64}$`)
var modelPattern = regexp.MustCompile(`(?i)d-robotics[, ]+x5\b`)

const identityProbe = `import json
from pathlib import Path
def read(name):
    try:
        with (Path("/proc/device-tree") / name).open("rb") as stream:
            return stream.read(512).decode("utf-8", "replace").replace("\0", " ").strip()
    except OSError:
        return ""
print(json.dumps({"model": read("model"), "compatible": read("compatible"), "serial": read("serial-number")}))
`

type Config struct {
	Address, User, IdentityFile, KnownHosts, Serial, Capture, PluginDigest string
}

func Matches(pkg plugincheck.SessionPackage) bool {
	return pkg.ID == PluginID && pkg.ProductID == ProductID
}

func (cfg Config) Bind(pkg plugincheck.SessionPackage, revision string, req *session.Request) error {
	if !Matches(pkg) || revision != Revision || !serialPattern.MatchString(cfg.Serial) {
		return errors.New("需要匹配的 T110 RDK X5 产品配置和主控序列号")
	}
	if cfg.PluginDigest == "" || cfg.PluginDigest != pkg.ContentDigest {
		return errors.New("T110 插件摘要与工作站批准的版本不匹配")
	}
	if _, _, err := net.SplitHostPort(cfg.Address); err != nil || cfg.User == "" {
		return errors.New("需要工作站配置的 SSH 地址和账号")
	}
	verify, err := knownhosts.New(cfg.KnownHosts)
	if err != nil {
		return errors.New("无法读取 SSH known_hosts")
	}
	data, err := os.ReadFile(cfg.IdentityFile)
	if err != nil {
		return errors.New("无法读取 SSH 身份文件")
	}
	signer, err := ssh.ParsePrivateKey(data)
	clear(data)
	if err != nil {
		return errors.New("无法使用 SSH 身份文件")
	}
	settings := &ssh.ClientConfig{
		User: cfg.User, HostKeyCallback: verify, Auth: []ssh.AuthMethod{ssh.PublicKeys(signer)},
	}
	identity, err := hostcap.SSHJSONRead(cfg.Address, probeCommand("5s", identityProbe), settings)
	if err != nil {
		return err
	}
	probe, err := hostcap.SSHJSONRead(cfg.Address, probeCommand("25s", diagnostic), settings)
	if err != nil {
		return err
	}
	req.DeviceID = strings.ToLower(cfg.Serial)
	serial := req.DeviceID
	req.Connect = func(ctx context.Context) (session.Device, error) {
		bounded, cancel := context.WithTimeout(ctx, 8*time.Second)
		defer cancel()
		value, err := identity.Read(bounded)
		if err != nil {
			return session.Device{}, err
		}
		if !matchesIdentity(value, serial) {
			return session.Device{}, errors.New("T110 RDK X5 identity does not match the bound device")
		}
		var observation json.RawMessage
		var lock sync.Mutex
		read := hostcap.Operation{Read: func(ctx context.Context) (json.RawMessage, error) {
			lock.Lock()
			defer lock.Unlock()
			if observation == nil {
				value, err := probe.Read(ctx)
				if err != nil {
					return nil, err
				}
				if !matchesIdentity(value, serial) {
					return nil, errors.New("T110 observations do not match the bound device")
				}
				observation = value
			}
			return observation, ctx.Err()
		}}
		return boundDevice(ctx, serial, read, hostcap.PassiveCapture(cfg.Capture)), nil
	}
	return nil
}

func probeCommand(deadline, source string) string {
	return "/usr/bin/timeout -k 2s " + deadline + " /usr/bin/python3 -I -B -c '" +
		strings.ReplaceAll(source, "'", "'\"'\"'") + "'"
}

func matchesIdentity(value json.RawMessage, serial string) bool {
	var identity struct{ Model, Compatible, Serial string }
	return json.Unmarshal(value, &identity) == nil &&
		modelPattern.MatchString(identity.Model+" "+identity.Compatible) &&
		strings.EqualFold(identity.Serial, serial)
}

func BindFixture(pkg plugincheck.SessionPackage, revision string, req *session.Request, custom string) error {
	if !Matches(pkg) || revision != Revision {
		return errors.New("T110 replay requires the RDK X5 product definition")
	}
	data := fixture
	if custom != "" {
		info, err := os.Stat(custom)
		if err != nil || !info.Mode().IsRegular() || info.Size() > 64<<10 {
			return errors.New("invalid T110 fixture file")
		}
		data, err = os.ReadFile(custom)
		if err != nil {
			return err
		}
	}
	var input struct {
		SSH, Serial   json.RawMessage
		SerialDelayMS uint64
	}
	if len(data) > 64<<10 || json.Unmarshal(data, &input) != nil || len(input.SSH) == 0 || len(input.Serial) == 0 {
		return errors.New("invalid T110 replay fixture")
	}
	var observations map[string]json.RawMessage
	if json.Unmarshal(input.SSH, &observations) != nil || observations == nil {
		return errors.New("invalid T110 replay observations")
	}
	observations["mode"] = json.RawMessage(`"replay"`)
	replay, err := json.Marshal(observations)
	if err != nil {
		return err
	}
	req.DeviceID = "t110-fixture"
	req.Connect = func(ctx context.Context) (session.Device, error) {
		return boundDevice(ctx, "t110-fixture", hostcap.Operation{Read: func(ctx context.Context) (json.RawMessage, error) {
			return replay, ctx.Err()
		}}, hostcap.Operation{Read: func(ctx context.Context) (json.RawMessage, error) {
			timer := time.NewTimer(time.Duration(min(input.SerialDelayMS, 29_000)) * time.Millisecond)
			defer timer.Stop()
			select {
			case <-ctx.Done():
				return nil, ctx.Err()
			case <-timer.C:
				return input.Serial, ctx.Err()
			}
		}}), ctx.Err()
	}
	return nil
}

func boundDevice(ctx context.Context, id string, ssh, serial hostcap.Operation) session.Device {
	lifetime, stop := context.WithCancel(ctx)
	var readers sync.WaitGroup
	var mutex sync.Mutex
	wrap := func(operation hostcap.Operation) hostcap.Operation {
		read := operation.Read
		operation.Read = func(ctx context.Context) (json.RawMessage, error) {
			mutex.Lock()
			if err := lifetime.Err(); err != nil {
				mutex.Unlock()
				return nil, err
			}
			readers.Add(1)
			mutex.Unlock()
			defer readers.Done()
			ctx, cancel := context.WithCancel(ctx)
			defer cancel()
			unlink := context.AfterFunc(lifetime, cancel)
			defer unlink()
			return read(ctx)
		}
		return operation
	}
	shutdown := func(context.Context) error {
		mutex.Lock()
		stop()
		mutex.Unlock()
		return nil
	}
	return session.Device{
		ID: id, ProductID: ProductID, HardwareRevision: Revision,
		Operations: map[string]hostcap.Operation{"ssh": wrap(ssh), "serial": wrap(serial)},
		Stop:       shutdown, Close: func(ctx context.Context) error {
			_ = shutdown(ctx)
			done := make(chan struct{})
			go func() { readers.Wait(); close(done) }()
			select {
			case <-done:
				return nil
			case <-ctx.Done():
				return ctx.Err()
			}
		},
	}
}
