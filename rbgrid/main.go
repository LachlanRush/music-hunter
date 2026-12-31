// rbgrid prints a song's beat grid as Rekordbox works it out, using only the beat-grid part of DEADBEA7 (see build.py
// for what's built, from which version, and why).
//
//	rbgrid -assets DIR song.m4a            the grid, as JSON: {"bpm": 142, "beats": [[ms, bar beat 1-4, BPM x 100], ...]}
//	rbgrid -export "rekordbox.app" DIR     copy the model files the analysis needs out of an unpacked Rekordbox
package main

import (
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"path/filepath"

	"github.com/DEADBA5E/DEADBEA7/assets"
	"github.com/DEADBA5E/DEADBEA7/engines/go/pipeline"
)

// What the beat grid needs: model8 and the beat tracker's tables. (The cue and other models aren't copied.)
var wanted = []string{
	"model8/keras_metadata.pb", "model8/saved_model.pb", "model8/variables/variables.data-00000-of-00001",
	"model8/variables/variables.index", assets.TablesFile,
}

func main() {
	dir := flag.String("assets", "", "folder with Rekordbox's model files")
	app := flag.String("export", "", "unpacked rekordbox.app to copy the model files from")
	flag.Parse()
	if flag.NArg() != 1 || (*dir == "") == (*app == "") {
		flag.Usage()
		os.Exit(2)
	}
	var err error
	if *app != "" {
		err = export(*app, flag.Arg(0))
	} else {
		err = grid(*dir, flag.Arg(0))
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, "rbgrid:", err)
		os.Exit(1)
	}
}

func grid(dir, song string) error {
	g, err := pipeline.NewGo(assets.OpenDir(dir))
	if err != nil {
		return err
	}
	ctx := context.Background()
	d, err := g.Decode(ctx, song)
	if err != nil {
		return err
	}
	s, err := g.Beats(ctx, d)
	if err != nil {
		return err
	}
	beats, bpm := s.Grid(1) // Rekordbox's default tempo range, 70-180
	out := make([][3]float64, len(beats))
	for i, b := range beats {
		out[i] = [3]float64{float64(b.Ms) + float64(b.Frac)/1000, float64(b.Num), float64(b.BPM)}
	}
	res := map[string]any{"bpm": float64(bpm) / 100, "beats": out, "rate": s.SR}
	// Rekordbox's phrase analysis (intro, verse, chorus ...): the beats (from 1) where its phrases start
	if p, err := g.Phrase(ctx, d, beats, bpm, -1); err == nil && p != nil {
		at := make([][2]int, len(p.Phrases))
		for i, x := range p.Phrases {
			at[i] = [2]int{x.Beat, x.Kind}
		}
		res["phrases"], res["phrases_end"] = at, p.EndBeat
	}
	return json.NewEncoder(os.Stdout).Encode(res)
}

func export(app, dir string) error {
	p, err := assets.OpenApp(app)
	if err != nil {
		return err
	}
	for _, name := range wanted {
		b, err := readAll(p, name)
		if err != nil {
			return err
		}
		if err := check(name, b); err != nil {
			return err
		}
		to := filepath.Join(dir, filepath.FromSlash(name))
		if err := os.MkdirAll(filepath.Dir(to), 0o755); err != nil {
			return err
		}
		if err := os.WriteFile(to, b, 0o644); err != nil {
			return err
		}
	}
	return nil
}
