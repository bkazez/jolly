package lead

import (
	"math"
	"testing"
	"time"

	"jolly/internal/machine"
	"jolly/internal/store"
)

// fakeCPU makes every process read the CPU seconds cpu gives it, until the test ends.
func fakeCPU(t *testing.T, cpu func(pid int) float64) {
	old := machine.CPUSeconds
	t.Cleanup(func() { machine.CPUSeconds = old })
	machine.CPUSeconds = func(pid int) (float64, float64, bool) { return cpu(pid), 0, true }
}

func fresh() *Leader { return New(store.Dirs{}) }

func TestASlowPassCountsNoTimeForWhatItFirstSees(t *testing.T) {
	l, one := fresh(), store.Job{"id": 1.0}
	l.gap = MaxGapSec
	if got := l.tick(one, "empty"); got != 0 {
		t.Errorf("a slow pass that first sees something counts no time for it: %v", got)
	}
	if got := l.tick(one, "empty"); got != MaxGapSec {
		t.Errorf("the next one counts: %v", got)
	}
}

// leadAfter is the leader and its job after the job used uses cores in each ten seconds of its run.
func leadAfter(t *testing.T, uses []float64, more store.Job) (*Leader, store.Job) {
	l := fresh()
	one := store.Job{"id": 1.0, "cores": 4.0, "req_cores": 4.0}
	for k, v := range more {
		one[k] = v
	}
	total, calls := []float64{0}, 0
	for _, u := range uses {
		total = append(total, total[len(total)-1]+u*10)
	}
	fakeCPU(t, func(int) float64 { calls++; return total[calls-1] })
	l.meters[1] = machine.NewCpuMeter()
	for sec := 0; sec <= 10*len(uses); sec += 10 {
		l.book(one, float64(sec), map[int]bool{50: true}, machine.Table{50: {PPID: 1}})
		one["ran"] = float64(sec)
	}
	return l, one
}

// minutes gives each value six ten-second readings.
func minutes(cores ...float64) []float64 {
	var out []float64
	for _, c := range cores {
		for range 6 {
			out = append(out, c)
		}
	}
	return out
}

func rep(x float64, n int) []float64 {
	out := make([]float64, n)
	for i := range out {
		out[i] = x
	}
	return out
}

func cat(parts ...[]float64) []float64 {
	var out []float64
	for _, p := range parts {
		out = append(out, p...)
	}
	return out
}

func TestBooking(t *testing.T) {
	after := func(m []float64, more store.Job) float64 {
		_, j := leadAfter(t, minutes(m...), more)
		return j.F("req_cores")
	}
	for _, c := range []struct {
		what string
		got  float64
		want float64
	}{
		{"a job just started keeps its booking", after([]float64{0, 0}, nil), 4},
		{"one that waits gives its cores back", after([]float64{0, 0, 0}, nil), LeastCores},
		{"one thread books one core", after(rep(1, 5), nil), 1},
		{"a quiet job that bursts books them again", after(cat(rep(0, 5), rep(4, 3)), nil), 4},
		{"once it is quiet again it books its mean", after(cat(rep(0, 5), rep(4, 3), rep(0, 4)), nil), 1},
		{"never more than it was given", after(rep(9, 5), nil), 4},
		{"a kind known to use three keeps them through a quiet start", after(rep(0, 5), store.Job{"known_cores": 3.0, "req_cores": 3.0}), 3},
	} {
		if c.got != c.want {
			t.Errorf("%s: %v, not %v", c.what, c.got, c.want)
		}
	}
}

// TestComing: what a job booked and the 30-second CPU reading does not show yet.
func TestComing(t *testing.T) {
	coming := func(uses []float64) float64 {
		l, j := leadAfter(t, uses, nil)
		return math.Round(l.coming(j, 30)*100) / 100
	}
	if got := coming(nil); got != 4 {
		t.Errorf("a job that has just started has all of it coming: %v", got)
	}
	if got := coming([]float64{4}); got != 2.67 {
		t.Errorf("one busy for ten of the thirty seconds has two thirds of it coming: %v", got)
	}
	if got := coming(rep(4, 3)); got != 0 {
		t.Errorf("one busy for all thirty has none: %v", got)
	}
	if got := coming([]float64{0}); got != 4 {
		t.Errorf("one quiet for less than the wait it is allowed has all of it: %v", got)
	}
	if _, j := leadAfter(t, rep(0, 3), nil); coming(rep(0, 3)) != 0 || !j.B("idle") {
		t.Errorf("one quiet longer only waits, and has none coming: %v", j)
	}
}

func TestIdleCores(t *testing.T) {
	l := fresh()
	l.mach = machine.State{CPUs: 10}
	at := time.Now()
	l.stretch = []stretchPt{{at, &[2]uint64{0, 0}}, {at.Add(30 * time.Second), &[2]uint64{400, 1000}}}
	if got := math.Round(l.idleCores([]store.Job{{"id": 1.0, "req_cores": 2.0}})*100) / 100; got != 3 {
		t.Errorf("ten cores, four busy and two booked a moment ago: three more may start, not %v", got)
	}
	l.stretch[0].c = nil
	if got := l.idleCores(nil); !math.IsInf(got, 1) {
		t.Errorf("without a reading the bookings alone decide: %v", got)
	}
}

// heldAfter is what a slot of 4 cores held for process 50 books each ten seconds, process root of its tree using uses
// cores in them.
func heldAfter(t *testing.T, uses []float64, root int) []float64 {
	l := fresh()
	one := store.Job{"id": 1.0, "pid": 50.0, "held": true, "cores": 4.0, "req_cores": 4.0}
	used := map[int]float64{50: 0, 60: 0, 70: 0, 99: 0}
	table := machine.Table{50: {PPID: 9, PGID: 7}, 60: {PPID: 50, PGID: 7}, 70: {PPID: 60, PGID: 70}, 99: {PPID: 9, PGID: 7}}
	fakeCPU(t, func(pid int) float64 { return used[pid] })
	l.meters[1] = machine.NewCpuMeter()
	var books []float64
	for i, cores := range append([]float64{0}, uses...) {
		used[root] += cores * 10
		one["ran"] = float64(i) * 10
		l.measureHeld(one, table)
		books = append(books, one.F("req_cores"))
	}
	return books
}

func TestHeldCores(t *testing.T) {
	idle := heldAfter(t, minutes(0, 0, 0), 50)
	if got := idle[len(idle)-2:]; got[0] != 4 || got[1] != LeastCores {
		t.Errorf("an idle slot books all it asked for, then gives its cores back: %v", got)
	}
	each := func(books []float64, want float64) bool {
		for _, b := range books {
			if b != want {
				return false
			}
		}
		return true
	}
	if got := heldAfter(t, minutes(rep(4, 6)...), 50); !each(got, 4) {
		t.Errorf("a busy one keeps them: %v", got)
	}
	if got := heldAfter(t, minutes(rep(9, 6)...), 50); !each(got, 4) {
		t.Errorf("never more than it asked for: %v", got)
	}
	if got := heldAfter(t, minutes(rep(4, 6)...), 70); !each(got, 4) {
		t.Errorf("work in a grandchild with a process group of its own counts: %v", got)
	}
	if got := heldAfter(t, minutes(rep(4, 6)...), 99); got[len(got)-1] != LeastCores {
		t.Errorf("another process in the group of its runner does not: %v", got)
	}
	if s := heldAfter(t, minutes(cat(rep(0.5, 10), rep(4, 5))...), 50); s[60] != 0.5 || s[78] != 4 {
		t.Errorf("a parallel build after a serial step has its cores back in three minutes: %v", s[60:])
	}
	var steps []float64
	for range 15 {
		steps = append(steps, 0, 4)
	}
	quick := heldAfter(t, minutes(steps...), 50)[60:]
	lo, hi := math.Inf(1), math.Inf(-1)
	for _, b := range quick {
		lo, hi = math.Min(lo, b), math.Max(hi, b)
	}
	if hi-lo >= 1 {
		t.Errorf("steps of a minute each do not make it flap: %v", quick)
	}
}
