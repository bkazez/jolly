//go:build linux

package machine

import (
	"bytes"
	"os"
	"strconv"
	"strings"
	"syscall"
	"time"
)

func clock() float64 {
	var ts syscall.Timespec
	_ = clockGettime(1, &ts) // CLOCK_MONOTONIC
	return float64(ts.Sec) + float64(ts.Nsec)/1e9
}

func readFile(p string) string { b, _ := os.ReadFile(p); return string(b) }

func meminfo(key string) float64 {
	for _, l := range strings.Split(readFile("/proc/meminfo"), "\n") {
		if strings.HasPrefix(l, key+":") {
			f := strings.Fields(l)
			n, _ := strconv.ParseFloat(f[1], 64)
			return n / (1 << 20)
		}
	}
	return 0
}

func ramSize() float64 { return meminfo("MemTotal") }

func MemoryPressure() int {
	if v, ok := Forced()["memory_pressure"].(float64); ok {
		return int(v)
	}
	t := meminfo("MemTotal")
	if t == 0 {
		t = 1
	}
	free := meminfo("MemAvailable") / t
	switch {
	case free < 0.05:
		return 4
	case free < 0.10:
		return 3
	case free < 0.20:
		return 2
	}
	return 1
}

func load1() float64 {
	f := strings.Fields(readFile("/proc/loadavg"))
	if len(f) == 0 {
		return 0
	}
	n, _ := strconv.ParseFloat(f[0], 64)
	return n
}

// ProcessCount is (processes alive, how many one user may have).
func ProcessCount() (int, int) {
	var lim syscall.Rlimit
	most := 1 << 30
	if syscall.Getrlimit(6, &lim) == nil && lim.Cur < 1<<62 { // RLIMIT_NPROC
		most = int(lim.Cur)
	}
	if pm, err := strconv.Atoi(strings.TrimSpace(readFile("/proc/sys/kernel/pid_max"))); err == nil && pm < most {
		most = pm
	}
	ents, _ := os.ReadDir("/proc")
	count := 0
	for _, e := range ents {
		if _, err := strconv.Atoi(e.Name()); err == nil {
			count++
		}
	}
	if v, ok := Forced()["processes"].(float64); ok {
		count = int(v)
	}
	if v, ok := Forced()["process_limit"].(float64); ok {
		most = int(v)
	}
	return count, most
}

func boot() int64 {
	for _, l := range strings.Split(readFile("/proc/stat"), "\n") {
		if strings.HasPrefix(l, "btime") {
			n, _ := strconv.ParseInt(strings.Fields(l)[1], 10, 64)
			return n
		}
	}
	return 0
}

const tick = 100.0 // SC_CLK_TCK on Linux

// CPUTicks is (busy, all) ticks since boot, or nil.
func CPUTicks() *[2]uint64 {
	f := strings.Fields(strings.SplitN(readFile("/proc/stat"), "\n", 2)[0])
	if len(f) < 9 {
		return nil
	}
	var v [8]uint64
	var sum uint64
	for i := 0; i < 8; i++ {
		v[i], _ = strconv.ParseUint(f[i+1], 10, 64)
		sum += v[i]
	}
	return &[2]uint64{sum - v[3] - v[4], sum}
}

// Processes is everything alive, or nil when the system says nothing: no news is not death.
func Processes() Table {
	ents, err := os.ReadDir("/proc")
	if err != nil {
		return nil
	}
	b := float64(boot())
	page := float64(os.Getpagesize())
	t := Table{}
	for _, e := range ents {
		pid, err := strconv.Atoi(e.Name())
		if err != nil {
			continue
		}
		raw, err := os.ReadFile("/proc/" + e.Name() + "/stat")
		if err != nil {
			continue
		}
		i := bytes.LastIndexByte(raw, ')')
		if i < 0 {
			continue
		}
		f := strings.Fields(string(raw[i+1:]))
		if len(f) < 22 || f[0] == "Z" {
			continue
		}
		ppid, _ := strconv.Atoi(f[1])
		pgid, _ := strconv.Atoi(f[2])
		st, _ := strconv.ParseFloat(f[19], 64)
		rss, _ := strconv.ParseFloat(f[21], 64)
		t[pid] = Proc{PPID: ppid, PGID: pgid, RSSGB: rss * page / (1 << 30), Start: b + st/tick}
	}
	if len(t) == 0 {
		return nil
	}
	return t
}

// Started is when pid started, seconds since 1970, or 0 if it is gone.
func Started(pid int) float64 {
	raw, err := os.ReadFile("/proc/" + strconv.Itoa(pid) + "/stat")
	if err != nil {
		return 0
	}
	i := bytes.LastIndexByte(raw, ')')
	f := strings.Fields(string(raw[i+1:]))
	if len(f) < 20 {
		return 0
	}
	st, _ := strconv.ParseFloat(f[19], 64)
	return float64(boot()) + st/tick
}

func FootprintGB(pid int, t Table) float64 { return t[pid].RSSGB }

// CPUSeconds is (CPU seconds pid used, those of its waited-for children), ok false once it is gone.
func CPUSeconds(pid int) (own, kids float64, ok bool) {
	raw, err := os.ReadFile("/proc/" + strconv.Itoa(pid) + "/stat")
	if err != nil {
		return 0, 0, false
	}
	i := bytes.LastIndexByte(raw, ')')
	f := strings.Fields(string(raw[i+1:]))
	if len(f) < 15 {
		return 0, 0, false
	}
	n := func(s string) float64 { v, _ := strconv.ParseFloat(s, 64); return v }
	return (n(f[11]) + n(f[12])) / tick, (n(f[13]) + n(f[14])) / tick, true
}

var _ = time.Second
