package hostcap

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"time"

	"golang.org/x/crypto/ssh"
)

const maxRead = 32 << 10

func HTTPRead(endpoint string) (Operation, error) {
	parsed, err := url.Parse(endpoint)
	if err != nil || parsed.Host == "" || parsed.User != nil || parsed.Fragment != "" ||
		(parsed.Scheme != "https" && parsed.Scheme != "http") {
		return Operation{}, errors.New("invalid bound HTTP endpoint")
	}
	client := &http.Client{
		Transport: &http.Transport{DisableKeepAlives: true, MaxResponseHeaderBytes: maxRead},
		CheckRedirect: func(*http.Request, []*http.Request) error {
			return http.ErrUseLastResponse
		},
	}
	return Operation{Authority: parsed.Host, Read: func(ctx context.Context) (json.RawMessage, error) {
		req, err := http.NewRequestWithContext(ctx, http.MethodGet, endpoint, nil)
		if err != nil {
			return nil, err
		}
		resp, err := client.Do(req)
		if err != nil {
			return nil, err
		}
		defer resp.Body.Close()
		if resp.StatusCode < 200 || resp.StatusCode >= 300 {
			return nil, errors.New("bound HTTP endpoint returned unsuccessful status")
		}
		return readBounded(resp.Body)
	}}, nil
}

func SSHRead(address, probe string, config *ssh.ClientConfig) (Operation, error) {
	return sshRead(address, probe, config, bytesValue)
}

func SSHJSONRead(address, probe string, config *ssh.ClientConfig) (Operation, error) {
	return sshRead(address, probe, config, func(data []byte) (json.RawMessage, error) {
		if !json.Valid(data) {
			return nil, errors.New("bound probe returned invalid JSON")
		}
		return json.RawMessage(data), nil
	})
}

func sshRead(address, probe string, config *ssh.ClientConfig, decode func([]byte) (json.RawMessage, error)) (Operation, error) {
	if _, _, err := net.SplitHostPort(address); err != nil || probe == "" ||
		config == nil || config.User == "" || config.HostKeyCallback == nil {
		return Operation{}, errors.New("SSH read requires a bound address, probe, user and host-key verifier")
	}
	settings := *config
	settings.Auth = slices.Clone(config.Auth)
	return Operation{Read: func(ctx context.Context) (json.RawMessage, error) {
		conn, err := (&net.Dialer{}).DialContext(ctx, "tcp", address)
		if err != nil {
			return nil, err
		}
		defer conn.Close()
		stop := context.AfterFunc(ctx, func() { _ = conn.Close() })
		defer stop()
		if deadline, ok := ctx.Deadline(); ok {
			if err := conn.SetDeadline(deadline); err != nil {
				return nil, err
			}
		}
		handle, incoming, requests, err := ssh.NewClientConn(conn, address, &settings)
		if err != nil {
			return nil, err
		}
		client := ssh.NewClient(handle, incoming, requests)
		defer client.Close()
		session, err := client.NewSession()
		if err != nil {
			return nil, err
		}
		defer session.Close()
		var output boundedOutput
		session.Stdout = &output
		if err := session.Run(probe); err != nil {
			return nil, err
		}
		return decode(output.buffer.Bytes())
	}}, nil
}

func SerialRead(open func(context.Context) (io.ReadCloser, error)) Operation {
	return Operation{Read: func(ctx context.Context) (json.RawMessage, error) {
		port, err := open(ctx)
		if err != nil {
			return nil, err
		}
		closed := make(chan error, 1)
		stop := context.AfterFunc(ctx, func() { closed <- port.Close() })
		value, readErr := readBounded(port)
		if stop() {
			return value, errors.Join(readErr, port.Close())
		}
		return value, errors.Join(readErr, <-closed)
	}}
}

func HelperRead(id, executable string, args []string) (Operation, error) {
	if id == "" || !filepath.IsAbs(executable) {
		return Operation{}, errors.New("helper requires an approved ID and absolute executable")
	}
	digest, err := helperDigest(executable)
	if err != nil {
		return Operation{}, err
	}
	fixedArgs := slices.Clone(args)
	return Operation{Authority: id, Digest: digest, Read: func(ctx context.Context) (json.RawMessage, error) {
		current, err := helperDigest(executable)
		if err != nil || current != digest {
			return nil, errors.New("approved helper changed")
		}
		cmd := exec.CommandContext(ctx, executable, fixedArgs...)
		cmd.Dir = filepath.Dir(executable)
		cmd.Env = []string{}
		if windowsRoot := os.Getenv("SystemRoot"); windowsRoot != "" {
			cmd.Env = append(cmd.Env, "SystemRoot="+windowsRoot)
		}
		cmd.WaitDelay = 500 * time.Millisecond
		var output boundedOutput
		cmd.Stdout = &output
		if err := runHelper(cmd); err != nil {
			return nil, err
		}
		return bytesValue(output.buffer.Bytes())
	}}, nil
}

func helperDigest(executable string) (string, error) {
	info, err := os.Lstat(executable)
	if err != nil || !info.Mode().IsRegular() || info.Size() > 1<<20 {
		return "", errors.New("approved helper must be a bounded regular file")
	}
	file, err := os.Open(executable)
	if err != nil {
		return "", err
	}
	defer file.Close()
	digest := sha256.New()
	size, err := io.Copy(digest, io.LimitReader(file, (1<<20)+1))
	if err != nil || size != info.Size() {
		return "", errors.New("could not verify approved helper")
	}
	return fmt.Sprintf("%x", digest.Sum(nil)), nil
}

type boundedOutput struct{ buffer bytes.Buffer }

func (out *boundedOutput) Write(data []byte) (int, error) {
	if len(data) > maxRead-out.buffer.Len() {
		return 0, errors.New("adapter output exceeds limit")
	}
	return out.buffer.Write(data)
}

func readBounded(in io.Reader) (json.RawMessage, error) {
	data, err := io.ReadAll(io.LimitReader(in, maxRead+1))
	if err != nil {
		return nil, err
	}
	return bytesValue(data)
}

func bytesValue(data []byte) (json.RawMessage, error) {
	if len(data) > maxRead {
		return nil, errors.New("adapter output exceeds limit")
	}
	return json.Marshal(struct {
		Base64 []byte `json:"base64"`
	}{data})
}
