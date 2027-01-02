// Package client is everything a person or a script types: run, hold, ls, status, rm, priority, due, reorder, log, calm.
// The command people type: run, hold, ls and the rest.
package client

import (
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"math"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"sync/atomic"
	"syscall"
	"time"

	"jolly/internal/cno"
	"jolly/internal/lead"
	"jolly/internal/machine"
	"jolly/internal/place"
	"jolly/internal/qlog"
	"jolly/internal/sched"
	"jolly/internal/store"
	"jolly/internal/types"
)

const (
	Removed, NotCalm = 75, 76
	PollSec          = 0.5
	KnownRuns        = 3
	UnknownCores     = 2.0
	MemoryMargin     = 1.15
	CalmIdlePct      = 50.0
)

var (
	heavy  = [2]float64{4, 4}
	light  = [2]float64{1, 1.5}
	render = [2]float64{2, 1.5}
)

var classes = map[string][2]float64{"heavy": heavy, "mix": heavy, "build": heavy, "light": light}
var signatures = map[string][2]float64{"cno:mix": heavy, "cno:render": render, "cno:check": light, "bin/build": heavy, "cmake": heavy, "pytest": heavy}
var stopped = map[string]int{"timeout": 124, "memory": 137, "pressure": 137, "processes": 137}
var threadEnv = []string{"CNO_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS", "VECLIB_MAXIMUM_THREADS",
	"NUMEXPR_NUM_THREADS", "RAYON_NUM_THREADS", "CMAKE_BUILD_PARALLEL_LEVEL", "NINJA_JOBS", "CARGO_BUILD_JOBS"}
var priorities = []string{"low", "normal", "high", "urgent"}

func quietSec() float64 {
	if s := types.Getenv("QUIET_SEC"); s != "" {
		if v, err := strconv.ParseFloat(s, 64); err == nil {
			return v
		}
	}
	return 60
}

// said is where the queue talks to the person who runs it; tests read it.
var said io.Writer = os.Stderr

func say(format string, a ...any) {
	fmt.Fprintf(said, "%s: %s\n", types.Name, fmt.Sprintf(format, a...))
}

func die(format string, a ...any) {
	fmt.Fprintf(os.Stderr, format+"\n", a...)
	os.Exit(1)
}

func span(sec float64) string {
	s := int(sec)
	if s >= 3600 {
		return fmt.Sprintf("%dh%02dm", s/3600, s%3600/60)
	}
	return fmt.Sprintf("%dm%02ds", s/60, s%60)
}

func now() float64 { return float64(time.Now().UnixNano()) / 1e9 }

func round(x float64, places int) float64 {
	p := math.Pow(10, float64(places))
	return math.RoundToEven(x*p) / p
}

func contains(xs []string, s string) bool {
	for _, x := range xs {
		if x == s {
			return true
		}
	}
	return false
}

func isDigits(s string) bool {
	_, err := strconv.ParseUint(s, 10, 64)
	return err == nil
}

func trunc(s string, n int) string {
	if len(s) > n {
		return s[:n]
	}
	return s
}

// ---- the leader

const (
	beatFresh = 3.0
	spawnSec  = 5.0
)

var leaderlessSince time.Time

func beatStale() float64 { return machine.ForcedFloat("beat_stale_sec", 30) }

// leaderProgram is what the leader runs: for the queue everybody shares, the installed one; this program otherwise.
func leaderProgram(d store.Dirs) string {
	exe, _ := os.Executable()
	home, _ := os.UserHomeDir()
	if filepath.Clean(d.Root) != filepath.Join(home, ".cache", types.Name) {
		return exe
	}
	if installed, err := filepath.EvalSymlinks(filepath.Join(home, "bin", types.Name)); err == nil {
		if st, err := os.Stat(installed); err == nil && st.Mode().IsRegular() {
			return installed
		}
	}
	return exe
}

// EnsureLeader starts the leader if there is none, and replaces one that has stopped working: a frozen process keeps its lock.
func EnsureLeader(d store.Dirs) {
	age, has := d.BeatAge()
	locked, _ := store.LockedElsewhere(d.Leader)
	if (has && age >= 0 && age < beatFresh) || locked {
		var info struct {
			PID   int     `json:"pid"`
			Start float64 `json:"start"`
		}
		if has && age > beatStale() && store.ReadJSON(d.LeaderInfo, &info) && machine.SameStart(machine.Started(info.PID), info.Start) {
			_ = machine.Signal(info.PID, syscall.SIGKILL)
		}
		leaderlessSince = time.Time{}
		return
	}
	if leaderlessSince.IsZero() {
		leaderlessSince = time.Now()
	}
	turn, err := os.OpenFile(d.Spawn, os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o644)
	if err != nil {
		return
	}
	defer turn.Close()
	// One at a time, but a process somebody stopped with ctrl-Z in here does not keep the queue without a leader.
	if !store.TryLock(turn, syscall.LOCK_EX) && time.Since(leaderlessSince).Seconds() < 2*spawnSec {
		return
	}
	exe := leaderProgram(d)
	var env []string
	for _, kv := range os.Environ() {
		k := strings.SplitN(kv, "=", 2)[0]
		if k == "HOME" || k == "PATH" || k == "USER" || k == "LANG" || k == "TMPDIR" || (types.Ours(k) && k != types.Var("JOB") && k != "SIMQ_JOB") {
			env = append(env, kv)
		}
	}
	lg, _ := os.OpenFile(filepath.Join(d.Root, "leader.log"), os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o644)
	cmd := exec.Command(exe, "lead")
	cmd.Env, cmd.Dir, cmd.Stdout, cmd.Stderr = env, "/", lg, lg
	cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
	if cmd.Start() == nil {
		go func() { _ = cmd.Wait() }()
	}
	until := time.Now().Add(spawnSec * time.Second)
	for {
		if l, _ := store.LockedElsewhere(d.Leader); l || time.Now().After(until) {
			break
		}
		time.Sleep(50 * time.Millisecond)
	}
}

// ---- options

type Opts struct {
	Label, Priority, Due, Class, Kind, OpsSlug string
	Needs                                      []string
	Timeout                                    float64
	Cores, RAM, MaxRAM, Calm                   float64
	NoAutoOffload, ReadsOnly                   bool
}

func amount(text string) (float64, bool) {
	v, err := strconv.ParseFloat(text, 64)
	return v, err == nil && v > 0 && !math.IsInf(v, 0)
}

// Parse reads the options of a verb; the rest is what follows them.
func Parse(argv []string, verb string) (Opts, []string) {
	o := Opts{Timeout: 30, Priority: "normal", Kind: "sim"}
	for len(argv) > 0 && strings.HasPrefix(argv[0], "-") {
		flag := argv[0]
		argv = argv[1:]
		if flag == "--" {
			break
		}
		val := func(what string) string {
			if len(argv) == 0 {
				die("%s %s: %s is %s", types.Name, verb, flag, what)
			}
			v := argv[0]
			argv = argv[1:]
			return v
		}
		num := func(what string) float64 {
			v, ok := amount(val(what))
			if !ok {
				die("%s %s: %s is %s", types.Name, verb, flag, what)
			}
			return v
		}
		switch flag {
		case "-h", "--help":
			fmt.Print(Usage())
			os.Exit(0)
		case "--label":
			o.Label = val("text")
		case "--timeout":
			o.Timeout = num("a number of minutes")
		case "--priority":
			o.Priority = val("one of " + strings.Join(priorities, ", "))
			if !contains(priorities, o.Priority) {
				die("%s %s: %s is one of %s", types.Name, verb, flag, strings.Join(priorities, ", "))
			}
		case "--due":
			s, err := ParseDeadline(val("a time such as 22:00 CET or +90m"))
			if err != nil {
				die("%s %s: %s is a time such as 22:00 CET or +90m", types.Name, verb, flag)
			}
			o.Due = s
		case "--cores":
			o.Cores = num("a positive number")
		case "--ram":
			o.RAM = num("a positive number of GB")
		case "--max-ram":
			o.MaxRAM = num("a positive number of GB")
		case "--class":
			o.Class = val("one of heavy, mix, build, light")
			if _, ok := classes[o.Class]; !ok {
				die("%s %s: %s is one of heavy, mix, build, light", types.Name, verb, flag)
			}
		case "--kind":
			o.Kind = val("sim or heavy")
			if !contains([]string{"sim", "heavy"}, o.Kind) {
				die("%s %s: %s is sim or heavy", types.Name, verb, flag)
			}
		case "--calm-minutes":
			o.Calm = num("a number of minutes")
		case "--ops-slug":
			o.OpsSlug = val("a slug")
		case "--needs":
			names, err := place.KnownNeeds(val("names"))
			if err != nil {
				die("%s %s: %s: %v", types.Name, verb, flag, err)
			}
			o.Needs = names
		case "--heavy":
			o.Kind = "heavy"
		case "--calm":
			if o.Calm == 0 {
				o.Calm = 60
			}
		case "--no-auto-offload":
			o.NoAutoOffload = true
		case "--reads-only":
			o.ReadsOnly = true
		default:
			die("%s %s: no option %s; see %s --help", types.Name, verb, flag, types.Name)
		}
	}
	return o, argv
}

// ---- what a job is

var wrappers = regexp.MustCompile(`(?i)^(bash|sh|zsh|env|nice|python[\d.]*|time|sleep)$`)
var optionish = regexp.MustCompile(`^(-|[\d.]+$|\w+=)`)

// Program is the word of argv that names what runs, past the shells and interpreters in front of it, or "".
func Program(argv []string) string {
	for _, w := range argv {
		if w == "-c" || w == "-m" || w == "-e" {
			return ""
		}
		if !(wrappers.MatchString(filepath.Base(w)) || optionish.MatchString(w)) {
			return w
		}
	}
	return ""
}

func ReadsOnly(argv []string) bool {
	p := Program(argv)
	if p == "" {
		return false
	}
	path, err := exec.LookPath(p)
	if err != nil {
		path = p
	}
	b, err := os.ReadFile(path)
	if err != nil {
		return false
	}
	lines := strings.SplitN(string(b), "\n", 101)
	if len(lines) > 100 {
		lines = lines[:100]
	}
	for _, l := range lines {
		if said, ok := types.Marker(l); ok && said == "reads-only" {
			return true
		}
	}
	return false
}

var cnoRe = regexp.MustCompile(`\bcno\s+(?:\S+\s+)*?(mix|render|check)\b`)
var kinds = []struct{ name, pattern string }{{"bin/build", `(^|[\s/])bin/build\b`}, {"cmake", `\b(cmake|ninja)\b`}, {"pytest", `\bpytest\b`}}

// Signature is the kind of command argv is, for the memory and cores it is known to use, or "".
func Signature(argv []string) string {
	text := strings.Join(argv, " ")
	if m := cnoRe.FindStringSubmatch(text); m != nil {
		return "cno:" + m[1]
	}
	for _, k := range kinds {
		if regexp.MustCompile(k.pattern).MatchString(text) {
			return k.name
		}
	}
	if p := Program(argv); p != "" {
		return filepath.Base(p)
	}
	return ""
}

func repository() string {
	git := strings.TrimSpace(machine.Output(5*time.Second, "git", "rev-parse", "--path-format=absolute", "--git-common-dir"))
	if git == "" {
		return ""
	}
	return strings.TrimSuffix(filepath.Base(strings.TrimSuffix(git, "/.git")), ".git")
}

func maxOf(xs []float64) float64 {
	m := 0.0
	for _, x := range xs {
		m = math.Max(m, x)
	}
	return m
}

// Reservation is what the job gets for its whole run: asked for, or the default and the memory its kind has needed before.
func Reservation(d store.Dirs, argv []string, o Opts) map[string]any {
	kind := Signature(argv)
	sig := kind
	if kind != "" {
		if repo := repository(); repo != "" {
			sig = repo + ":" + kind
		}
	}
	cr, ok := classes[o.Class]
	if !ok {
		if cr, ok = signatures[kind]; !ok {
			cr = light
			if o.Kind == "heavy" {
				cr = heavy
			}
		}
	}
	peaks, runs := map[string][]float64{}, map[string][]float64{}
	store.ReadJSON(d.Learned, &peaks)
	store.ReadJSON(d.LearnedCores, &runs)
	seen := peaks[sig]
	if len(seen) == 0 {
		seen = peaks[kind]
	}
	asked := [2]float64{cr[0], math.Max(cr[1], MemoryMargin*maxOf(seen))}
	if o.Cores != 0 {
		asked[0] = o.Cores
	}
	if o.RAM != 0 {
		asked[1] = o.RAM
	}
	mc, mr := machine.FullBudget(machine.Read())
	held := [2]float64{math.Min(asked[0], mc), math.Min(asked[1], mr)}
	if (o.Cores != 0 || o.RAM != 0) && held != asked {
		say("asked for %g cores and %.1f GB; this machine gives %g and %.1f", asked[0], asked[1], held[0], held[1])
	}
	var known any
	booked := o.Cores
	if booked == 0 {
		booked = UnknownCores
	}
	if r := runs[sig]; len(r) >= KnownRuns {
		sum := 0.0
		for _, x := range r {
			sum += x
		}
		k := round(math.Max(lead.LeastCores, sum/float64(len(r))), 2)
		known, booked = k, k
	}
	res := map[string]any{"cores": held[0], "known_cores": known, "req_cores": math.Min(held[0], booked), "req_ram_gb": round(held[1], 2), "sig": nil}
	if sig != "" {
		res["sig"] = sig
	}
	return res
}

func given(j store.Job) float64 {
	if c := j.F("cores"); c != 0 {
		return c
	}
	return j.F("req_cores")
}

func describe(j store.Job) string {
	var tags []string
	if p := j.S("priority"); p != "" && p != "normal" {
		tags = append(tags, p)
	}
	if j.S("due_at") != "" {
		tags = append(tags, FormatDue(j.S("due_at")))
	}
	if j.S("kind") == "heavy" {
		tags = append(tags, "heavy")
	}
	who := j.S("session")
	if who == "" {
		who = "pid " + strconv.Itoa(j.I("pid"))
	}
	s := fmt.Sprintf("#%d %s: %s", j.ID(), who, j.S("label"))
	for _, t := range tags {
		s += " [" + t + "]"
	}
	return s
}

func sessionName(pid int, t machine.Table) string {
	home, _ := os.UserHomeDir()
	for p, n := pid, 0; n < 64; n++ {
		pr, ok := t[p]
		if !ok || pr.PPID <= 1 {
			break
		}
		p = pr.PPID
		var info map[string]any
		if store.ReadJSON(filepath.Join(home, ".claude/sessions", strconv.Itoa(p)+".json"), &info) {
			s, _ := info["name"].(string)
			return s
		}
	}
	return ""
}

func workerName() string {
	name := strings.TrimSpace(os.Getenv("BOARD_WORKER"))
	if name != "" {
		if strings.HasPrefix(name, "w-") {
			return name
		}
		return "w-" + name
	}
	if pane := os.Getenv("TMUX_PANE"); pane != "" && os.Getenv("TMUX") != "" { // unnamed, tmux answers with the session somebody used last
		name = strings.TrimSpace(machine.Output(5*time.Second, "tmux", "display-message", "-p", "-t", pane, "#S"))
	}
	if strings.HasPrefix(name, "w-") {
		return name
	}
	return ""
}

// ---- waiting

func publish(d store.Dirs, j store.Job) *os.File {
	id, lock, err := d.Claim()
	if err != nil {
		die("%s: %v", types.Name, err)
	}
	j["id"], j["state"], j["enqueued"] = id, "waiting", now()
	j["pid_start"] = machine.Started(os.Getpid())
	j["log_path"] = qlog.Path(id)
	j["at"] = lead.OrderNumber(j)
	// STILE_FOR: the computer that placed it here, which has it on its record already
	var sender map[string]any
	if err := json.Unmarshal([]byte(types.Getenv("FOR")), &sender); err != nil || len(sender) == 0 {
		b := make([]byte, 6)
		_, _ = rand.Read(b)
		sender = map[string]any{"uid": machine.Hostname() + "-" + hex.EncodeToString(b), "worker": workerName()}
	}
	os.Unsetenv(types.Var("FOR"))
	os.Unsetenv("SIMQ_FOR")
	for k, v := range sender {
		j[k] = v
	}
	_ = d.Record(j, "queued", j.F("enqueued"), map[string]any{"label": j["label"], "cores": j["req_cores"], "ram_gb": j["req_ram_gb"]})
	if err := store.WriteJSON(d.JobPath(id), j); err != nil {
		die("%s: %v", types.Name, err)
	}
	return lock
}

// waitForRoom returns the job once the leader has started it, or nil if it was taken out of line. elsewhere is asked
// every pass: it may run the job on another computer, and then its end is returned instead.
func waitForRoom(d store.Dirs, j store.Job, waitLimit float64, stillWanted func() bool, elsewhere func() *placed) (store.Job, *placed) {
	var said string
	warned := false
	for {
		EnsureLeader(d)
		cur := d.ReadJob(j.ID())
		if cur == nil || !stillWanted() {
			return nil, nil
		}
		if cur.S("state") == "running" {
			return cur, nil
		}
		var line struct {
			Order   []int             `json:"order"`
			Why     map[string]string `json:"why"`
			Running []int             `json:"running"`
		}
		store.ReadJSON(d.Line, &line)
		for i, id := range line.Order {
			if id != j.ID() {
				continue
			}
			why := line.Why[strconv.Itoa(id)]
			first, _, _ := strings.Cut(why, " ")
			state := fmt.Sprint(i+1, line.Running, first)
			if state != said {
				said = state
				var run []string
				for _, r := range line.Running {
					if rj := d.ReadJob(r); rj != nil && rj.S("state") == "running" {
						run = append(run, fmt.Sprintf("%s (for %s)", describe(rj), span(now()-rj.F("started"))))
					}
				}
				held := ""
				if why != "" {
					held = ", held back: " + why
				}
				say("#%d waiting, %d in line%s; running: %s", id, i+1, held, strings.Join(run, "; "))
			}
		}
		if p := elsewhere(); p != nil {
			return nil, p
		}
		if w := now() - j.F("enqueued"); w > waitLimit && !warned {
			warned = true
			say("#%d warning: waited %s, past its limit of %s", j.ID(), span(w), span(waitLimit))
		}
		time.Sleep(time.Duration(PollSec * float64(time.Second)))
	}
}

// calmWithin waits until the machine has room for a recording: the CPU's idle share decides, not the load average.
func calmWithin(minutes float64, wanted func() bool) bool {
	until := time.Now().Add(time.Duration(minutes * 60 * float64(time.Second)))
	said := time.Now().Add(-time.Hour)
	for wanted() {
		before := machine.CPUTicks()
		time.Sleep(time.Duration(quietSec() * float64(time.Second)))
		busy := machine.BusyPct(before, machine.CPUTicks())
		measured := "no CPU reading"
		if busy >= 0 {
			measured = fmt.Sprintf("CPU %.0f%% idle over %g s, calm at %g%%", 100-busy, quietSec(), CalmIdlePct)
		}
		if busy >= 0 && 100-busy >= CalmIdlePct {
			say("calm, %s", measured)
			return true
		}
		if time.Now().After(until) {
			say("not calm in %g minutes (%s); a recording now would stutter", minutes, measured)
			return false
		}
		if time.Since(said).Seconds() > 300 {
			say("waiting for calm, %s", measured)
			said = time.Now()
		}
	}
	return false
}

// ---- running

func cgroupWrap(j store.Job, argv []string) []string {
	if types.Getenv("NO_CGROUP") == "1" {
		return argv
	}
	sr, err := exec.LookPath("systemd-run")
	if err != nil {
		return argv
	}
	scope := []string{sr, "--user", "--scope", "--quiet"}
	probe := exec.Command(scope[0], append(append([]string{}, scope[1:]...), "-p", "MemoryMax=1G", "true")...)
	done := make(chan error, 1)
	go func() { done <- probe.Run() }()
	select {
	case e := <-done:
		if e != nil {
			return argv
		}
	case <-time.After(10 * time.Second):
		_ = probe.Process.Kill()
		return argv
	}
	cores, ram := given(j), j.F("req_ram_gb")
	most := j.F("max_ram_gb")
	if most == 0 {
		most = math.Max(2*ram, 8)
	}
	limits := [][2]string{{"CPUQuota", fmt.Sprintf("%d%%", int(cores*100))}, {"MemoryHigh", fmt.Sprintf("%dM", int(math.Min(1.5*ram, most)*1024))},
		{"MemoryMax", fmt.Sprintf("%dM", int(most*1024))}, {"TasksMax", strconv.Itoa(int(math.Max(64, float64(int(cores*32)))))}}
	out := scope
	for _, l := range limits {
		out = append(out, "-p", l[0]+"="+l[1])
	}
	return append(append(out, "--"), argv...)
}

func contained(j store.Job, argv []string) []string {
	if j.S("kind") == "heavy" && argv[0] != "nice" {
		argv = append([]string{"nice", "-n", "10"}, argv...)
	}
	if machine.Linux {
		return cgroupWrap(j, argv)
	}
	if _, err := os.Stat("/usr/sbin/taskpolicy"); err == nil {
		return append([]string{"/usr/sbin/taskpolicy", "-c", "utility"}, argv...)
	}
	return argv
}

// JobEnv is the environment for the command, every thread count in it at most the cores the job was given.
func JobEnv(j store.Job) []string {
	env := map[string]string{}
	var order []string
	for _, kv := range os.Environ() {
		p := strings.SplitN(kv, "=", 2)
		env[p[0]] = p[1]
		order = append(order, p[0])
	}
	handed := append(types.Vars("JOB"), types.Vars("CEILING_GB")...)
	for _, k := range types.Vars("JOB") {
		env[k] = strconv.Itoa(j.ID())
	}
	for _, k := range types.Vars("CEILING_GB") {
		env[k] = fmt.Sprintf("%.2f", lead.CeilingGB(j))
	}
	most := int(math.Max(1, round(given(j), 0)))
	for _, k := range threadEnv {
		if n, err := strconv.Atoi(strings.TrimSpace(env[k])); err == nil && n > 0 && n < most {
			env[k] = strconv.Itoa(n)
		} else {
			env[k] = strconv.Itoa(most)
		}
	}
	var out []string
	seen := map[string]bool{}
	for _, k := range append(append(order, handed...), threadEnv...) {
		if !seen[k] {
			seen[k] = true
			out = append(out, k+"="+env[k])
		}
	}
	return out
}

func stopMarkOf(d store.Dirs, j store.Job) map[string]any {
	if cur := d.ReadJob(j.ID()); cur != nil {
		return cur.Map("stop")
	}
	return nil
}

// shim holds the command back until its process group is on disk: a queue process killed in between would leave a
// command nobody knows. Descriptor 3 is the pipe; closing it without a byte means do not run.
const shim = `read -r _ <&3 || exit 1; exec 3<&-; exec "$@"`

func forwardSignals(pgid int) chan os.Signal {
	ch := make(chan os.Signal, 4)
	signalNotify(ch)
	go func() {
		for s := range ch {
			if sig, ok := s.(syscall.Signal); ok {
				_ = machine.SignalGroup(pgid, sig)
			}
		}
	}()
	return ch
}

func execute(d store.Dirs, j store.Job, argv []string, runLimit float64) int {
	say("#%d running with %g cores (%g booked) and %.1f GB, stopped above %.1f GB or %g minutes", j.ID(), given(j), j.F("req_cores"),
		j.F("req_ram_gb"), lead.CeilingGB(j), j.F("timeout_min"))
	lg := qlog.Open(j.S("log_path"))
	defer lg.Close()
	pr, pw, _ := os.Pipe()
	full := append([]string{"-c", shim, "sh"}, contained(j, argv)...)
	cmd := exec.Command("/bin/sh", full...)
	cmd.Env = JobEnv(j)
	cmd.ExtraFiles = []*os.File{pr}
	cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
	// Pipes of its own: Wait closes those of StdoutPipe as the command exits, and what a short job wrote was lost.
	so, sow, _ := os.Pipe()
	se, sew, _ := os.Pipe()
	cmd.Stdout, cmd.Stderr = sow, sew
	err := cmd.Start()
	sow.Close()
	sew.Close()
	if err != nil {
		so.Close()
		se.Close()
		say("%s: %v", argv[0], err)
		return 127
	}
	pr.Close()
	done := make(chan struct{}, 2)
	go func() { qlog.Tee(so, &syncOut{os.Stdout}, lg); so.Close(); done <- struct{}{} }()
	go func() { qlog.Tee(se, &syncOut{os.Stderr}, lg); se.Close(); done <- struct{}{} }()
	_ = store.WriteJSON(filepath.Join(d.Runs, strconv.Itoa(j.ID())+".json"), map[string]any{"pgid": cmd.Process.Pid, "start": machine.Started(cmd.Process.Pid)})
	if stopMarkOf(d, j) == nil {
		_, _ = pw.Write([]byte("1\n"))
	}
	pw.Close()
	sigs := forwardSignals(cmd.Process.Pid)
	defer signalStop(sigs)
	began := time.Now()
	warned := false
	exited := make(chan error, 1)
	go func() { exited <- cmd.Wait() }()
loop:
	for {
		select {
		case err = <-exited:
			break loop
		case <-time.After(time.Second):
			EnsureLeader(d)
		}
		if ran := time.Since(began).Seconds(); ran > runLimit && !warned {
			warned = true
			say("#%d warning: has run %s, past its limit of %s from earlier runs of `%s`", j.ID(), span(ran), span(runLimit), trunc(j.S("label"), 80))
		}
	}
	for range 2 { // a process it left behind may hold the pipe open for ever
		select {
		case <-done:
		case <-time.After(2 * time.Second):
		}
	}
	return exitOf(err)
}

type syncOut struct{ f *os.File }

func (s *syncOut) Write(p []byte) (int, error) { _, _ = s.f.Write(p); return len(p), nil }

func exitOf(err error) int {
	if err == nil {
		return 0
	}
	if ee, ok := err.(*exec.ExitError); ok {
		if ws, ok := ee.Sys().(syscall.WaitStatus); ok && ws.Signaled() {
			return 128 + int(ws.Signal())
		}
		return ee.ExitCode()
	}
	return 1
}

func exitCode(d store.Dirs, j store.Job, code int) int {
	stop := stopMarkOf(d, j)
	if stop == nil {
		return code
	}
	text, _ := stop["text"].(string)
	say("#%d %s", j.ID(), text)
	why, _ := stop["why"].(string)
	if c, ok := stopped[why]; ok {
		return c
	}
	if code != 0 {
		return code
	}
	return 128 + int(syscall.SIGTERM)
}

func finish(d store.Dirs, j store.Job, code int, lock *os.File) {
	ended := now()
	rec := map[string]any{"ended": ended, "code": code}
	for _, k := range []string{"image", "image_id"} {
		if v := j.S(k); v != "" {
			rec[k] = v
		}
	}
	if j.Has("started") {
		rec["id"], rec["started"] = j.ID(), j["started"]
		_ = store.WriteJSON(filepath.Join(d.Ended, strconv.Itoa(j.ID())+".json"), rec)
	} else if _, err := os.Stat(d.JobPath(j.ID())); err == nil {
		_ = store.WriteJSON(filepath.Join(d.Runs, strconv.Itoa(j.ID())+".json"), rec)
	}
	if v := d.ReadJob(j.ID()).F("idle_sec"); v != 0 {
		j["idle_sec"] = v
	}
	lock.Close()
	started := j.F("started")
	if started == 0 {
		started = ended
	}
	idle := ""
	if j.F("idle_sec") >= 1 {
		idle = fmt.Sprintf(" (%ds of it waiting for other work)", int(j.F("idle_sec")))
	}
	say("#%d on %s done: waited %ds, ran %ds%s, exit %d", j.ID(), machine.Hostname(), int(started-j.F("enqueued")), int(ended-started), idle, code)
	record(j, code, ended)
	Reap(d)
	os.Exit(code)
}

// Run is `run`.
func Run(d store.Dirs, args []string) {
	o, argv := Parse(args, "run")
	if len(argv) == 0 {
		die("%s run: no command; usage: %s run [--label TEXT] [--heavy] -- CMD ARGS...", types.Name, types.Name)
	}
	path, err := exec.LookPath(argv[0])
	if err != nil {
		say("%s: no such command", argv[0])
		os.Exit(127)
	}
	if code := cno.RefuseOnRedMain(argv); code >= 0 {
		os.Exit(code)
	}
	table := machine.Processes()
	if types.Switch() == "off" || types.Getenv("JOB") != "" {
		_ = syscall.Exec(path, argv, os.Environ())
	}
	above := map[int]bool{}
	for p, n := os.Getpid(), 0; n < 64; n++ {
		pr, ok := table[p]
		if !ok || pr.PPID <= 1 {
			break
		}
		p = pr.PPID
		above[p] = true
	}
	for _, j := range d.ReadJobs() {
		if j.B("held") && j.S("state") == "running" && above[j.I("pid")] { // never queued for more than the slot holds
			_ = syscall.Exec(path, argv, JobEnv(j))
		}
	}
	if o.Kind == "sim" && machine.Read().OnBattery {
		die("%s: not run. This Mac is on battery, and a simulator empties it faster than everything else together.\nPush your branch and run it on homebase: ssh homebase '~/bin/%s run -- bash -c \"cd DIR && CMD\"'", types.Name, types.Name)
	}
	label := o.Label
	if label == "" {
		label = trunc(strings.Join(argv, " "), 160)
	}
	cwd, _ := os.Getwd()
	prog := Program(argv)
	if found, err := exec.LookPath(prog); err == nil && prog != "" {
		prog = found
	}
	need := place.Needs(argv, cwd, o.Needs, o.Calm != 0, prog)
	if o.NoAutoOffload {
		need.Stay = "asked for with --no-auto-offload"
	}
	waitLimit, runLimit := limits(label)
	job := store.Job{"pid": os.Getpid(), "priority": o.Priority, "kind": o.Kind, "label": label, "cwd": cwd,
		"session": sessionName(os.Getpid(), table), "timeout_min": o.Timeout, "est_sec": round(math.Min(o.Timeout*60, runLimit), 1), "needs": need,
		"session_id": nil, "caller": nil}
	if v := os.Getenv("CLAUDE_CODE_SESSION_ID"); v != "" {
		job["session_id"] = v
	} else if v := os.Getenv("LC_CLAUDE_SESSION_ID"); v != "" {
		job["session_id"] = v
	}
	if c := strings.Fields(os.Getenv("SSH_CLIENT")); len(c) > 0 {
		job["caller"] = c[0]
	}
	for k, v := range Reservation(d, argv, o) {
		job[k] = v
	}
	if o.ReadsOnly || ReadsOnly(argv) {
		job["reads_only"] = true
	}
	if o.Calm != 0 {
		job["calm"], job["calm_minutes"] = true, o.Calm
	}
	if o.Due != "" {
		job["due_at"] = o.Due
	}
	if o.MaxRAM != 0 {
		job["max_ram_gb"] = o.MaxRAM
	}
	readying := cno.NeedsCurrentCno(argv, cwd)
	if readying {
		job["readying"] = "checking homebase's cno against origin/main"
	}
	cloud := cno.CloudPlan(argv, o.Kind, cwd, o.OpsSlug, o.NoAutoOffload)
	lock := publish(d, job)
	var refused atomic.Int64
	refused.Store(-1)
	ready := make(chan struct{})
	if readying {
		go func() { // homebase's cno is brought up to origin/main while the job stands in line, held back until it is
			defer close(ready)
			set := func(why any) {
				d.Ask([]map[string]any{{"id": job.ID(), "set": map[string]any{"readying": why}}}, 5, func() { EnsureLeader(d) })
			}
			code := cno.MakeCurrent(func(why string) { set(why) })
			refused.Store(int64(code))
			if code < 0 {
				set(nil)
			}
		}()
	} else {
		close(ready)
	}
	granted, done := waitForRoom(d, job, waitLimit, func() bool { return refused.Load() < 0 }, elsewhereFor(d, job, argv, need, cloud))
	if done != nil {
		say("#%d ran on %s, not on %s", job.ID(), done.host, machine.Hostname())
		finish(d, job, done.code, lock)
	}
	if granted != nil {
		<-ready // a leader from before readying could start the job first
	}
	if code := refused.Load(); code >= 0 {
		finish(d, job, int(code), lock)
	}
	if granted == nil {
		say("#%d was removed from the queue", job.ID())
		finish(d, job, Removed, lock)
	}
	job = granted
	if job.B("calm") && !calmWithin(job.F("calm_minutes"), func() bool { return stopMarkOf(d, job) == nil }) {
		finish(d, job, exitCode(d, job, NotCalm), lock)
	}
	if job.S("kind") == "sim" {
		Reap(d) // a killed job's simulators, before this one can start using them
	}
	finish(d, job, exitCode(d, job, execute(d, job, argv, runLimit)), lock)
}

// ---- looking and asking

func everything(d store.Dirs) (running, waiting []store.Job, line map[string]any) {
	var jobs []store.Job
	for _, j := range d.ReadJobs() {
		if d.Alive(j) {
			jobs = append(jobs, j)
		}
	}
	for _, j := range jobs {
		lead.TimeHeld(j)
		if j.S("state") == "running" {
			running = append(running, j)
		}
	}
	store.ReadJSON(d.Line, &line)
	beat, _ := line["beat"].(float64)
	if line == nil || machine.Clock()-beat < 0 || machine.Clock()-beat > 10 {
		before := machine.CPUTicks()
		m := machine.Read()
		rules := machine.PolicyOf(m)
		time.Sleep(200 * time.Millisecond)
		var busy any
		if b := machine.BusyPct(before, machine.CPUTicks()); b >= 0 {
			busy = b
		}
		line = map[string]any{"why": map[string]any{}, "machine": m, "cpu_busy_pct": busy, "mode": rules.Mode, "reason": rules.Reason,
			"stop": rules.Stop, "budget": []any{rules.Cores, rules.RAM}}
	}
	var w []sched.Job
	byID := map[int]store.Job{}
	for _, j := range jobs {
		if j.S("state") == "waiting" {
			w = append(w, lead.ToSched(j))
			byID[j.ID()] = j
		}
	}
	for _, s := range sched.InLine(w) {
		waiting = append(waiting, byID[s.ID])
	}
	return
}

func jf(m map[string]any, k string) float64 { v, _ := m[k].(float64); return v }

func budget(line map[string]any) (float64, float64) {
	switch b := line["budget"].(type) {
	case []any:
		if len(b) == 2 {
			c, _ := b[0].(float64)
			r, _ := b[1].(float64)
			return c, r
		}
	}
	return 0, 0
}

func usedOf(js []store.Job) sched.Budget {
	var sj []sched.Job
	for _, j := range js {
		sj = append(sj, lead.ToSched(j))
	}
	return sched.Used(sj)
}

func usageText(running []store.Job, line map[string]any) string {
	u := usedOf(running)
	bc, br := budget(line)
	busy := ""
	if b, ok := line["cpu_busy_pct"].(float64); ok {
		busy = fmt.Sprintf("; CPU %.0f%% busy", b)
	}
	var why []string
	for _, k := range []string{"reason", "stop"} {
		if s, _ := line[k].(string); s != "" {
			why = append(why, s)
		}
	}
	tail := ""
	if len(why) > 0 {
		tail = "; " + strings.Join(why, " and ")
	}
	return fmt.Sprintf("cores %g/%g, ram %.1f/%.1f GB%s%s", round(u.Cores, 1), bc, u.RAM, br, busy, tail)
}

func asJSON(running, waiting []store.Job, line map[string]any) map[string]any {
	u := usedOf(running)
	bc, br := budget(line)
	raw, _ := json.Marshal(line["machine"])
	mm := map[string]any{}
	_ = json.Unmarshal(raw, &mm)
	capPct := math.Min(85, 100*bc/math.Max(2, jf(mm, "cpus")-2))
	busyV := line["cpu_busy_pct"]
	busy, _ := busyV.(float64)
	oldest, forRoom := 0.0, 0
	why, _ := line["why"].(map[string]any)
	for _, j := range waiting {
		oldest = math.Max(oldest, now()-j.F("enqueued"))
		if w, _ := why[strconv.Itoa(j.ID())].(string); w != sched.SameCheckout {
			forRoom++
		}
	}
	out := map[string]any{}
	for k, v := range mm {
		out[k] = v
	}
	mode, _ := line["mode"].(string)
	out["mode"], out["reason"], out["paused"] = mode, line["reason"], mode == "low_battery"
	out["cpu_busy_pct"], out["cpu_cap_pct"], out["utilization_pct"] = busyV, round(capPct, 1), math.RoundToEven(busy)
	out["at_cap"], out["status"] = busy >= capPct, usageText(running, line)
	out["waiting"], out["waiting_for_room"], out["oldest_wait_sec"] = len(waiting), forRoom, round(oldest, 1)
	out["budget"] = map[string]any{"cores_used": u.Cores, "cores_allocatable": bc, "ram_gb_used": round(u.RAM, 2),
		"ram_gb_allocatable": round(br, 2), "text": usageText(running, line)}
	return out
}

func lsJSON(d store.Dirs) map[string]any {
	running, waiting, line := everything(d)
	why, _ := line["why"].(map[string]any)
	jobs := []any{}
	for _, j := range running {
		jobs = append(jobs, j)
	}
	for _, j := range placedJobs(d) {
		jobs = append(jobs, j)
	}
	for i, j := range waiting {
		c := store.Job{}
		for k, v := range j {
			c[k] = v
		}
		w, _ := why[strconv.Itoa(j.ID())].(string)
		c["queue_pos"], c["sort_order"], c["why"] = i+1, i+1, w
		jobs = append(jobs, c)
	}
	out := asJSON(running, waiting, line)
	out["jobs"] = jobs
	return out
}

func Ls(d store.Dirs, args []string) {
	if contains(args, "--json") {
		b, _ := json.Marshal(lsJSON(d))
		fmt.Println(string(b))
		return
	}
	running, waiting, line := everything(d)
	fmt.Println(usageText(running, line))
	placed := placedJobs(d)
	for _, j := range placed {
		p := j.Map("placed")
		since, _ := p["since"].(float64)
		if since == 0 {
			since = now()
		}
		fmt.Printf("%s%s  [placed on %v for %s: %v]  in %s\n", describe(j), needsTag(j), p["host"], span(now()-since), p["why"], j.S("cwd"))
	}
	for _, j := range running {
		books := fmt.Sprintf("%.2g cores, %g GB", j.F("req_cores"), j.F("req_ram_gb"))
		if j.B("idle") {
			books = fmt.Sprintf("waiting for other work, %.1f GB", j.F("now_gb"))
		}
		fmt.Printf("%s  [running %s, %s]  in %s\n", describe(j), span(now()-j.F("started")), books, j.S("cwd"))
	}
	why, _ := line["why"].(map[string]any)
	for _, j := range waiting {
		w, _ := why[strconv.Itoa(j.ID())].(string)
		where := j.S("placement")
		if where == "" {
			where, _ = j.Map("needs")["stay"].(string)
		}
		tail := ""
		if w != "" {
			tail += ": " + w
		}
		if where != "" {
			tail += "; " + where
		}
		fmt.Printf("%s%s  [waiting %s%s]  in %s\n", describe(j), needsTag(j), span(now()-j.F("enqueued")), tail, j.S("cwd"))
	}
	if len(running) == 0 && len(waiting) == 0 && len(placed) == 0 {
		fmt.Println("nothing running or waiting")
	}
}

func needsTag(j store.Job) string {
	names, _ := j.Map("needs")["names"].([]any)
	if len(names) == 0 {
		return ""
	}
	var s []string
	for _, n := range names {
		s = append(s, fmt.Sprint(n))
	}
	return " {needs " + strings.Join(s, ", ") + "}"
}

func placedJobs(d store.Dirs) []store.Job {
	var out []store.Job
	for _, j := range d.ReadJobs() {
		if j.S("state") == "placed" && d.Alive(j) {
			out = append(out, j)
		}
	}
	sort.Slice(out, func(a, b int) bool { return out[a].ID() < out[b].ID() })
	return out
}

func Status(d store.Dirs, args []string) {
	running, waiting, line := everything(d)
	if contains(args, "--json") {
		b, _ := json.Marshal(asJSON(running, waiting, line))
		fmt.Println(string(b))
		return
	}
	fmt.Println(usageText(running, line))
}

func find(ids []string, among []store.Job) []store.Job {
	var found []store.Job
	for _, i := range ids {
		i = strings.TrimPrefix(i, "#")
		var hit store.Job
		for _, j := range among {
			if strconv.Itoa(j.ID()) == i {
				hit = j
			}
		}
		if hit != nil {
			found = append(found, hit)
		} else {
			say("no job #%s", i)
		}
	}
	return found
}

func tellLeader(d store.Dirs, reqs []map[string]any) {
	if len(reqs) > 0 && !d.Ask(reqs, 5, func() { EnsureLeader(d) }) {
		die("%s: the queue has not answered yet; it does this as soon as it can", types.Name)
	}
}

func Rm(d store.Dirs, ids []string) {
	if len(ids) == 0 {
		die("%s rm: which job? `%s ls` lists them", types.Name, types.Name)
	}
	found := find(ids, d.ReadJobs())
	var reqs []map[string]any
	for _, j := range found {
		reqs = append(reqs, map[string]any{"id": j.ID(), "rm": true})
	}
	tellLeader(d, reqs)
	for _, j := range found {
		verb := "stopped"
		if j.S("state") == "waiting" {
			verb = "removed"
		}
		fmt.Printf("%s: %s %s\n", types.Name, verb, describe(j))
	}
}

func Priority(d store.Dirs, args []string) {
	if len(args) < 2 || !contains(priorities, args[len(args)-1]) {
		die("%s priority: usage: %s priority ID... (%s)", types.Name, types.Name, strings.Join(priorities, "|"))
	}
	found := find(args[:len(args)-1], d.ReadJobs())
	var reqs []map[string]any
	for _, j := range found {
		reqs = append(reqs, map[string]any{"id": j.ID(), "set": map[string]any{"priority": args[len(args)-1]}})
	}
	tellLeader(d, reqs)
	for _, j := range found {
		fmt.Printf("%s: %s -> %s\n", types.Name, describe(j), args[len(args)-1])
	}
}

func Due(d store.Dirs, args []string) {
	if len(args) < 2 {
		die("%s due: usage: %s due ID... (SPEC|--clear)", types.Name, types.Name)
	}
	var when any
	shown := "no deadline"
	if args[len(args)-1] != "--clear" {
		s, err := ParseDeadline(args[len(args)-1])
		if err != nil {
			die("%s due: %v", types.Name, err)
		}
		when, shown = s, s
	}
	found := find(args[:len(args)-1], d.ReadJobs())
	var reqs []map[string]any
	for _, j := range found {
		reqs = append(reqs, map[string]any{"id": j.ID(), "set": map[string]any{"due_at": when}})
	}
	tellLeader(d, reqs)
	for _, j := range found {
		fmt.Printf("%s: %s -> %s\n", types.Name, describe(j), shown)
	}
}

func Reorder(d store.Dirs, args []string) {
	for i := range args {
		args[i] = strings.TrimPrefix(args[i], "#")
	}
	moved := ""
	for i := 0; i < len(args)-1; i++ {
		if args[i] == "--moved" {
			moved = args[i+1]
			args = append(args[:i:i], args[i+2:]...)
			break
		}
	}
	if len(args) == 0 {
		die("%s reorder: usage: %s reorder [--moved ID] ID...", types.Name, types.Name)
	}
	cnt := map[string]int{}
	for _, i := range args {
		if n, err := strconv.Atoi(i); err != nil || n == 0 {
			die("%s reorder: invalid job ID: '%s'", types.Name, i)
		}
		cnt[i]++
		if cnt[i] > 1 {
			die("%s reorder: duplicate job ID: #%s", types.Name, i)
		}
	}
	running, waiting, _ := everything(d)
	known := map[string]store.Job{}
	for _, j := range append(append([]store.Job{}, running...), waiting...) {
		known[strconv.Itoa(j.ID())] = j
	}
	for _, i := range args {
		j, ok := known[i]
		if !ok {
			die("%s: no job #%s", types.Name, i)
		}
		if j.S("state") != "waiting" {
			die("%s reorder: job #%s is %s, not waiting", types.Name, i, j.S("state"))
		}
	}
	if moved != "" && !contains(args, moved) {
		die("%s reorder: #%s is not in the list", types.Name, moved)
	}
	after := 0
	if moved != "" {
		for k, a := range args {
			if a == moved && k > 0 {
				after, _ = strconv.Atoi(args[k-1])
			}
		}
	}
	var sw []sched.Job
	for _, j := range waiting {
		sw = append(sw, lead.ToSched(j))
	}
	var ids []int
	if moved != "" {
		m, _ := strconv.Atoi(moved)
		ids = []int{m}
	} else {
		for _, a := range args {
			n, _ := strconv.Atoi(a)
			ids = append(ids, n)
		}
	}
	changed := sched.Move(sw, ids, after)
	var keys []int
	for i := range changed {
		keys = append(keys, i)
	}
	sort.Ints(keys)
	var reqs []map[string]any
	for _, i := range keys {
		reqs = append(reqs, map[string]any{"id": i, "set": map[string]any{"at": changed[i]}})
	}
	tellLeader(d, reqs)
	for i := range sw {
		if at, ok := changed[sw[i].ID]; ok {
			sw[i].At = at
		}
	}
	var out []string
	for _, j := range sched.InLine(sw) {
		out = append(out, fmt.Sprintf("#%d", j.ID))
	}
	fmt.Printf("%s: queue -> %s\n", types.Name, strings.Join(out, " "))
}

func Log(d store.Dirs, args []string) {
	tail := 120
	var ids []string
	for len(args) > 0 {
		a := args[0]
		args = args[1:]
		switch {
		case a == "--all":
			tail = 0
		case (a == "--tail" || a == "-n") && len(args) > 0 && isDigits(args[0]):
			tail, _ = strconv.Atoi(args[0])
			args = args[1:]
		case strings.HasPrefix(a, "--tail=") && isDigits(a[7:]):
			tail, _ = strconv.Atoi(a[7:])
		default:
			ids = append(ids, strings.TrimPrefix(a, "#"))
		}
	}
	if len(ids) != 1 || !isDigits(ids[0]) {
		die("%s log: usage: %s log ID [--tail N | --all]", types.Name, types.Name)
	}
	id, _ := strconv.Atoi(ids[0])
	if text := qlog.Tail(qlog.Path(id), tail); text != "" {
		fmt.Println(text)
		return
	}
	if j := d.ReadJob(id); j != nil {
		state := "running"
		if j.S("state") == "waiting" {
			state = "queued (waiting for room)"
		}
		fmt.Printf("%s: #%d is %s — no output yet\n", types.Name, id, state)
		return
	}
	fmt.Printf("%s: no log found for job #%d\n", types.Name, id)
}

// Hold: the caller goes on once there is room; a process of its own keeps it until pid exits.
func Hold(d store.Dirs, args []string) {
	if len(args) == 0 || !isDigits(args[0]) {
		die("%s hold: which process? usage: %s hold PID [--label TEXT] [--heavy]", types.Name, types.Name)
	}
	o, extra := Parse(args[1:], "hold")
	if len(extra) > 0 {
		die("%s hold: what is %s? see %s --help", types.Name, extra[0], types.Name)
	}
	pid, _ := strconv.Atoi(args[0])
	start := machine.Started(pid)
	if start == 0 {
		die("%s hold: no process %d", types.Name, pid)
	}
	if types.Getenv("HOLDER") == "" { // the holder is this program again, in a session of its own, so the caller can leave
		exe, _ := os.Executable()
		r, w, _ := os.Pipe()
		cmd := exec.Command(exe, append([]string{"hold"}, args...)...)
		cmd.Env = append(os.Environ(), types.Var("HOLDER")+"=3")
		cmd.ExtraFiles = []*os.File{w}
		cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
		cmd.Stdout, cmd.Stderr = os.Stdout, os.Stderr
		if err := cmd.Start(); err != nil {
			die("%s hold: %v", types.Name, err)
		}
		w.Close()
		b := make([]byte, 1)
		if n, _ := r.Read(b); n == 0 {
			os.Exit(Removed)
		}
		os.Exit(0)
	}
	tell := os.NewFile(3, "tell")
	res := Reservation(d, nil, o)
	job := store.Job{"pid": pid, "holder": os.Getpid(), "held": true, "priority": o.Priority, "kind": o.Kind, "session": "", "cwd": nil,
		"label": o.Label}
	if o.Label == "" {
		job["label"] = fmt.Sprintf("pid %d", pid)
	}
	for k, v := range res {
		job[k] = v
	}
	job["req_cores"] = res["cores"] // all of it, until what runs in it has been measured
	lock := publish(d, job)
	if granted, _ := waitForRoom(d, job, math.Inf(1), func() bool { return !machine.Gone(pid, start) }, func() *placed { return nil }); granted == nil {
		os.Exit(0)
	}
	say("#%d holds room until process %d exits", job.ID(), pid)
	_, _ = tell.Write([]byte("1"))
	tell.Close()
	os.Stdin.Close() // the caller's output stays open as long as anybody holds it
	os.Stdout.Close()
	os.Stderr.Close()
	for !machine.Gone(pid, start) {
		EnsureLeader(d)
		time.Sleep(time.Second)
	}
	lock.Close()
}

func Calm(args []string) {
	m := 60.0
	if len(args) > 0 {
		v, ok := amount(args[0])
		if !ok {
			die("%s calm: minutes", types.Name)
		}
		m = v
	}
	if !calmWithin(m, func() bool { return true }) {
		os.Exit(NotCalm)
	}
}

// Usage is the whole command's help, with the name it was built under.
func Usage() string { return strings.ReplaceAll(helpText, "{name}", types.Name) }

const helpText = `One queue for the heavy work on this machine, shared by every session on it.

  {name} run [OPTIONS] -- CMD ARGS...   wait for room, run CMD, free the room
      --label TEXT        what people see
      --timeout MIN       stop CMD after this long (30)
      --priority LEVEL    low, normal, high or urgent: a head start in line of -6 h, 0, 6 h or 7 days
      --due SPEC          a deadline ("22:00 CET", "+90m", ISO-8601) the place in line allows for
      --heavy             CPU work (a build, tests, a mix): runs under ` + "`" + `nice` + "`" + `, is allowed on battery
      --cores N --ram GB  what CMD gets for its whole run (heavy 4 and 4, else 1 and 1.5; memory is learned). Its thread
                          counts follow N. In the queue it books the cores its kind is known to use (never seen: N,
                          or 2 where N is the default), and after three minutes those it uses itself
      --max-ram GB        stop CMD above this
      --class NAME        heavy, mix, build or light: the default cores and memory
      --reads-only        CMD writes nothing in its checkout: it may run beside others there that say so too. A script says
                          it for itself with a line "# stile: reads-only" among its first hundred
      --calm              a recording: runs alone, once half the CPU is idle over a minute; exit 76 if it
                          never is within --calm-minutes MIN (60)
      --ops-slug SLUG     where a cno job may run instead
      --no-auto-offload   CMD runs on this computer, whichever has room
  {name} hold PID [OPTIONS]             wait for room and keep it until process PID exits (a CI job's runner), with the
                                      --label, --priority, --heavy, --class, --cores and --ram of ` + "`" + `run` + "`" + `; a ` + "`" + `{name} run` + "`" + `
                                      under PID runs inside it at once, its thread counts within the room held.
                                      After three minutes it books the cores PID and all under it use
  {name} ls [--json]                    what runs, what waits and why
  {name} status [--json]                how much of the machine is in use
  {name} log ID [--tail N | --all]      a job's output
  {name} priority ID... LEVEL           change the head start
  {name} due ID... SPEC|--clear         set or clear the deadline
  {name} reorder ID...                  put these waiting jobs first, in this order
  {name} reorder --moved ID ID...       put job ID right after the one before it in this list
  {name} rm ID...                       take a job out of line, or stop it
  {name} reap                           shut down simulators nobody is using
  {name} calm [MIN]                     wait until half the CPU is idle over a minute; exit 76 if it never is

  {name} run -- bin/test
  ssh homebase '~/bin/{name} run --heavy -- bash -c "cd ~/Projects/app && bin/test"'

A job's place in line is the time it was queued less its head start, and never changes by waiting, so every job's turn
comes. The first job without room gets a reservation; later ones run meanwhile only where they cannot delay it. Nothing
starts beside other work while the CPU is busy, whatever is booked, but a job that has waited ten minutes does. No job
is ever paused or restarted for another. Wrap a whole sequence (build, install, launch) in one ` + "`" + `{name} run` + "`" + `: each step
alone would wait behind other people's work. Simulators booted while a job ran are shut down when it ends.

One process, the leader, decides; see go/internal/lead, and go/internal/store for the files. CMD runs with STILE_JOB set,
so a script that queues itself does not wait behind itself. ` + "`" + `STILE=off` + "`" + ` runs CMD at once. Exit codes: CMD's own, 124 past
its timeout, 137 stopped for memory, 75 removed while waiting, 76 never calm.
`
