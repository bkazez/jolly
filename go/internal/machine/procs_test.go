package machine

import (
	"math"
	"os"
	"os/exec"
	"runtime"
	"strconv"
	"strings"
	"testing"
	"time"
)

// TestProcessesAsPsHasThem checks this OS's reader against ps.
func TestProcessesAsPsHasThem(t *testing.T) {
	listed := func() map[int][2]int {
		out, err := exec.Command("ps", "-axo", "pid=,ppid=,pgid=,stat=").Output()
		if err != nil {
			t.Skip("no ps")
		}
		m := map[int][2]int{}
		for _, l := range strings.Split(string(out), "\n") {
			f := strings.Fields(l)
			if len(f) < 4 || strings.HasPrefix(f[3], "Z") {
				continue
			}
			pid, _ := strconv.Atoi(f[0])
			ppid, _ := strconv.Atoi(f[1])
			pgid, _ := strconv.Atoi(f[2])
			m[pid] = [2]int{ppid, pgid}
		}
		return m
	}
	before, table, after, mine := listed(), Processes(), listed(), os.Getpid()
	if _, ok := table[mine]; !ok {
		t.Fatalf("this process is not in the table")
	}
	for pid, want := range before {
		if after[pid] != want {
			continue // it changed while we looked
		}
		if p, ok := table[pid]; !ok || p.PPID != want[0] || p.PGID != want[1] {
			t.Errorf("pid %d: ps has %v, the table %+v", pid, want, p)
		}
	}
	if !SameStart(table[mine].Start, Started(mine)) || time.Since(time.Unix(int64(Started(mine)), 0)) > time.Hour {
		t.Errorf("with its start: %+v %v", table[mine], Started(mine))
	}
	if Started(1<<22+1) != 0 {
		t.Errorf("a process that is gone has no start")
	}
	if me := FootprintGB(mine, table); me <= 0.003 || me >= 2 {
		t.Errorf("this process has a memory footprint: %v", me)
	}
	if own, _, ok := CPUSeconds(mine); !ok || own < 0 {
		t.Errorf("and CPU seconds: %v %v", own, ok)
	}
	if RAM() < 1 || load1() < 0 {
		t.Errorf("RAM %v, load %v", RAM(), load1())
	}
	if n, most := ProcessCount(); n < len(table)/2 || most < n {
		t.Errorf("process count %d of %d, table %d", n, most, len(table))
	}
}

func TestCPUTicksAndClock(t *testing.T) {
	t.Setenv("STILE_TEST_MACHINE", "")
	t.Setenv("SIMQ_TEST_MACHINE", "")
	t1 := CPUTicks()
	if t1 == nil || t1[1] == 0 || t1[0] > t1[1] {
		t.Fatalf("CPUTicks: %v", t1)
	}
	c1 := Clock()
	own1, _, ok1 := CPUSeconds(os.Getpid())
	if !ok1 {
		t.Fatalf("CPUSeconds(self) not ok")
	}
	// Burn enough CPU and wall time for 100 Hz tick counters on both macOS and Linux to advance.
	until := time.Now().Add(60 * time.Millisecond)
	var sink uint64
	for time.Now().Before(until) {
		sink += 1
	}
	_ = sink
	time.Sleep(20 * time.Millisecond)

	t2 := CPUTicks()
	if t2 == nil || t2[1] <= t1[1] {
		t.Fatalf("CPUTicks did not advance: %v -> %v", t1, t2)
	}
	if pct := BusyPct(t1, t2); pct < 0 || pct > 100 {
		t.Errorf("BusyPct out of range: %v (%v -> %v)", pct, t1, t2)
	}
	if c2 := Clock(); c2 <= c1 {
		t.Errorf("Clock did not advance: %v -> %v", c1, c2)
	}
	if own2, _, ok2 := CPUSeconds(os.Getpid()); !ok2 || own2 <= own1 {
		t.Errorf("CPUSeconds did not advance: %v -> %v (ok=%v)", own1, own2, ok2)
	}
	if p := MemoryPressure(); p < 1 || p > 4 {
		t.Errorf("MemoryPressure out of range: %d", p)
	}
	if runtime.GOOS == "darwin" {
		if out, err := exec.Command("sysctl", "-n", "vm.loadavg").Output(); err == nil {
			f := strings.Fields(strings.Trim(string(out), "{}\n\r\t "))
			if len(f) > 0 {
				if want, err := strconv.ParseFloat(f[0], 64); err == nil && math.Abs(load1()-want) > 1.0 {
					t.Errorf("load1 %v disagrees with sysctl vm.loadavg %v", load1(), want)
				}
			}
		}
	}
}

func TestSignedNumber(t *testing.T) {
	pat := `"InstantAmperage"\s*=\s*(-?\d+)`
	for _, c := range []struct {
		text string
		want int64
	}{
		{`"InstantAmperage" = 18446744073709551116`, -500},
		{`"InstantAmperage" = 1200`, 1200},
		{`"InstantAmperage" = -500`, -500},
		{`"Other" = 10`, 0},
	} {
		if got := signedNumber(pat, c.text); got != c.want {
			t.Errorf("signedNumber(%q) = %d, want %d", c.text, got, c.want)
		}
	}
}
