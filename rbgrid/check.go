package main

import (
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"io/fs"

	"github.com/DEADBA5E/DEADBEA7/assets"
)

func readAll(p *assets.Pack, name string) ([]byte, error) { return fs.ReadFile(p.FS, name) }

// check refuses a model file that isn't the one DEADBEA7 was tested with: its grids might not be Rekordbox's.
func check(name string, b []byte) error {
	s := sha256.Sum256(b)
	if got := hex.EncodeToString(s[:]); got != assets.Pinned[name] {
		return fmt.Errorf("%s isn't the file this was tested with (%s)", name, got)
	}
	return nil
}
