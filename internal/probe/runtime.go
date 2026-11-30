package probe

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os/exec"
	"strconv"
	"sync"

	"github.com/tianbot/tb-verify/internal/worker"
)

type HostHandler func(context.Context, string, json.RawMessage) (json.RawMessage, error)

const maxHostCalls = 64

func RunRuntime(ctx context.Context, executable string, call worker.Call, host HostHandler) (result json.RawMessage, err error) {
	if len(call.Source) > worker.MaxSourceBytes || !json.Valid(call.Input) {
		return nil, errors.New("invalid worker input or source length")
	}
	cmd := exec.CommandContext(ctx, executable, "runtime-worker")
	in, err := cmd.StdinPipe()
	if err != nil {
		return nil, err
	}
	defer in.Close()
	out, err := cmd.StdoutPipe()
	if err != nil {
		return nil, err
	}
	defer out.Close()
	if err := cmd.Start(); err != nil {
		return nil, err
	}
	var once sync.Once
	var waitErr error
	wait := func() { once.Do(func() { waitErr = cmd.Wait() }) }
	stopReaper := context.AfterFunc(ctx, func() {
		_ = in.Close()
		_ = out.Close()
		wait()
	})
	defer func() {
		stopReaper()
		_ = in.Close()
		if err != nil {
			_ = cmd.Process.Kill()
		}
		wait()
		if ctx.Err() != nil {
			result, err = nil, ctx.Err()
		} else if err == nil && waitErr != nil {
			result, err = nil, fmt.Errorf("worker exited: %w", waitErr)
		}
	}()
	reader, writer := scanner(out), &writer{w: in}
	if err := writer.send(request{1, 0, "request", "hello", "runtime.hello", handshake}); err != nil {
		return nil, err
	}
	frame, err := read(reader)
	if err != nil {
		return nil, fmt.Errorf("worker handshake: %w", err)
	}
	reply, err := expectResponse(frame, "hello")
	if err != nil {
		return nil, err
	}
	if reply.Error != nil {
		return nil, reply.Error
	}
	if err := runtimeHandshake(reply.Result); err != nil {
		return nil, err
	}
	if err := writer.send(request{1, 0, "request", "call", "runtime.call", raw(call)}); err != nil {
		return nil, err
	}
	for count := 0; ; count++ {
		frame, err := read(reader)
		if err != nil {
			return nil, fmt.Errorf("worker call interrupted: %w", err)
		}
		var header struct{ Kind string }
		if err := json.Unmarshal(frame, &header); err != nil {
			return nil, err
		}
		if header.Kind == "response" {
			reply, err := expectResponse(frame, "call")
			if err != nil {
				return nil, err
			}
			if reply.Error != nil {
				return nil, reply.Error
			}
			return reply.Result, nil
		}
		req, err := get[request](frame, "Request")
		if err != nil || req.ProtocolMinor != 0 || req.ID != hostID(count) || count >= maxHostCalls || host == nil || call.Method != "execute" {
			return nil, errors.New("unexpected worker host request")
		}
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		value, err := host(ctx, req.Method, req.Params)
		if err != nil {
			return nil, fmt.Errorf("host request %s: %w", req.Method, err)
		}
		if err := writer.reply(req.ID, value, nil); err != nil {
			return nil, err
		}
	}
}

func hostID(index int) string {
	return "host-" + strconv.Itoa(index+1)
}

func runtimeHandshake(frame json.RawMessage) error {
	limits, err := get[struct {
		ProtocolMinor int
		MaxFrameBytes int
	}](frame, "Handshake")
	if err != nil || limits.ProtocolMinor != 0 || limits.MaxFrameBytes != MaxFrameBytes {
		return errors.New("incompatible worker handshake")
	}
	return nil
}

func ServeRuntime(in io.Reader, out io.Writer) error {
	reader, writer := scanner(in), &writer{w: out}
	frame, err := read(reader)
	if err != nil {
		return err
	}
	hello, err := get[request](frame, "Request")
	if err != nil || hello.ID != "hello" || hello.ProtocolMinor != 0 || hello.Method != "runtime.hello" {
		return errors.New("invalid runtime handshake request")
	}
	if err := runtimeHandshake(hello.Params); err != nil {
		return err
	}
	if err := writer.reply("hello", handshake, nil); err != nil {
		return err
	}
	frame, err = read(reader)
	if err != nil {
		return err
	}
	req, err := get[request](frame, "Request")
	if err != nil || req.ID != "call" || req.ProtocolMinor != 0 || req.Method != "runtime.call" {
		return errors.New("invalid runtime call request")
	}
	call, err := get[worker.Call](req.Params, "ProbeCall")
	if err != nil {
		return err
	}
	replies := make(chan response, 1)
	disconnected := make(chan error, 1)
	go func() {
		for {
			frame, err := read(reader)
			if err != nil {
				disconnected <- err
				return
			}
			reply, err := get[response](frame, "Response")
			if err != nil {
				disconnected <- err
				return
			}
			select {
			case replies <- reply:
			default:
				disconnected <- errors.New("unexpected queued host response")
				return
			}
		}
	}()
	done := make(chan error, 1)
	go func() {
		count := 0
		value, err := worker.EvalWithHost(call, func(method string, params json.RawMessage) (json.RawMessage, error) {
			id := hostID(count)
			count++
			if err := writer.send(request{1, 0, "request", id, method, params}); err != nil {
				return nil, err
			}
			reply := <-replies
			if reply.ID != id || reply.ProtocolMinor != 0 {
				return nil, errors.New("unexpected host response")
			}
			if reply.Error != nil {
				return nil, reply.Error
			}
			return reply.Result, nil
		})
		var fault *rpcError
		if errors.Is(err, worker.ErrMemory) {
			fault = fail("MEMORY_LIMIT", "MoeJS allocation budget exceeded")
		} else if err != nil {
			fault = fail("SCRIPT_ERROR", "plugin failed to return a valid result")
		}
		done <- writer.reply("call", value, fault)
	}()
	select {
	case err := <-done:
		return err
	case err := <-disconnected:
		if errors.Is(err, io.EOF) {
			return nil
		}
		return err
	}
}
