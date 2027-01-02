package place

import (
	"crypto/sha256"
	_ "embed"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"math"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"

	"jolly/internal/machine"
	"jolly/internal/shell"
	"jolly/internal/store"
	"jolly/internal/types"
)

const (
	ClaimSec  = 45.0  // a job just sent is not yet in the other computer's numbers; it counts against them till then
	DownSec   = 120.0 // a computer that failed is left alone this long
	TunnelSec = 30    // gcloud takes 4 to 7 s to open its tunnel on a busy Mac, and ssh counts them as connecting
	Project   = "impulsearc-ops"
	Zone      = "us-west1-a"
	CloudUser = "bkazez"
	CloudHome = "/srv/ops-home"
	macPath   = "$HOME/.local/bin:$HOME/bin:/opt/homebrew/bin:/usr/local/bin"
)

var cloudWrap = []string{"sudo", "-H", "-u", CloudUser, "env", "HOME=" + CloudHome,
	"PATH=" + CloudHome + "/.local/bin:" + CloudHome + "/bin:/usr/local/bin:/usr/bin:/bin"}

func envFloat(name string, def float64) float64 {
	if v, err := strconv.ParseFloat(os.Getenv(name), 64); err == nil {
		return v
	}
	return def
}

// PlaceAfterSec: a job that starts sooner than this never leaves.
func PlaceAfterSec() float64 { return envFloat("SIMQ_PLACE_AFTER", 10) }
func PlaceEverySec() float64 { return envFloat("SIMQ_PLACE_EVERY", 5) }
func probeSec() float64      { return envFloat("SIMQ_PROBE_SEC", 15) }

// Dockerfile defines what a job that needs nothing named runs in. A computer that lacks the image builds it from this.
//
//go:embed portable.Dockerfile
var Dockerfile string

// Image is that image, named by its definition's hash.
func Image() string {
	if v := os.Getenv("SIMQ_IMAGE"); v != "" {
		return v
	}
	sum := sha256.Sum256([]byte(Dockerfile))
	return "simq-portable:" + hex.EncodeToString(sum[:])[:12]
}

// Host is another computer that may take work.
type Host struct {
	Name   string    `json:"name"`
	OS     string    `json:"os"`
	Cloud  bool      `json:"cloud,omitempty"`
	Offers []string  `json:"offers,omitempty"`
	Image  string    `json:"image,omitempty"`
	Rsh    string    `json:"rsh,omitempty"`  // the ssh-like command that reaches it, in place of ssh
	Wrap   *[]string `json:"wrap,omitempty"` // what runs a command as the right user there
	Home   string    `json:"home,omitempty"`
	Path   string    `json:"path,omitempty"`
}

func defaultHosts() []Host {
	return []Host{
		{Name: "homebase", OS: "macos", Offers: MacOffers},
		{Name: "ops", OS: "linux", Cloud: true, Offers: []string{"linux"}, Image: Image()},
		{Name: "ops-burst", OS: "linux", Cloud: true, Offers: []string{"linux"}, Image: Image()},
	}
}

func (h Host) offers() map[string]bool {
	o := h.Offers
	if len(o) == 0 {
		if h.OS == "macos" {
			o = MacOffers
		} else {
			o = []string{"linux"}
		}
	}
	m := map[string]bool{}
	for _, n := range o {
		m[n] = true
	}
	return m
}

// Hosts is the computers this one may send work to: SIMQ_HOSTS (JSON) or the fleet, without itself.
func Hosts() []Host {
	listed := defaultHosts()
	if v, ok := os.LookupEnv("SIMQ_HOSTS"); ok {
		listed = nil
		_ = json.Unmarshal([]byte(v), &listed)
	}
	me := strings.ToLower(machine.Hostname())
	var out []Host
	for _, h := range listed {
		if strings.ToLower(h.Name) != me {
			out = append(out, h)
		}
	}
	return out
}

// onOps is a variable so a test may be on ops.
var onOps = func() bool { return strings.HasPrefix(strings.ToLower(machine.Hostname()), "ops") }

// noRoute: this computer cannot reach h at all. The Mac is behind a home router and opens its doors to nobody, so only
// it reaches out. That is a fact of the network, not a failure, and is said as such.
func noRoute(h Host) bool { return h.OS == "macos" && h.Rsh == "" && onOps() }

// fromOutside: h is in Google's network and this computer is not. The way in is gcloud's tunnel, key and OS Login user.
var fromOutside = func(h Host) bool {
	if !h.Cloud || onOps() {
		return false
	}
	_, err := exec.LookPath("gcloud")
	return err == nil
}

// Place is the queue's files the other computers' answers are kept in. Not hosts.json: jobs already waiting keep the
// code they started with, and one that could not sign in marked ops down there for all.
type Place struct {
	Cache, Lock, Login string
}

func For(d store.Dirs) Place {
	return Place{Cache: filepath.Join(d.Root, "computers.json"), Lock: filepath.Join(d.Root, "computers.lock"),
		Login: filepath.Join(d.Root, "gcloud-login.json")}
}

// osLogin is the OS Login user gcloud signs in with, asked of gcloud once and kept; "" when gcloud does not say.
func (p Place) osLogin() string {
	var kept struct {
		User string `json:"user"`
	}
	if store.ReadJSON(p.Login, &kept) && kept.User != "" {
		return kept.User
	}
	cmd := exec.Command("gcloud", "compute", "os-login", "describe-profile", "--project="+Project, "--format=value(posixAccounts[0].username)")
	user := strings.TrimSpace(string(runFor(cmd, 30*time.Second).out))
	if user != "" {
		_ = os.MkdirAll(filepath.Dir(p.Login), 0o755)
		_ = store.WriteJSON(p.Login, map[string]string{"user": user})
	}
	return user
}

// rsh is the ssh-like command that reaches h.
func (p Place) rsh(h Host) []string {
	if h.Rsh != "" {
		w, err := shell.Split(h.Rsh)
		if err == nil {
			return w
		}
		return []string{h.Rsh}
	}
	timeout := 5
	if fromOutside(h) {
		timeout = TunnelSec
	}
	base := []string{"ssh", "-o", "BatchMode=yes", "-o", fmt.Sprintf("ConnectTimeout=%d", timeout), "-o", "ServerAliveInterval=10", "-o",
		"ServerAliveCountMax=3", "-o", "StrictHostKeyChecking=no"}
	if fromOutside(h) {
		if user := p.osLogin(); user != "" {
			base = append(base, "-l", user)
		}
		home, _ := os.UserHomeDir()
		base = append(base, "-i", filepath.Join(home, ".ssh/google_compute_engine"), "-o", "IdentitiesOnly=yes")
		base = append(base, "-o", "ProxyCommand="+shell.Join([]string{"gcloud", "compute", "start-iap-tunnel", "%h", "22", "--listen-on-stdin",
			"--project=" + Project, "--zone=" + Zone, "--verbosity=warning"}))
	}
	return base
}

func wrap(h Host) []string {
	if h.Wrap != nil {
		return *h.Wrap
	}
	if h.Cloud {
		return cloudWrap
	}
	return nil
}

// RemoteArgv is the whole ssh command that runs script (a shell line) on h.
func (p Place) RemoteArgv(h Host, script string) []string {
	path := h.Path
	if path == "" && h.OS == "macos" {
		path = macPath
	}
	body := script
	if path != "" {
		body = `PATH="` + path + `:$PATH"; ` + script
	}
	return append(append(p.rsh(h), h.Name), shell.Join(append(append(append([]string{}, wrap(h)...), "sh", "-c"), body)))
}

var (
	lookupFailed = regexp.MustCompile(`\b4047\b|Failed to lookup instance`)
)

// sshTrouble is why ssh failed, from what it printed: the cause is often not the last line, which only says that the
// connection closed.
func sshTrouble(err string, code int) string {
	if code == 255 && strings.Contains(err, "Permission denied") { // 255 is ssh itself, not the command it ran there
		return "login refused"
	}
	if lookupFailed.MatchString(err) {
		return "switched off"
	}
	var lines []string
	for _, l := range strings.Split(err, "\n") {
		if l = strings.TrimSpace(l); l != "" {
			lines = append(lines, l)
		}
	}
	if len(lines) == 0 {
		return fmt.Sprintf("no answer (exit %d)", code)
	}
	last := lines[len(lines)-1]
	if len(last) > 160 {
		last = last[:160]
	}
	return last
}

type result struct {
	out, err []byte
	code     int
	timedOut bool
	failed   error
}

// runFor runs cmd with nothing on its input, in a session of its own, and kills its whole group past timeout.
func runFor(cmd *exec.Cmd, timeout time.Duration) result {
	var out, errb strings.Builder
	cmd.Stdout, cmd.Stderr = &out, &errb
	cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
	if err := cmd.Start(); err != nil {
		return result{failed: err, code: -1}
	}
	done := make(chan error, 1)
	go func() { done <- cmd.Wait() }()
	r := result{}
	select {
	case err := <-done:
		r.code = exitOf(err)
	case <-time.After(timeout):
		_ = machine.SignalGroup(cmd.Process.Pid, syscall.SIGKILL)
		<-done
		r.timedOut, r.code = true, -1
	}
	r.out, r.err = []byte(out.String()), []byte(errb.String())
	return r
}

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

// Status is what a computer's queue says of itself (`status --json`), or {"error": why there is none}.
type Status map[string]any

func (s Status) f(k string, def float64) float64 {
	if v, ok := s[k].(float64); ok {
		return v
	}
	return def
}

func (s Status) Err() string { e, _ := s["error"].(string); return e }

func (p Place) probe(h Host) Status {
	timeout := time.Duration(TunnelSec+10) * time.Second
	argv := p.RemoteArgv(h, types.Name+" status --json")
	r := runFor(exec.Command(argv[0], argv[1:]...), timeout)
	switch {
	case r.timedOut:
		return Status{"error": fmt.Sprintf("no answer in %d s", TunnelSec+10)}
	case r.failed != nil:
		return Status{"error": r.failed.Error()}
	case r.code != 0:
		why := sshTrouble(string(r.err), r.code)
		if why == "login refused" && fromOutside(h) {
			os.Remove(p.Login) // the user may have changed: the next probe asks gcloud again
		}
		return Status{"error": why}
	}
	lines := strings.Split(strings.TrimSpace(string(r.out)), "\n")
	var st Status
	if json.Unmarshal([]byte(lines[len(lines)-1]), &st) != nil || st == nil {
		return Status{"error": "its " + types.Name + " gave no status"}
	}
	return st
}

// probe is a variable so a test may stand in for the other computers.
var probe = Place.probe

type cacheEntry struct {
	At     float64     `json:"at,omitempty"`
	Down   float64     `json:"down,omitempty"`
	Why    string      `json:"why,omitempty"`
	Status Status      `json:"status,omitempty"`
	Taken  [][]float64 `json:"taken,omitempty"`
}

// open gives change the cache of what the other computers last said, locked for whoever changes it.
func (p Place) open(change func(map[string]*cacheEntry)) {
	_ = os.MkdirAll(filepath.Dir(p.Lock), 0o755)
	lock, err := os.OpenFile(p.Lock, os.O_CREATE|os.O_RDWR, 0o644)
	if err != nil {
		return
	}
	defer lock.Close()
	_ = syscall.Flock(int(lock.Fd()), syscall.LOCK_EX)
	data := map[string]*cacheEntry{}
	store.ReadJSON(p.Cache, &data)
	change(data)
	_ = store.WriteJSON(p.Cache, data)
}

func entry(data map[string]*cacheEntry, name string) *cacheEntry {
	if data[name] == nil {
		data[name] = &cacheEntry{}
	}
	return data[name]
}

func now() float64 { return float64(time.Now().UnixNano()) / 1e9 }

// Survey is {name: status, or {"error": why}} of hs, each asked at most every probeSec by whichever job needs it first.
// at 0 is now.
func (p Place) Survey(hs []Host, at float64) map[string]Status {
	if at == 0 {
		at = now()
	}
	var reach, stale []Host
	for _, h := range hs {
		if !noRoute(h) {
			reach = append(reach, h)
		}
	}
	p.open(func(data map[string]*cacheEntry) {
		for _, h := range reach {
			e := data[h.Name]
			if e == nil || at-e.At >= probeSec() && at >= e.Down {
				if e == nil {
					e = &cacheEntry{Status: Status{"error": "asked just now"}}
					data[h.Name] = e
				}
				e.At = at
				stale = append(stale, h)
			}
		}
	})
	// Asked with the cache open to all: a job that waits for its lock does not notice that it was started here.
	answers := make([]Status, len(stale))
	var wg sync.WaitGroup
	for i, h := range stale {
		wg.Add(1)
		go func() { defer wg.Done(); answers[i] = probe(p, h) }()
	}
	wg.Wait()
	out := map[string]Status{}
	p.open(func(data map[string]*cacheEntry) {
		for i, h := range stale {
			e := entry(data, h.Name)
			e.Status = answers[i]
			if why := answers[i].Err(); why != "" {
				e.Down, e.Why = at+DownSec, why
			}
		}
		for _, h := range reach {
			e := entry(data, h.Name)
			if at < e.Down {
				why := e.Why
				if why == "" {
					why = "unreachable"
				}
				out[h.Name] = Status{"error": why}
			} else {
				out[h.Name] = e.Status
			}
		}
	})
	return out
}

// Claim takes cores of what name has, until its own numbers show them.
func (p Place) Claim(name string, cores, ramGB float64) {
	at := now()
	p.open(func(data map[string]*cacheEntry) {
		e := entry(data, name)
		var live [][]float64
		for _, t := range e.Taken {
			if len(t) == 3 && t[0] > at {
				live = append(live, t)
			}
		}
		e.Taken = append(live, []float64{at + ClaimSec, cores, ramGB})
	})
}

// Claimed is the cores and GB of name that jobs sent from here have taken and its numbers may not show yet.
func (p Place) Claimed(name string) [2]float64 {
	data := map[string]*cacheEntry{}
	store.ReadJSON(p.Cache, &data)
	var sum [2]float64
	if e := data[name]; e != nil {
		for _, t := range e.Taken {
			if len(t) == 3 && t[0] > now() {
				sum[0] += t[1]
				sum[1] += t[2]
			}
		}
	}
	return sum
}

// Down leaves name alone for DownSec.
func (p Place) Down(name, why string) {
	at := now()
	p.open(func(data map[string]*cacheEntry) {
		e := entry(data, name)
		e.Down, e.Why = at+DownSec, why
	})
}

// room is "" if the computer with status can start the job now, else why not. Idle CPU counts, not only what is booked:
// CI that the queue never saw booked fills a machine the booking calls empty.
func room(st Status, cores, ramGB float64, taken [2]float64) string {
	if st == nil {
		return "unreachable"
	}
	if e := st.Err(); e != "" {
		return e
	}
	if b, _ := st["on_battery"].(bool); b {
		return "on battery"
	}
	if b, _ := st["paused"].(bool); b {
		return "on battery"
	}
	if st.f("memory_pressure", 1) >= 3 {
		return "out of memory"
	}
	// A job that waits there for its own checkout would wait on an empty machine too.
	line := st.f("simq_waiting", 0)
	if v, ok := st["simq_waiting_for_room"].(float64); ok {
		line = v
	}
	if line != 0 {
		if line == 1 {
			return "1 job already waits there for room"
		}
		return fmt.Sprintf("%g jobs already wait there for room", line)
	}
	b, _ := st["budget"].(map[string]any)
	bf := func(k string, def float64) float64 {
		if v, ok := b[k].(float64); ok {
			return v
		}
		return def
	}
	booked := bf("cores_allocatable", st.f("cpus", 0)) - bf("cores_used", 0) - taken[0]
	idle := booked
	if busy, ok := st["cpu_busy_pct"].(float64); ok {
		idle = st.f("cpus", 0)*(1-busy/100) - taken[0]
	}
	free := math.Min(booked, idle)
	ram := bf("ram_gb_allocatable", st.f("ram_gb", 0)) - bf("ram_gb_used", 0) - taken[1]
	if free+1e-9 < cores {
		return fmt.Sprintf("%.1f idle cores, it books %g", math.Max(0, free), cores)
	}
	if ram+1e-9 < ramGB {
		return fmt.Sprintf("%.1f GB free, it books %g", math.Max(0, ram), ramGB)
	}
	return ""
}

// Job is what Choose reads of a job.
type Job struct {
	Cores, RAMGB float64
	Refused      []string // the computers that lacked a command it runs
}

// Choose is the computer that has the most idle cores and can run the job, or nil and what keeps each one.
func Choose(j Job, need Need, hs []Host, statuses map[string]Status, taken map[string][2]float64) (*Host, string) {
	if need.Stay != "" {
		return nil, "stays here: " + need.Stay
	}
	var reasons []string
	var best *Host
	bestFree := 0.0
	for i, h := range hs {
		var missing []string
		offers := h.offers()
		for _, n := range need.Names {
			if !offers[n] {
				missing = append(missing, n)
			}
		}
		refused := false
		for _, r := range j.Refused {
			refused = refused || r == h.Name
		}
		switch {
		case noRoute(h):
			reasons = append(reasons, h.Name+": no route from here")
		case len(missing) > 0:
			reasons = append(reasons, h.Name+": no "+strings.Join(missing, ", "))
		case refused:
			reasons = append(reasons, h.Name+": lacks a command")
		default:
			if why := room(statuses[h.Name], j.Cores, j.RAMGB, taken[h.Name]); why != "" {
				reasons = append(reasons, h.Name+": "+why)
				continue
			}
			st := statuses[h.Name]
			busy, _ := st["cpu_busy_pct"].(float64)
			free := st.f("cpus", 0)*(1-busy/100) - taken[h.Name][0]
			if best == nil || free > bestFree {
				best, bestFree = &hs[i], free
			}
		}
	}
	if best != nil {
		return best, fmt.Sprintf("%s has %.1f idle cores; here it waits", best.Name, bestFree)
	}
	if len(need.Names) > 0 {
		return nil, fmt.Sprintf("stays here: needs %s (%s); %s", strings.Join(need.Names, ", "), need.Why, strings.Join(reasons, "; "))
	}
	if len(reasons) > 0 {
		return nil, "stays here: " + strings.Join(reasons, "; ")
	}
	return nil, "stays here: no other computer"
}
