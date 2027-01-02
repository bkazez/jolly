// Package machine is what the queue knows of this computer: its size, battery, memory and processes. A port of
// lib/simq_machine.py; the parts that differ between Linux and macOS are in procs_linux.go and procs_darwin.go.
package machine

import (
	"encoding/json"
	"math"
	"os"
	"os/exec"
	"regexp"
	"runtime"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"
)

const (
	RAMShare      = 0.70
	LowBatteryPct = 20
	InUseSec      = 300
	ProcessShare  = 0.5
	Critical      = 3
)

var Linux = runtime.GOOS == "linux"

func DiskFloorGB() float64 {
	if Linux {
		return 10
	}
	return 20
}

// Forced is SIMQ_TEST_MACHINE (JSON): fields of Read, and waiting times, that a test sets.
func Forced() map[string]any {
	m := map[string]any{}
	if s := os.Getenv("SIMQ_TEST_MACHINE"); s != "" {
		_ = json.Unmarshal([]byte(s), &m)
	}
	return m
}

func ForcedFloat(key string, def float64) float64 {
	if v, ok := Forced()[key].(float64); ok {
		return v
	}
	return def
}

// State is the machine now.
type State struct {
	CPUs           int      `json:"cpus"`
	RAMGB          float64  `json:"ram_gb"`
	MemoryPressure int      `json:"memory_pressure"`
	DiskFreeGB     float64  `json:"disk_free_gb"`
	Load1m         float64  `json:"load_1m"`
	OS             string   `json:"os"`
	IsHomebase     bool     `json:"is_homebase"`
	HasBattery     bool     `json:"has_battery"`
	OnBattery      bool     `json:"on_battery"`
	BatteryPct     *int     `json:"battery_pct"`
	NotCharging    bool     `json:"not_charging"`
	HIDIdleSec     *float64 `json:"hid_idle_sec"`
	UserActive     bool     `json:"user_active"`
	Processes      int      `json:"processes"`
	ProcessLimit   int      `json:"process_limit"`
	CoresBusy      float64  `json:"cores_busy,omitempty"`
}

// Clock is seconds since boot, awake, the same for every process.
func Clock() float64 { return clock() }

func Output(timeout time.Duration, argv ...string) string {
	cmd := exec.Command(argv[0], argv[1:]...)
	cmd.Env = append(os.Environ(), "LC_ALL=C")
	done := make(chan struct{})
	var out []byte
	var err error
	go func() { out, err = cmd.Output(); close(done) }()
	select {
	case <-done:
	case <-time.After(timeout):
		_ = cmd.Process.Kill()
		<-done
		return ""
	}
	if err != nil {
		return ""
	}
	return string(out)
}

func number(pattern, text string, def int) int {
	m := regexp.MustCompile(pattern).FindStringSubmatch(text)
	if m == nil {
		return def
	}
	n, _ := strconv.Atoi(m[1])
	return n
}

// signedNumber reads an integer that macOS ioreg may print as a 64-bit unsigned two's-complement value (e.g. negative InstantAmperage).
func signedNumber(pattern, text string) int64 {
	m := regexp.MustCompile(pattern).FindStringSubmatch(text)
	if m == nil {
		return 0
	}
	if strings.HasPrefix(m[1], "-") {
		n, _ := strconv.ParseInt(m[1], 10, 64)
		return n
	}
	u, err := strconv.ParseUint(m[1], 10, 64)
	if err != nil {
		return 0
	}
	return int64(u)
}

var ramOnce sync.Once
var ramGB float64

func RAM() float64 {
	ramOnce.Do(func() { ramGB = ramSize() })
	return ramGB
}

func Hostname() string {
	h, _ := os.Hostname()
	return strings.SplitN(h, ".", 2)[0]
}

func Read() State {
	m := State{CPUs: runtime.NumCPU(), RAMGB: math.Round(RAM()*100) / 100, MemoryPressure: MemoryPressure(),
		OS:         map[string]string{"linux": "linux", "darwin": "darwin"}[runtime.GOOS],
		IsHomebase: strings.HasPrefix(strings.ToLower(Hostname()), "homebase")}
	var st syscall.Statfs_t
	home, _ := os.UserHomeDir()
	if syscall.Statfs(home, &st) == nil {
		m.DiskFreeGB = math.Round(float64(st.Bavail)*float64(st.Bsize)/(1<<30)*10) / 10
	}
	m.Load1m = load1()
	if !Linux && !m.IsHomebase && len(Forced()) == 0 {
		laptopPower(&m)
	}
	applyForced(&m)
	m.UserActive = m.HasBattery && m.HIDIdleSec != nil && *m.HIDIdleSec < InUseSec
	return m
}

func applyForced(m *State) {
	f := Forced()
	if len(f) == 0 {
		return
	}
	b, _ := json.Marshal(f)
	var over map[string]json.RawMessage
	_ = json.Unmarshal(b, &over)
	cur, _ := json.Marshal(m)
	var merged map[string]json.RawMessage
	_ = json.Unmarshal(cur, &merged)
	for k, v := range over {
		merged[k] = v
	}
	b, _ = json.Marshal(merged)
	_ = json.Unmarshal(b, m)
}

func laptopPower(m *State) {
	text := Output(5*time.Second, "pmset", "-g", "batt")
	m.OnBattery = strings.Contains(text, "'Battery Power'")
	m.HasBattery = strings.Contains(text, "InternalBattery")
	if p := number(`(\d{1,3})%`, text, -1); p >= 0 {
		m.BatteryPct = &p
	}
	amps := signedNumber(`"InstantAmperage"\s*=\s*(-?\d+)`, Output(5*time.Second, "ioreg", "-r", "-c", "AppleSmartBattery", "-d", "1"))
	m.NotCharging = !m.OnBattery && amps <= -50
	var idle []float64
	for _, f := range regexp.MustCompile(`"HIDIdleTime"\s*=\s*(\d+)`).FindAllStringSubmatch(Output(5*time.Second, "ioreg", "-c", "IOHIDSystem", "-d", "4"), -1) {
		n, _ := strconv.ParseFloat(f[1], 64)
		idle = append(idle, n/1e9)
	}
	if len(idle) > 0 {
		min := idle[0]
		for _, v := range idle {
			min = math.Min(min, v)
		}
		m.HIDIdleSec = &min
	}
}

// FullBudget is cores and GB the queue may book.
func FullBudget(m State) (float64, float64) {
	return math.Max(2, float64(m.CPUs-2)), m.RAMGB * RAMShare
}

// CoresToFill is how many cores may be busy before nothing more starts beside what runs.
func CoresToFill(m State) float64 {
	c, _ := FullBudget(m)
	return math.Min(float64(m.CPUs), c+1)
}

type Policy struct {
	Mode, Reason string
	Cores, RAM   float64
	Floor, Stop  string
}

func PolicyOf(m State) Policy {
	share, floor, mode, reason, stop := 1.0, "low", "full", "", ""
	if m.HasBattery {
		draining := m.OnBattery || m.NotCharging
		switch {
		case draining && m.BatteryPct != nil && *m.BatteryPct <= LowBatteryPct:
			share, floor, mode, reason = 0.25, "urgent", "low_battery", "low battery "+strconv.Itoa(*m.BatteryPct)+"%"
		case draining:
			share, floor, mode, reason = 0.25, "normal", "battery", "not charging"
			if m.OnBattery {
				reason = "on battery"
			}
		case m.UserActive:
			share, mode, reason = 0.5, "quiet", "user active"
		}
	}
	switch {
	case m.MemoryPressure >= Critical:
		mode, reason, stop = "throttled", "memory critical", "the machine is out of memory"
	case m.DiskFreeGB < DiskFloorGB():
		stop = "disk has " + strconv.FormatFloat(m.DiskFreeGB, 'g', -1, 64) + " GB free, under " + strconv.Itoa(int(DiskFloorGB())) + " GB"
	case m.ProcessLimit > 0 && float64(m.Processes) > ProcessShare*float64(m.ProcessLimit):
		stop = strconv.Itoa(m.Processes) + " processes run, of the " + strconv.Itoa(m.ProcessLimit) + " allowed"
	}
	cores, ram := FullBudget(m)
	return Policy{Mode: mode, Reason: reason, Cores: math.Max(1, cores*share), RAM: ram * share, Floor: floor, Stop: stop}
}

// BusyPct is the CPU's busy share between two readings, or -1 for no reading (a wrapped or missing counter).
func BusyPct(before, after *[2]uint64) float64 {
	if v, ok := Forced()["cpu_busy_pct"].(float64); ok {
		return v
	}
	if before == nil || after == nil || after[1] <= before[1] || after[0] < before[0] {
		return -1
	}
	return math.Round(1000*float64(after[0]-before[0])/float64(after[1]-before[1])) / 10
}

// Proc is one row of the process table.
type Proc struct {
	PPID, PGID int
	RSSGB      float64
	Start      float64
}

type Table map[int]Proc

// SameStart: two start times are one process's; Linux works them out from uptime and drifts a second.
func SameStart(a, b float64) bool { return a != 0 && b != 0 && math.Abs(a-b) <= 2 }

// Family is the pids of job root: its process group and every descendant. Empty once the number is another process.
func Family(root int, start float64, t Table) map[int]bool {
	if root <= 1 {
		return map[int]bool{}
	}
	if p, ok := t[root]; ok && start != 0 && !SameStart(p.Start, start) {
		return map[int]bool{}
	}
	kids := map[int][]int{}
	for pid, p := range t {
		kids[p.PPID] = append(kids[p.PPID], pid)
	}
	var todo []int
	for pid, p := range t {
		if p.PGID == root || pid == root {
			todo = append(todo, pid)
		}
	}
	found := map[int]bool{}
	for len(todo) > 0 {
		pid := todo[len(todo)-1]
		todo = todo[:len(todo)-1]
		if !found[pid] {
			found[pid] = true
			todo = append(todo, kids[pid]...)
		}
	}
	return found
}

// Kill is kill(2); tests swap it to see what would have been sent.
var Kill = syscall.Kill

// Signal sends sig to one process, and refuses a number that the kernel reads as many: 0 is the caller's own
// process group, -1 every process this user owns, 1 is init. A missing pid reads as 0, so this guard is what stands
// between a job record without one and the whole machine.
func Signal(pid int, sig syscall.Signal) error {
	if pid <= 1 || pid == os.Getpid() {
		return syscall.EINVAL
	}
	return Kill(pid, sig)
}

// SignalGroup sends sig to process group pgid, refusing the numbers kill(-pgid) widens to everything, and its own group.
func SignalGroup(pgid int, sig syscall.Signal) error {
	if pgid <= 1 || pgid == syscall.Getpgrp() {
		return syscall.EINVAL
	}
	return Kill(-pgid, sig)
}

// Gone: the process pid that started at start has ended; no answer does not make it so.
func Gone(pid int, start float64) bool {
	err := syscall.Kill(pid, 0)
	if err == syscall.ESRCH {
		return true
	}
	now := Started(pid)
	return now != 0 && start != 0 && !SameStart(now, start)
}
