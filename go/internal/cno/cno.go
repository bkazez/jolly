// Package cno is what the queue does for a cno job: refuse a mix while continuo's tests are red, send eligible work to
// ops's cno worker, and keep a stale cno from starting.
package cno

import (
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"syscall"
	"time"

	"jolly/internal/shell"
	"jolly/internal/types"
)

func say(format string, a ...any) {
	fmt.Fprintf(os.Stderr, "%s: %s\n", types.Name, fmt.Sprintf(format, a...))
}

func isFile(p string) bool {
	st, err := os.Stat(p)
	return err == nil && st.Mode().IsRegular()
}

func audioRoute() string {
	if o := strings.TrimSpace(types.Getenv("AUDIO_ROUTE_BIN")); o != "" && isFile(o) {
		return o
	}
	if exe, err := os.Executable(); err == nil {
		if beside := filepath.Join(filepath.Dir(exe), "audio-route"); isFile(beside) {
			return beside
		}
	}
	if p, err := exec.LookPath("audio-route"); err == nil {
		return p
	}
	home, _ := os.UserHomeDir()
	if p := filepath.Join(home, "bin/audio-route"); isFile(p) {
		return p
	}
	return ""
}

// run is the exit code and output of argv, or -1 when it did not start or ran past timeout (0: no limit).
func run(timeout time.Duration, dir string, argv ...string) (int, string, string) {
	cmd := exec.Command(argv[0], argv[1:]...)
	cmd.Dir = dir
	var out, errb strings.Builder
	cmd.Stdout, cmd.Stderr = &out, &errb
	if err := cmd.Start(); err != nil {
		return -1, "", err.Error()
	}
	done := make(chan error, 1)
	go func() { done <- cmd.Wait() }()
	var limit <-chan time.Time
	if timeout > 0 {
		limit = time.After(timeout)
	}
	select {
	case err := <-done:
		code := 0
		if ee, ok := err.(*exec.ExitError); ok {
			code = ee.ExitCode()
		} else if err != nil {
			code = -1
		}
		return code, out.String(), errb.String()
	case <-limit:
		_ = cmd.Process.Kill()
		<-done
		return -1, out.String(), errb.String()
	}
}

var segSplit = regexp.MustCompile(`&&|\|\||;|\n`)

// Commands is the cno command lines argv runs, directly or through `bash -c`; none when it runs anything else too.
func Commands(argv []string) [][]string {
	if len(argv) == 0 {
		return nil
	}
	exe := filepath.Base(argv[0])
	if exe == "cno" || exe == "arc" {
		return [][]string{argv}
	}
	if exe != "bash" && exe != "sh" && exe != "zsh" {
		return nil
	}
	for i := 1; i+1 < len(argv); i++ {
		switch argv[i] {
		case "-c", "-lc", "-ec", "-eoc":
		default:
			continue
		}
		var cmds [][]string
		for _, seg := range segSplit.Split(argv[i+1], -1) {
			s := strings.TrimSpace(seg)
			if s == "" || strings.HasPrefix(s, "#") || strings.HasPrefix(s, "set ") || strings.HasPrefix(s, "cd ") || strings.HasPrefix(s, "export ") {
				continue
			}
			toks, err := shell.Split(s)
			if err != nil {
				return nil
			}
			for len(toks) > 0 && strings.Contains(toks[0], "=") && !strings.HasPrefix(toks[0], "/") && !strings.HasPrefix(toks[0], ".") && !strings.HasPrefix(toks[0], "~") {
				toks = toks[1:]
			}
			if len(toks) == 0 {
				continue
			}
			if b := filepath.Base(toks[0]); b != "cno" && b != "arc" {
				return nil
			}
			cmds = append(cmds, toks)
		}
		return cmds
	}
	return nil
}

func repoID(url string) string {
	s := strings.ToLower(strings.TrimSpace(url))
	if strings.HasPrefix(s, "git@github.com:") {
		s = s[len("git@github.com:"):]
	} else if i := strings.Index(s, "github.com/"); i >= 0 {
		s = s[i+len("github.com/"):]
	}
	return strings.Trim(strings.TrimSuffix(s, ".git"), "/")
}

var readonlySubs = map[string]bool{"brief": true, "heard": true, "check": true, "query": true, "show": true, "diff": true, "version": true, "list": true}
var fileOutFlags = []string{"--out", "-o", "--dump-stems", "--save", "--write"}

// readOnly: every cno command writes only to its output, so it may run elsewhere without writing files here.
func readOnly(cmds [][]string) bool {
	if len(cmds) == 0 {
		return false
	}
	for _, toks := range cmds {
		if len(toks) < 2 {
			return false
		}
		for _, t := range toks[2:] {
			for _, f := range fileOutFlags {
				if t == f || strings.HasPrefix(t, f+"=") {
					return false
				}
			}
		}
		sub := strings.ToLower(toks[1])
		if readonlySubs[sub] || sub == "mix" && contains(toks[2:], "--dry-run") {
			continue
		}
		return false
	}
	return true
}

func contains(xs []string, s string) bool {
	for _, x := range xs {
		if x == s {
			return true
		}
	}
	return false
}

// inferSlug is the continuo.fm project of cwd's git origin, and its commit, when the command only reads and its .cno is clean.
func inferSlug(cwd string, cmds [][]string) (string, string) {
	if !readOnly(cmds) {
		return "", ""
	}
	t := 3 * time.Second
	code, url, _ := run(t, "", "git", "-C", cwd, "remote", "get-url", "origin")
	id := repoID(url)
	if code != 0 || id == "" {
		return "", ""
	}
	if code, dirty, _ := run(t, "", "git", "-C", cwd, "status", "--porcelain", "--", "*.cno", "*.arc"); code != 0 || strings.TrimSpace(dirty) != "" {
		return "", ""
	}
	_, head, _ := run(t, "", "git", "-C", cwd, "rev-parse", "HEAD")
	cache := os.Getenv("AUDIO_ROUTE_OPS_STATUS_FILE")
	if cache == "" {
		home, _ := os.UserHomeDir()
		cache = filepath.Join(home, ".cache/audio-route/ops-status.json")
	}
	var cached struct {
		Projects []map[string]any `json:"cloud_projects"`
	}
	if b, err := os.ReadFile(cache); err == nil {
		_ = json.Unmarshal(b, &cached)
	}
	for _, p := range cached.Projects {
		repo, _ := p["repo"].(string)
		slug, _ := p["slug"].(string)
		if slug = strings.TrimSpace(slug); slug != "" && repo != "" && repoID(repo) == id {
			return slug, strings.TrimSpace(head)
		}
	}
	return "", ""
}

var mixing = map[string]bool{"mix": true, "auto-fader-ride": true, "solve-fader-ride": true}

// RefuseOnRedMain is the exit code when argv runs a mix and continuo's own tests reject main, else -1.
func RefuseOnRedMain(argv []string) int {
	for _, toks := range Commands(argv) {
		if len(toks) < 2 || !mixing[strings.ToLower(toks[1])] || contains(toks[2:], "--dry-run") {
			continue
		}
		if why := RedMain(); why != "" {
			say("not run: continuo tests are red (%s); JOLLY_ALLOW_RED_MAIN=1 overrides", why)
			return 4
		}
		return -1
	}
	return -1
}

// RedMain is one line saying why mixing must wait, or "" when it may go ahead. Only a red verdict from
// `bin/gate --ship origin/main` blocks: a machine without the repo, gh or a verdict yet is not told to stop. The gate is
// origin/main's own, never the working tree's, which can be old or lack one.
var RedMain = redMain // tests swap it

func redMain() string {
	if os.Getenv("JOLLY_ALLOW_RED_MAIN") == "1" || os.Getenv("BOARD_NO_CONTINUO") == "1" {
		return ""
	}
	dir := os.Getenv("BOARD_CI_CONTINUO_DIR")
	home, _ := os.UserHomeDir()
	if dir == "" {
		dir = filepath.Join(home, "Projects/continuo")
	} else if strings.HasPrefix(dir, "~/") {
		dir = filepath.Join(home, dir[2:])
	}
	run(20*time.Second, "", "git", "-C", dir, "fetch", "--quiet", "origin", "main")
	code, gate, _ := run(20*time.Second, "", "git", "-C", dir, "show", "origin/main:bin/gate")
	if code != 0 {
		return ""
	}
	tmp, err := os.MkdirTemp("", "continuo-gate-")
	if err != nil {
		return ""
	}
	defer os.RemoveAll(tmp)
	script := filepath.Join(tmp, "gate")
	if os.WriteFile(script, []byte(gate), 0o700) != nil {
		return ""
	}
	code, _, errText := run(120*time.Second, dir, script, "--ship", "origin/main")
	if code != 1 {
		return ""
	}
	lines := strings.Split(strings.TrimSpace(errText), "\n")
	if last := strings.TrimSpace(lines[len(lines)-1]); last != "" {
		return last
	}
	return "main is red"
}

func slugFor(cwd string, cmds [][]string, opsSlug string) (string, string) {
	slug := strings.TrimSpace(opsSlug)
	for _, k := range append(types.Vars("OPS_SLUG"), "CONTINUO_PROJECT_SLUG") {
		if slug == "" {
			slug = strings.TrimSpace(os.Getenv(k))
		}
	}
	if slug != "" {
		return slug, ""
	}
	for _, name := range []string{".continuo-slug", ".cno-slug"} {
		if b, err := os.ReadFile(filepath.Join(cwd, name)); err == nil {
			if s := strings.TrimSpace(strings.SplitN(strings.TrimSpace(string(b)), "\n", 2)[0]); s != "" {
				return s, ""
			}
		}
	}
	return inferSlug(cwd, cmds)
}

func testing() bool {
	if types.Getenv("SKIP_CNO_CHECK") == "1" {
		return true
	}
	if types.Getenv("FORCE_CNO_CHECK") != "" {
		return false
	}
	for _, kv := range os.Environ() {
		if types.Ours(kv) && strings.Contains(strings.SplitN(kv, "=", 2)[0], "_TEST_") {
			return true
		}
	}
	return false
}

// Plan is the way a heavy headless cno job may run on ops's cno worker instead. Whether the worker is ready now is Ready's
// question.
type Plan struct {
	AR, Slug, Commit, Script, Cwd string
}

// CloudPlan is the Plan for argv, or nil.
func CloudPlan(argv []string, kind, cwd, opsSlug string, noAutoOffload bool) *Plan {
	if testing() || kind != "heavy" || noAutoOffload || types.Getenv("AUTO_OFFLOAD") == "0" {
		return nil
	}
	cmds := Commands(argv)
	ar := audioRoute()
	if len(cmds) == 0 || ar == "" {
		return nil
	}
	slug, commit := slugFor(cwd, cmds, opsSlug)
	if slug == "" {
		return nil
	}
	lines := make([]string, len(cmds))
	for i, c := range cmds {
		lines[i] = shell.Join(c)
	}
	script := strings.Join(lines, "\n")
	if code, _, _ := run(5*time.Second, "", "python3", ar, "check", "--script", script, "--json"); code != 0 {
		return nil
	}
	return &Plan{AR: ar, Slug: slug, Commit: commit, Script: script, Cwd: cwd}
}

// Ready is whether ops's cno worker can take the job now; a worker behind in cno versions is sent for, and not ready.
func (p *Plan) Ready() bool {
	code, out, _ := run(22*time.Second, "", "python3", p.AR, "status", "--probe-ops", "--json")
	var st struct {
		Ops *struct {
			Ready, Reachable, Current bool
		} `json:"ops"`
	}
	if code != 0 || json.Unmarshal([]byte(out), &st) != nil || st.Ops == nil {
		return false
	}
	if st.Ops.Ready {
		return true
	}
	if st.Ops.Reachable && !st.Ops.Current {
		cmd := exec.Command("python3", p.AR, "ensure-cno", "--target", "ops", "--json")
		cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
		if cmd.Start() == nil {
			go func() { _ = cmd.Wait() }()
		}
	}
	return false
}

// Command is what runs the job on the cno worker.
func (p *Plan) Command() []string {
	cmd := []string{"python3", p.AR, "run", "--slug", p.Slug, "--script", p.Script}
	if p.Commit != "" {
		return append(cmd, "--commit", p.Commit)
	}
	return append(cmd, "--dir", p.Cwd, "--media-only")
}

// installed is whether exe, as a command names it, is the cno installed here: a worktree's ./bin/cno is its own.
func installed(exe, cwd string) bool {
	if !strings.Contains(exe, "/") {
		return true
	}
	found, err := exec.LookPath(filepath.Base(exe))
	if err != nil {
		home, _ := os.UserHomeDir()
		found = filepath.Join(home, "bin/cno")
	}
	if strings.HasPrefix(exe, "~/") {
		home, _ := os.UserHomeDir()
		exe = filepath.Join(home, exe[2:])
	}
	if !filepath.IsAbs(exe) {
		exe = filepath.Join(cwd, exe)
	}
	return realPath(exe) == realPath(found)
}

func realPath(p string) string {
	if r, err := filepath.EvalSymlinks(p); err == nil {
		return r
	}
	return filepath.Clean(p)
}

// NeedsCurrentCno is whether argv runs homebase's installed cno, which must match continuo's origin/main before the job may start.
func NeedsCurrentCno(argv []string, cwd string) bool {
	if testing() || audioRoute() == "" {
		return false
	}
	for _, c := range Commands(argv) {
		if installed(c[0], cwd) {
			return true
		}
	}
	return false
}

func ensure(ar string, flags ...string) (int, string, string) {
	code, out, errText := run(0, "", append([]string{"python3", ar, "ensure-cno", "--target", "homebase", "--json"}, flags...)...)
	var info struct {
		Homebase, Origin map[string]any
	}
	hb, orig := "missing", "unknown"
	if json.Unmarshal([]byte(out), &info) == nil {
		if s, _ := info.Homebase["short_sha"].(string); s != "" {
			hb = s
		}
		if s, _ := info.Origin["short_sha"].(string); s != "" {
			orig = s
		}
	}
	if code == -1 && out == "" {
		return -1, "", strings.TrimSpace(errText)
	}
	return code, fmt.Sprintf("installed %s, origin/main %s", hb, orig), ""
}

// MakeCurrent brings homebase's cno up to origin/main while the job stands in line, telling said why it waits. The exit
// code to stop with, or -1. Jobs that wait for one cno share its install: audio-route runs one at a time, and the rest find it done.
func MakeCurrent(said func(string)) int {
	ar := audioRoute()
	code, versions, failed := ensure(ar, "--check-only")
	if code == 0 {
		return -1
	}
	if code != -1 {
		said("waiting for homebase's cno to be installed (" + versions + ")")
		// No limit: an install waits in line, and the queue limits it once it runs.
		code, versions, failed = ensure(ar, "--no-fetch")
	}
	switch {
	case code == 0:
		return -1
	case code == -1 && failed != "":
		say("warning: cno pre-flight check failed (%s); continuing", failed)
		return -1
	}
	say("refusing to start cno on stale build (%s); run ~/Projects/arc-build/bin/install-app or set STILE_SKIP_CNO_CHECK=1", versions)
	if code > 0 {
		return code
	}
	return 3
}
