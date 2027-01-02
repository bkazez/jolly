package machine

import (
	"os"
	"os/exec"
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
