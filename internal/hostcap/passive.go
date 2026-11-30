package hostcap

import (
	"context"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"io/fs"
	"os"
)

func PassiveCapture(directory string) Operation {
	return Operation{Read: func(ctx context.Context) (json.RawMessage, error) {
		if directory == "" {
			return json.RawMessage(`{"state":"unavailable"}`), nil
		}
		root, err := os.OpenRoot(directory)
		if err != nil {
			return json.RawMessage(`{"state":"read-error"}`), nil
		}
		defer root.Close()
		read := func(name string) (string, bool, error) {
			info, err := root.Lstat(name)
			if errors.Is(err, fs.ErrNotExist) {
				return "", false, nil
			}
			if err != nil {
				return "", false, err
			}
			if !info.Mode().IsRegular() {
				return "", false, errors.New("capture must be a regular file")
			}
			file, err := root.Open(name)
			if err != nil {
				return "", false, err
			}
			defer file.Close()
			const window = 12 << 10
			data, err := io.ReadAll(io.LimitReader(file, window+1))
			if len(data) < int(min(info.Size(), window)) {
				return "", false, errors.New("capture was truncated while being read")
			}
			return hex.EncodeToString(data[:min(window, len(data))]), len(data) > window, err
		}
		up, upTruncated, upErr := read("to_mcu.raw")
		down, downTruncated, downErr := read("from_mcu.raw")
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		if upErr != nil || downErr != nil {
			return json.RawMessage(`{"state":"read-error"}`), nil
		}
		return json.Marshal(struct {
			State         string `json:"state"`
			Up            string `json:"up"`
			Down          string `json:"down"`
			UpTruncated   bool   `json:"upTruncated"`
			DownTruncated bool   `json:"downTruncated"`
		}{"captured", up, down, upTruncated, downTruncated})
	}}
}
