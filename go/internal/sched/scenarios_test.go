package sched

import (
	"fmt"
	"math"
	"math/rand"
	"reflect"
	"slices"
	"strings"
	"testing"
)

type opt func(*Job)

func ran(sec float64) opt     { return func(j *Job) { j.Ran = sec } }
func calm(j *Job)             { j.Calm = true }
func held(j *Job)             { j.TimeoutMin = 0 }
func in(cwd string) opt       { return func(j *Job) { j.Cwd = cwd } }
func readsOnly(j *Job)        { j.ReadsOnly = true }
func nowGB(gb float64) opt    { return func(j *Job) { j.NowGB = gb } }
func queued(at float64) opt   { return func(j *Job) { j.Enqueued = &at } }
func minutes(m float64) opt   { return func(j *Job) { j.TimeoutMin = m } }
func sized(c, gb float64) opt { return func(j *Job) { j.ReqCores, j.ReqRAM = c, gb } }
func first(at float64) opt    { return func(j *Job) { j.At = at } }
func idsOf(jobs []Job) []int  { return mapIDs(jobs) }
func none() map[int]string    { return map[int]string{} }
func inf() float64            { return math.Inf(1) }
func big() Budget             { return Budget{6, 44.8} }
func is(t *testing.T, name string, ok bool, detail ...any) {
	t.Helper()
	if !ok {
		t.Errorf("%s: %v", name, detail)
	}
}

func mapIDs(jobs []Job) []int {
	out := []int{}
	for _, j := range jobs {
		out = append(out, j.ID)
	}
	return out
}

// job is one of at most 30 minutes, a core and a GB unless the options say otherwise.
func job(id int, opts ...opt) Job {
	j := Job{ID: id, At: 0, ReqCores: 1, ReqRAM: 1, TimeoutMin: 30}
	for _, o := range opts {
		o(&j)
	}
	return j
}

func plan(waiting, running []Job, b Budget, now float64) ([]Job, map[int]string) {
	return Plan(waiting, running, b, now, none(), "", inf())
}

// simulate runs count random jobs through the scheduler; what went wrong, or "". measured: the CPU is as busy as it
// likes, and nobody is promised a time.
func simulate(rng *rand.Rand, budget Budget, count int, measured bool) string {
	pick := func(xs ...float64) float64 { return xs[rng.Intn(len(xs))] }
	type arrival struct {
		at  float64
		j   Job
		sec float64
	}
	var arrivals []arrival
	now := 0.0
	for i := 1; i <= count; i++ {
		now += rng.ExpFloat64() * 400
		isHeld := rng.Float64() < 0.03
		mins := 0.0
		if !isHeld {
			mins = pick(1, 5, 30, 30, 30, 60, 90, 600)
		}
		sizes := [][2]float64{{1, 1.5}, {1, 1.5}, {2, 1.5}, {4, 4}, {4, 4},
			{1 + rng.Float64()*(budget.Cores-1), 1 + rng.Float64()*(budget.RAM-1)}}
		size := sizes[rng.Intn(len(sizes))]
		priority := []string{"low", "normal", "normal", "normal", "high", "urgent"}[rng.Intn(6)]
		enq := now
		j := Job{ID: i, At: OrderNumber(now, priority, nil, 0), ReqCores: math.Min(size[0], budget.Cores),
			ReqRAM: math.Min(size[1], budget.RAM), TimeoutMin: mins, Enqueued: &enq,
			Cwd: []string{"", "", "a", "b", "c"}[rng.Intn(5)], ReadsOnly: rng.Float64() < 0.5}
		j.Calm = !isHeld && rng.Float64() < 0.04
		took := mins
		if took == 0 {
			took = 60
		}
		arrivals = append(arrivals, arrival{now, j, took * 60 * pick(0.05, 0.3, 0.9, 1.0)})
	}
	var waiting, going []Job
	started, took, promised := map[int]float64{}, map[int]float64{}, map[int]float64{}
	promise := func(id int) float64 {
		if p, ok := promised[id]; ok {
			return p
		}
		return math.Inf(1)
	}
	now = 0
	for len(arrivals) > 0 || len(waiting) > 0 || len(going) > 0 {
		var nexts []float64
		if len(arrivals) > 0 {
			nexts = append(nexts, arrivals[0].at)
		}
		for _, j := range going {
			nexts = append(nexts, started[j.ID]+took[j.ID])
		}
		if len(nexts) == 0 {
			return fmt.Sprintf("%v never start on an empty machine", mapIDs(waiting))
		}
		now = math.Max(now, slices.Min(nexts))
		for len(arrivals) > 0 && arrivals[0].at <= now {
			a := arrivals[0]
			arrivals = arrivals[1:]
			took[a.j.ID] = a.sec
			waiting = append(waiting, a.j)
			line := mapIDs(InLine(waiting))
			for i := range promised { // it may go ahead
				if at := slices.Index(line, i); at < 0 || at >= slices.Index(line, a.j.ID) {
					delete(promised, i)
				}
			}
		}
		going = slices.DeleteFunc(going, func(j Job) bool { return started[j.ID]+took[j.ID] <= now+1e-6 })
		for i := range going {
			going[i].Ran = now - started[going[i].ID]
		}
		free := math.Inf(1)
		if measured {
			free = -2 + rng.Float64()*(budget.Cores+2)
		}
		start, why := Plan(waiting, going, budget, now, none(), "", free)
		if len(going) > 0 {
			for _, a := range waiting {
				for _, b := range start {
					if strings.Contains(why[a.ID], "cores idle") && (a.At < b.At || a.At == b.At && a.ID < b.ID) && b.ReqCores > free {
						return fmt.Sprintf("#%d took more than the idle cores, past #%d that waits for them", b.ID, a.ID)
					}
				}
			}
		}
		for _, j := range start {
			started[j.ID] = now
			waiting = slices.DeleteFunc(waiting, func(w Job) bool { return w.ID == j.ID })
			if !measured && now > promise(j.ID)+1e-3 {
				return fmt.Sprintf("#%d started after the time it was promised", j.ID)
			}
		}
		for _, j := range waiting {
			if strings.Contains(why[j.ID], "cores idle") && now-*j.Enqueued >= PatienceSec {
				return fmt.Sprintf("#%d still waits for idle CPU", j.ID)
			}
		}
		going = append(going, start...)
		if len(why) != len(waiting) {
			return "a waiting job has no reason, or a started one has"
		}
		for _, j := range waiting {
			if _, ok := why[j.ID]; !ok {
				return "a waiting job has no reason, or a started one has"
			}
		}
		if reason := Misfit(going, budget); reason != "" {
			return fmt.Sprintf("%v run together: %s", mapIDs(going), reason)
		}
		for a := range going {
			for b := a + 1; b < len(going); b++ {
				x, y := going[a], going[b]
				if x.Cwd != "" && x.Cwd == y.Cwd && !(x.ReadsOnly && y.ReadsOnly) {
					return "two jobs in one checkout, and one may write there"
				}
			}
		}
		line := InLine(waiting)
		for _, j := range line[min(1, len(line)):] {
			delete(promised, j.ID) // whoever is ahead of it may still delay it
		}
		if len(line) > 0 && !strings.Contains(why[line[0].ID], "checkout") {
			head := line[0]
			when, _ := Opening(head, going, budget, now)
			if !measured && when > promise(head.ID)+1e-3 {
				return fmt.Sprintf("#%d was promised %.0f, now %.0f", head.ID, promised[head.ID], when)
			}
			promised[head.ID] = math.Min(when, promise(head.ID))
		} else if len(line) > 0 {
			delete(promised, line[0].ID)
		}
	}
	return ""
}

func TestRandomQueues(t *testing.T) {
	for _, m := range []struct {
		name   string
		budget Budget
	}{{"homebase", Budget{6, 44.8}}, {"a 2-core, 8 GB machine", Budget{2, 5.6}}, {"a big machine", Budget{30, 90}}} {
		for seed := int64(0); seed < 120; seed++ {
			if w := simulate(rand.New(rand.NewSource(seed)), m.budget, 60, false); w != "" {
				t.Errorf("random queues on %s: never over budget, no promise broken, every job starts: seed %d: %s", m.name, seed, w)
				break
			}
		}
		for seed := int64(0); seed < 60; seed++ {
			if w := simulate(rand.New(rand.NewSource(seed)), m.budget, 60, true); w != "" {
				t.Errorf("and on %s with a busy CPU: never over budget, every job starts: seed %d: %s", m.name, seed, w)
				break
			}
		}
	}
}

func TestScheduler(t *testing.T) {
	hugo, brian := job(1, first(1), sized(4, 31.6), minutes(600), ran(Hour)), job(2, first(2), sized(4, 20), minutes(600))
	short := []Job{job(3, first(3), sized(1, 1.5)), job(4, first(4), sized(1, 1.5)), job(5, first(5), sized(1, 1.5))}
	start, why := plan(append([]Job{brian}, short...), []Job{hugo}, big(), 0)
	is(t, "short jobs run beside a long album while the next album waits", reflect.DeepEqual(idsOf(start), []int{3, 4}), idsOf(start), why)
	late, soon := job(9, first(9), sized(2, 1.5)), job(10, first(10), sized(2, 1.5), minutes(4))
	start, why = plan([]Job{job(2, first(2), sized(5, 1)), late, soon}, []Job{job(1, first(1), sized(3, 4), ran(25*60))}, big(), 0)
	is(t, "a job that would delay the first one waits, one done by then runs",
		reflect.DeepEqual(idsOf(start), []int{10}) && strings.Contains(why[9], "delay #2"), why)
	is(t, "two long jobs leave the short lane free",
		strings.Contains(Misfit([]Job{job(1, sized(2, 2), minutes(90)), job(2, sized(2, 2), minutes(90))}, big()), "short ones"))
	is(t, "one long job may take the whole machine", Misfit([]Job{job(1, sized(6, 44), minutes(600))}, big()) == "")
	slot := func(sec float64) Job { return job(8, sized(1, 1.5), held, ran(sec)) }
	a, _ := plan([]Job{slot(0)}, []Job{hugo}, big(), 0)
	b, _ := plan([]Job{hugo}, []Job{slot(0)}, big(), 0)
	is(t, "a CI job's slot fits beside a long album, and the album beside it",
		reflect.DeepEqual(idsOf(a), []int{8}) && reflect.DeepEqual(idsOf(b), []int{1}))
	whole := []Job{job(1, first(1), calm), job(2, first(2), minutes(5)), job(3, first(3), minutes(90))}
	start, _ = plan(whole, []Job{slot(3 * Hour)}, big(), 0)
	is(t, "a slot held past its hour lets short jobs by, and only those", reflect.DeepEqual(idsOf(start), []int{2}), idsOf(start))
	start, _ = plan(append(slices.Clone(whole), job(4, first(4))), []Job{slot(0.75 * Hour)}, big(), 0)
	is(t, "nor does a job that ends after the slot's hour", reflect.DeepEqual(idsOf(start), []int{2}), idsOf(start))
	small := Budget{2, 5.6}
	start, _ = plan([]Job{job(1, sized(2, 5), minutes(600))}, nil, small, 0)
	is(t, "a small machine runs a long job", reflect.DeepEqual(idsOf(start), []int{1}))
	start, _ = plan([]Job{job(2)}, []Job{job(1, calm)}, big(), 0)
	is(t, "nothing runs beside a calm job", len(start) == 0)
	start, _ = plan([]Job{job(2, calm)}, []Job{job(1)}, big(), 0)
	is(t, "a calm job waits for an empty machine", len(start) == 0)
	start, _ = plan([]Job{job(1, first(1), in("x")), job(2, first(2), in("x")), job(3, first(3), in("y"))}, nil, big(), 0)
	is(t, "one job per checkout, and the next checkout goes on", reflect.DeepEqual(idsOf(start), []int{1, 3}), idsOf(start))
	readers := []Job{job(1, first(1), in("x"), readsOnly), job(2, first(2), in("x"), readsOnly), job(3, first(3), in("x"))}
	start, _ = plan(readers, nil, big(), 0)
	is(t, "jobs that only read one checkout run together, and no writer beside them", reflect.DeepEqual(idsOf(start), []int{1, 2}), idsOf(start))
	start, _ = plan(readers[:2], readers[2:], big(), 0)
	is(t, "nor a reader beside a writer", len(start) == 0)
	start, why = Plan([]Job{job(1, first(1)), job(2, first(2))}, nil, big(), 0, map[int]string{1: "on battery"}, "", inf())
	is(t, "a barred job reserves nothing", reflect.DeepEqual(idsOf(start), []int{2}) && reflect.DeepEqual(why, map[int]string{1: "on battery"}), why)
	start, _ = Plan([]Job{job(1, first(1)), job(2, first(2))}, nil, big(), 0, none(), "disk", inf())
	is(t, "a stop lets one job run, not two", reflect.DeepEqual(idsOf(start), []int{1}))
	now := 1e6
	order := []string{"low", "normal", "high", "urgent"}
	slices.SortFunc(order, func(a, b string) int {
		return int(math.Copysign(1, OrderNumber(now, a, nil, 0)-OrderNumber(now, b, nil, 0)))
	})
	is(t, "priorities order the line", reflect.DeepEqual(order, []string{"urgent", "high", "normal", "low"}), order)
	is(t, "a day-old normal job is ahead of a new high one", OrderNumber(now-24*Hour, "normal", nil, 0) < OrderNumber(now, "high", nil, 0))
	soonDue, farDue := now+Hour, now+48*Hour
	is(t, "a near deadline moves a job earlier", OrderNumber(now, "normal", &soonDue, 600) < now)
	is(t, "a far one leaves it", OrderNumber(now, "normal", &farDue, 600) == now)

	moved := func(ats []float64, which []int, after int) ([]int, map[int]float64) {
		var jobs []Job
		for i, at := range ats {
			jobs = append(jobs, job(i+1, first(at)))
		}
		nw := Move(jobs, which, after)
		for i := range jobs {
			if at, ok := nw[jobs[i].ID]; ok {
				jobs[i].At = at
			}
		}
		return idsOf(InLine(jobs)), nw
	}
	got, nw := moved([]float64{1, 2, 3}, []int{3}, 0)
	is(t, "a job moves to the front", reflect.DeepEqual(got, []int{3, 1, 2}) && len(nw) == 1, got, nw)
	got, nw = moved([]float64{1, 2, 3}, []int{1}, 2)
	is(t, "one moves behind another, and nobody else's number changes", reflect.DeepEqual(got, []int{2, 1, 3}) && len(nw) == 1, got, nw)
	got, _ = moved([]float64{5, 5, 5, 9}, []int{4}, 1)
	is(t, "one moves between two with the same number", reflect.DeepEqual(got, []int{1, 4, 2, 3}), got)
	got, _ = moved([]float64{1, 2, 3}, []int{1}, 3)
	is(t, "one moves to the end", reflect.DeepEqual(got, []int{2, 3, 1}), got)
	got, _ = moved([]float64{1, 2, 3, 4}, []int{4, 2}, 0)
	is(t, "several go first in the order given", reflect.DeepEqual(got, []int{4, 2, 1, 3}), got)
	for seed := int64(0); seed < 300; seed++ {
		rng := rand.New(rand.NewSource(seed))
		var ats []float64
		var jobs []Job
		for i := 1; i <= 6; i++ {
			at := []float64{1, 1, 2, 3}[rng.Intn(4)]
			ats, jobs = append(ats, at), append(jobs, job(i, first(at)))
		}
		which := rng.Perm(6)[:1+rng.Intn(3)]
		for i := range which {
			which[i]++
		}
		var rest []int
		for _, i := range idsOf(InLine(jobs)) {
			if !slices.Contains(which, i) {
				rest = append(rest, i)
			}
		}
		choices := append([]int{0}, rest...)
		after := choices[rng.Intn(len(choices))]
		cut := 0
		if after != 0 {
			cut = slices.Index(rest, after) + 1
		}
		want := append(append(slices.Clone(rest[:cut]), which...), rest[cut:]...)
		if got, _ := moved(ats, which, after); !reflect.DeepEqual(got, want) {
			t.Errorf("any move puts jobs exactly where asked: seed %d: %v, not %v", seed, got, want)
			break
		}
	}
}

func TestBusyCPU(t *testing.T) {
	b, now := Budget{8, 44.8}, 1e6
	run := func(waiting []Job, free float64, running ...Job) ([]Job, map[int]string) {
		return Plan(waiting, running, b, now, none(), "", free)
	}
	nine := job(9)
	var five []Job
	for i := 1; i <= 5; i++ {
		five = append(five, job(i, first(float64(i))))
	}
	start, _ := run(five, 3, nine)
	is(t, "jobs start until the idle cores are given out", reflect.DeepEqual(idsOf(start), []int{1, 2, 3}), idsOf(start))
	two := []Job{job(1, first(1), sized(2, 1), queued(now-30)), job(2, first(2), queued(now-10))}
	start, why := run(two, 1.5, nine)
	is(t, "one that books more than is idle waits, a smaller one passes it",
		reflect.DeepEqual(idsOf(start), []int{2}) && strings.Contains(why[1], "1.5 cores idle"), why)
	two[0] = job(1, first(1), sized(2, 1), queued(now-PatienceSec))
	start, _ = run(two, 1.5, nine)
	is(t, "after ten minutes it starts, for a full CPU only slows work", reflect.DeepEqual(idsOf(start), []int{1}), idsOf(start))
	line := []Job{job(6011, first(1), sized(4, 8), queued(now-840)), job(6012, first(2), sized(4, 8), queued(now-780))}
	for _, i := range []int{6013, 6015, 6025, 6026, 6027} {
		line = append(line, job(i, first(float64(i)), sized(0.8, 4), queued(now-340)))
	}
	start, why = run(line, 2.8, job(6007, sized(2, 8)), job(6024, sized(1, 4)))
	is(t, "the line of 31 December moves: the job that lacks idle CPU starts, and the next waits for booked cores only",
		len(start) > 0 && start[0].ID == 6011 && strings.Contains(why[6012], "cores 11 of 8"), idsOf(start), why)
	fresh := append([]Job{job(6011, first(1), sized(4, 8), queued(now-60))}, line[2:]...)
	start, _ = run(fresh, 2.8, job(6007, sized(2, 8)))
	is(t, "and before its ten minutes the others pass it", reflect.DeepEqual(idsOf(start), []int{6013, 6015, 6025}), idsOf(start))
	booked := job(7000, sized(5, 8))
	older, urgent := job(7159, first(2), sized(3, 4), queued(now-900)), job(7188, first(1), sized(2, 4), queued(now-120))
	start, why = run([]Job{older, urgent}, 0.4, booked)
	is(t, "1 January: a job that has waited its ten minutes does not pass a newer one ahead of it that waits for idle CPU",
		len(start) == 0 && strings.Contains(why[7188], "0.4 cores idle") && strings.Contains(why[7159], "#7188"), idsOf(start), why)
	start, _ = run([]Job{older, urgent, job(7200, first(3), queued(now))}, 1.2, booked)
	is(t, "one that the idle cores hold still passes both", reflect.DeepEqual(idsOf(start), []int{7200}), idsOf(start))
	patient := job(7188, first(1), sized(2, 4), queued(now-PatienceSec))
	start, _ = run([]Job{older, patient}, 0.4, booked)
	is(t, "and the one ahead starts first once its own ten minutes are over", reflect.DeepEqual(idsOf(start), []int{7188}), idsOf(start))
	a, _ := run(line[:1], 2.8, job(1, sized(1, 40)))
	c, _ := Plan(line[:1], []Job{nine}, b, now, none(), "1 process left", 2.8)
	is(t, "memory and a stop hold it back however long it waited", len(a) == 0 && len(c) == 0)
	start, _ = run(two, -5)
	is(t, "with nothing running a job starts on any machine", reflect.DeepEqual(idsOf(start), []int{1}), idsOf(start))
	is(t, "memory a job took past its booking is not given out again",
		strings.Contains(Misfit([]Job{job(1, sized(1, 4), nowGB(40)), job(2, sized(1, 8))}, b), "memory"))
}
