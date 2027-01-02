package machine

import (
	"os"
	"os/exec"
	"strconv"
	"strings"
	"syscall"
	"testing"
	"time"
)

// TestClockChild prints this process's clock when run as a child of TestClockIsOneForEveryProcess.
func TestClockChild(t *testing.T) {
	if os.Getenv("STILE_CLOCK_CHILD") == "" {
		t.Skip("run by TestClockIsOneForEveryProcess")
	}
	os.Stdout.WriteString(strconv.FormatFloat(Clock(), 'f', -1, 64) + "\n")
}

func TestClockIsOneForEveryProcess(t *testing.T) {
	var clocks []float64
	for range 2 {
		cmd := exec.Command(os.Args[0], "-test.run=^TestClockChild$")
		cmd.Env = append(os.Environ(), "STILE_CLOCK_CHILD=1")
		out, err := cmd.Output()
		if err != nil {
			t.Fatal(err)
		}
		c, err := strconv.ParseFloat(strings.Fields(string(out))[0], 64)
		if err != nil {
			t.Fatal(err)
		}
		clocks = append(clocks, c)
	}
	if !(clocks[0] < clocks[1] && clocks[1] <= Clock()) {
		t.Errorf("two processes read one clock: %v, then %v here", clocks, Clock())
	}
}

func TestSameStartAndFamily(t *testing.T) {
	day := 1_800_000_000.0
	if !SameStart(day+1, day+2) {
		t.Error("start times a second apart are one process")
	}
	if SameStart(day+1, day+5) || SameStart(0, 0) {
		t.Error("others are not")
	}
	p := func(ppid, pgid int) Proc { return Proc{PPID: ppid, PGID: pgid, Start: day + 1} }
	table := Table{10: p(1, 10), 11: p(10, 10), 12: p(11, 12), 13: p(1, 10), 20: p(1, 20)}
	if got := Family(10, day+1, table); len(got) != 4 || !got[10] || !got[11] || !got[12] || !got[13] {
		t.Errorf("a job is its group and every descendant: %v", got)
	}
	if got := Family(10, day+9, table); len(got) != 0 {
		t.Errorf("a pid used again is not the job: %v", got)
	}
	if !Gone(os.Getpid(), Started(os.Getpid())-25*365*86400) {
		t.Error("this process under another start time is gone")
	}
	if Gone(os.Getpid(), Started(os.Getpid())) {
		t.Error("this process under its own start time is not")
	}
}

func TestBusyPct(t *testing.T) {
	if BusyPct(&[2]uint64{5, 9}, &[2]uint64{1, 2}) != -1 {
		t.Error("a wrapped CPU counter is no reading")
	}
	if got := BusyPct(&[2]uint64{0, 0}, &[2]uint64{1, 4}); got != 25 {
		t.Errorf("one tick busy of four is 25%%: %v", got)
	}
}

func TestPolicyOf(t *testing.T) {
	low := 15
	base := State{CPUs: 6, RAMGB: 16, MemoryPressure: 1, DiskFreeGB: 100}
	laptop := base
	laptop.HasBattery, laptop.OnBattery, laptop.BatteryPct = true, true, &low
	if got := PolicyOf(laptop).Floor; got != "urgent" {
		t.Errorf("a nearly empty battery runs urgent work only: %q", got)
	}
	full := base
	full.DiskFreeGB = 1
	if got := PolicyOf(full).Stop; !strings.Contains(got, "disk") {
		t.Errorf("a full disk starts nothing more: %q", got)
	}
	if got := PolicyOf(base); got.Stop != "" || got.Floor != "low" {
		t.Errorf("a plain machine runs everything: %+v", got)
	}
}

func TestStartedIsRecent(t *testing.T) {
	if age := float64(time.Now().Unix()) - Started(os.Getpid()); age < -2 || age > 3600 {
		t.Errorf("this process started %v s ago", age)
	}
}

func TestMeterCountsANewProcessUnderAnOldNumberAfresh(t *testing.T) {
	readings := [][2]float64{{0.1, 5.0}, {0.2, 1.0}, {0.5, 1.0}} // the second is a new process under the number of the first
	i := 0
	old := CPUSeconds
	defer func() { CPUSeconds = old }()
	CPUSeconds = func(int) (float64, float64, bool) { r := readings[i]; i++; return r[0], r[1], true }
	m := NewCpuMeter()
	var got []float64
	for range 3 {
		got = append(got, float64(int(m.Read(map[int]bool{9: true}, Table{9: {PPID: 1}})*100+0.5))/100)
	}
	if got[0] != 5.1 || got[1] != 6.3 || got[2] != 6.6 {
		t.Errorf("a process number used again starts a new count: %v", got)
	}
}

func cpuOfSelf() float64 {
	var u syscall.Rusage
	syscall.Getrusage(syscall.RUSAGE_SELF, &u)
	return time.Duration(u.Utime.Nano() + u.Stime.Nano()).Seconds()
}

// TestBurnChild uses STILE_BURN seconds of CPU, with STILE_BURN_FORKS all of it in children that live 50 ms.
func TestBurnChild(t *testing.T) {
	sec, _ := strconv.ParseFloat(os.Getenv("STILE_BURN"), 64)
	if sec == 0 {
		t.Skip("run by TestMeterCountsEveryProcessOnce")
	}
	if os.Getenv("STILE_BURN_FORKS") == "" {
		for cpuOfSelf() < sec {
		}
		return
	}
	for range int(sec / 0.05) {
		child := exec.Command(os.Args[0], "-test.run=^TestBurnChild$")
		child.Env = append(os.Environ(), "STILE_BURN=0.05", "STILE_BURN_FORKS=")
		if err := child.Run(); err != nil {
			t.Fatal(err)
		}
	}
}

func TestMeterCountsEveryProcessOnce(t *testing.T) {
	for _, c := range []struct{ name, forks string }{{"one long process", ""}, {"children too short to be seen", "1"}} {
		cmd := exec.Command("bash", "-c", `"$@"; "$@"; read`, "x", os.Args[0], "-test.run=^TestBurnChild$")
		cmd.Env = append(os.Environ(), "STILE_BURN=1", "STILE_BURN_FORKS="+c.forks)
		cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
		stdin, _ := cmd.StdinPipe()
		if err := cmd.Start(); err != nil {
			t.Fatal(err)
		}
		meter, start, last, still := NewCpuMeter(), Started(cmd.Process.Pid), -1.0, 0
		total := 0.0
		for end := time.Now().Add(60 * time.Second); still < 4 && time.Now().Before(end); time.Sleep(200 * time.Millisecond) {
			table := Processes()
			total = meter.Read(Family(cmd.Process.Pid, start, table), table)
			if total > 1.5 && total-last < 0.01 {
				still++
			} else {
				still = 0
			}
			last = total
		}
		stdin.Close()
		cmd.Wait()
		u := cmd.ProcessState.SysUsage().(*syscall.Rusage)
		used := time.Duration(u.Utime.Nano() + u.Stime.Nano()).Seconds()
		if !(0.85*used < total && total < 1.1*used+0.1) {
			t.Errorf("the CPU of %s is counted once: %.2f s read, %.2f s used", c.name, total, used)
		}
	}
}
