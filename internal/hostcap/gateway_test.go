package hostcap

import (
	"context"
	"crypto/ed25519"
	"crypto/rand"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"golang.org/x/crypto/ssh"
)

func invoke(capability, handle, operation, params string) json.RawMessage {
	return json.RawMessage(fmt.Sprintf(`{"handle":%q,"capability":%q,"operation":%q,"params":%s,"timeoutMs":1000}`,
		handle, capability, operation, params))
}

func TestGatewayRejectsRequestsBeforeDispatch(t *testing.T) {
	hits := 0
	gateway := Gateway{
		Handle: "bound", Permissions: Permissions{DeviceCapabilities: []string{"http.read"}, NetworkHosts: []string{"localhost:9000"}},
		Operations: map[string]Operation{
			"http": {Authority: "localhost:9000", Read: func(context.Context) (json.RawMessage, error) {
				hits++
				return json.RawMessage(`true`), nil
			}},
		},
	}
	for _, test := range []struct {
		required []string
		input    json.RawMessage
	}{
		{[]string{"http"}, invoke("http", "foreign", "read", "null")},
		{nil, invoke("http", "bound", "read", "null")},
		{[]string{"http"}, invoke("http", "bound", "write", "null")},
		{[]string{"http"}, invoke("http", "bound", "read", `{"endpoint":"http://elsewhere"}`)},
		{[]string{"ssh"}, invoke("ssh", "bound", "read", "null")},
	} {
		if _, err := gateway.Invoke(context.Background(), test.required, test.input); !errors.Is(err, ErrDenied) {
			t.Fatalf("expected denied, got %v", err)
		}
	}
	if hits != 0 {
		t.Fatal("unauthorized operation was dispatched")
	}
	if _, err := gateway.Invoke(context.Background(), []string{"http"}, invoke("http", "bound", "read", "null")); err != nil || hits != 1 {
		t.Fatalf("approved operation: hits=%d err=%v", hits, err)
	}
	gateway.Permissions.NetworkHosts = nil
	if _, err := gateway.Invoke(context.Background(), []string{"http"}, invoke("http", "bound", "read", "null")); !errors.Is(err, ErrDenied) {
		t.Fatalf("HTTP authority outside allowlist: %v", err)
	}
}

func TestHTTPReadRejectsRedirectAndOversizedBody(t *testing.T) {
	var followed atomic.Bool
	to := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) { followed.Store(true) }))
	defer to.Close()
	server := httptest.NewServer(http.HandlerFunc(func(out http.ResponseWriter, req *http.Request) {
		switch req.URL.Path {
		case "/redirect":
			http.Redirect(out, req, to.URL, http.StatusFound)
		case "/large":
			_, _ = io.WriteString(out, strings.Repeat("x", maxRead+1))
		default:
			_, _ = io.WriteString(out, "sample")
		}
	}))
	defer server.Close()
	for _, path := range []string{"/redirect", "/large", "/sample"} {
		op, err := HTTPRead(server.URL + path)
		if err != nil {
			t.Fatal(err)
		}
		value, err := op.Read(t.Context())
		if path == "/sample" {
			if err != nil || string(value) != `{"base64":"c2FtcGxl"}` {
				t.Fatalf("HTTP sample %s %v", value, err)
			}
		} else if err == nil {
			t.Fatalf("%s unexpectedly succeeded", path)
		}
	}
	if followed.Load() {
		t.Fatal("redirect was followed outside the bound endpoint")
	}
}

func TestSerialDeadlineClosesBoundPort(t *testing.T) {
	port, write := io.Pipe()
	defer write.Close()
	gateway := Gateway{
		Handle: "bound", Permissions: Permissions{DeviceCapabilities: []string{"serial.read"}},
		Operations: map[string]Operation{"serial": SerialRead(func(context.Context) (io.ReadCloser, error) { return port, nil })},
	}
	ctx, cancel := context.WithTimeout(t.Context(), 30*time.Millisecond)
	defer cancel()
	if _, err := gateway.Invoke(ctx, []string{"serial"}, invoke("serial", "bound", "read", "null")); !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("serial timeout: %v", err)
	}
	if _, err := write.Write([]byte("late")); !errors.Is(err, io.ErrClosedPipe) {
		t.Fatalf("serial descriptor remained open: %v", err)
	}
}

func TestHelperApprovalAndCancellation(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("requires an executable POSIX fixture")
	}
	file := filepath.Join(t.TempDir(), "probe")
	if err := os.WriteFile(file, []byte("#!/bin/sh\nprintf 'sample'\n"), 0700); err != nil {
		t.Fatal(err)
	}
	op, err := HelperRead("fixture", file, nil)
	if err != nil {
		t.Fatal(err)
	}
	gateway := Gateway{
		Handle: "bound", Permissions: Permissions{DeviceCapabilities: []string{"helper.read"}, HelperIDs: []string{"fixture"}},
		Operations: map[string]Operation{"helper": op}, HelperDigests: map[string]string{"fixture": op.Digest},
	}
	input := invoke("helper", "bound", "read", "null")
	if value, err := gateway.Invoke(t.Context(), []string{"helper"}, input); err != nil || !strings.Contains(string(value), "c2FtcGxl") {
		t.Fatalf("approved helper %s %v", value, err)
	}
	if err := os.WriteFile(file, []byte("#!/bin/sh\nwhile :; do :; done\n"), 0700); err != nil {
		t.Fatal(err)
	}
	if _, err := gateway.Invoke(t.Context(), []string{"helper"}, input); err == nil {
		t.Fatal("changed helper remained executable")
	}
	changed, err := HelperRead("fixture", file, nil)
	if err != nil {
		t.Fatal(err)
	}
	gateway.Operations["helper"] = changed
	if _, err := gateway.Invoke(t.Context(), []string{"helper"}, input); !errors.Is(err, ErrDenied) {
		t.Fatalf("a new executable digest bypassed the manifest: %v", err)
	}
	gateway.HelperDigests["fixture"] = changed.Digest
	ctx, cancel := context.WithTimeout(t.Context(), 40*time.Millisecond)
	defer cancel()
	if _, err := gateway.Invoke(ctx, []string{"helper"}, input); !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("busy helper did not time out: %v", err)
	}
}

func TestSSHReadUsesPinnedHostKeyAndFixedProbe(t *testing.T) {
	_, privateKey, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	key, err := ssh.NewSignerFromKey(privateKey)
	if err != nil {
		t.Fatal(err)
	}
	config := &ssh.ServerConfig{NoClientAuth: true}
	config.AddHostKey(key)
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer listener.Close()
	result := make(chan error, 1)
	go func() { result <- serveSSHFixture(listener, config) }()
	client := &ssh.ClientConfig{User: "fixture", HostKeyCallback: ssh.FixedHostKey(key.PublicKey())}
	op, err := SSHRead(listener.Addr().String(), "fixture-read", client)
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(t.Context(), 3*time.Second)
	defer cancel()
	data, err := op.Read(ctx)
	if err != nil || string(data) != `{"base64":"c2FtcGxl"}` {
		t.Fatalf("SSH fixture %s %v", data, err)
	}
	if err := <-result; err != nil {
		t.Fatal(err)
	}
}

func serveSSHFixture(listener net.Listener, config *ssh.ServerConfig) error {
	conn, err := listener.Accept()
	if err != nil {
		return err
	}
	defer conn.Close()
	_ = conn.SetDeadline(time.Now().Add(3 * time.Second))
	server, channels, requests, err := ssh.NewServerConn(conn, config)
	if err != nil {
		return err
	}
	defer server.Close()
	go ssh.DiscardRequests(requests)
	channel, requestsInChannel, err := (<-channels).Accept()
	if err != nil {
		return err
	}
	defer channel.Close()
	want := <-requestsInChannel
	var command struct{ Command string }
	if want == nil || want.Type != "exec" || ssh.Unmarshal(want.Payload, &command) != nil || command.Command != "fixture-read" {
		return errors.New("SSH invoked an unexpected operation")
	}
	if err := want.Reply(true, nil); err != nil {
		return err
	}
	if _, err := io.WriteString(channel, "sample"); err != nil {
		return err
	}
	_, err = channel.SendRequest("exit-status", false, ssh.Marshal(struct{ Status uint32 }{0}))
	return err
}
