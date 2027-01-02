package client

import (
	"encoding/json"
	"errors"
	"io"
	"jolly/internal/types"
	"os"
	"os/exec"
	"sync"
	"syscall"

	"jolly/internal/cno"
	"jolly/internal/machine"
	"jolly/internal/place"
	"jolly/internal/qlog"
	"jolly/internal/store"
)

// placed is the end of a job that ran on another computer.
type placed struct {
	code int
	host string
}

func tell(d store.Dirs, j store.Job, fields map[string]any) bool {
	return d.Ask([]map[string]any{{"id": j.ID(), "note": fields}}, 5, func() { EnsureLeader(d) })
}

// placedOn has the leader send the job to host; whether it went. It waits as long as the leader takes: a request left
// behind is still carried out later, and the job then stood as placed for good while its own queue process waited here.
// starts: there is no line there.
func placedOn(d store.Dirs, j store.Job, host, why string, starts bool) bool {
	d.Ask([]map[string]any{{"id": j.ID(), "place": map[string]any{"host": host, "why": why}, "starts": starts}}, -1, func() { EnsureLeader(d) })
	return d.ReadJob(j.ID()).S("state") == "placed"
}

func needOf(j store.Job) place.Need {
	var n place.Need
	b, _ := json.Marshal(j["needs"])
	_ = json.Unmarshal(b, &n)
	return n
}

func strs(v any) []string {
	var out []string
	xs, _ := v.([]any)
	for _, x := range xs {
		if s, ok := x.(string); ok {
			out = append(out, s)
		}
	}
	return out
}

// elsewhereFor is what waitForRoom asks every pass: once the job has waited a while here, it goes to the computer with
// the most idle cores that can take it, if there is one; a job that cannot leave says why in `ls`. Once the job has run
// elsewhere it returns its end.
func elsewhereFor(d store.Dirs, j store.Job, argv []string, need place.Need, cloud *cno.Plan) func() *placed {
	if types.Getenv("NO_PLACE") == "1" || types.Getenv("PLACE") == "off" || j.B("held") {
		return func() *placed { return nil }
	}
	next, cloudAt := 0.0, 0.0
	note := j.S("placement")
	p := place.For(d)
	return func() *placed {
		t := now()
		if t-j.F("enqueued") < place.PlaceAfterSec() || t < next {
			return nil
		}
		next = t + place.PlaceEverySec()
		cur := d.ReadJob(j.ID())
		if cur.S("state") != "waiting" {
			return nil
		}
		if cloud != nil && t >= cloudAt { // a cno job that fits ops's cno worker: one more computer it may go to
			cloudAt = t + 30
			if cloud.Ready() {
				why := "ops-cno-worker is ready; here it waits"
				if why != note {
					tell(d, j, map[string]any{"placement": why})
				}
				if placedOn(d, j, "ops-cno-worker", why, true) {
					say("#%d placed on ops-cno-worker (slug=%s): %s", j.ID(), cloud.Slug, why)
					return &placed{teeRun(j, cloud.Command()), "ops-cno-worker"}
				}
			}
		}
		hs := place.Hosts()
		if len(hs) == 0 {
			return nil
		}
		taken := map[string][2]float64{}
		for _, h := range hs {
			taken[h.Name] = p.Claimed(h.Name)
		}
		var chosen *place.Host
		var why string
		refused := strs(cur["refused"])
		if need.Stay != "" {
			why = "stays here: " + need.Stay
		} else {
			chosen, why = place.Choose(place.Job{Cores: cur.F("req_cores"), RAMGB: cur.F("req_ram_gb"), Refused: refused}, need, hs,
				p.Survey(hs, 0), taken)
		}
		if why != note {
			note = why
			tell(d, j, map[string]any{"placement": why})
		}
		if chosen == nil {
			return nil
		}
		p.Claim(chosen.Name, cur.F("req_cores"), cur.F("req_ram_gb"))
		if !placedOn(d, j, chosen.Name, why, false) {
			return nil // it started here meanwhile, or was taken out of line
		}
		say("#%d placed on %s: %s", j.ID(), chosen.Name, why)
		code, err := remoteRun(p, *chosen, sentOf(cur, j, need), argv, j.S("log_path"))
		var lost place.Lost
		var unfit place.Unfit
		switch {
		case errors.As(err, &lost):
			say("#%d %s failed (%s); it waits here again, in its place", j.ID(), chosen.Name, lost.Why)
			p.Down(chosen.Name, lost.Why)
			d.Ask([]map[string]any{{"id": j.ID(), "unplace": true, "set": map[string]any{"placement": chosen.Name + " failed: " + lost.Why}}}, 5,
				func() { EnsureLeader(d) })
		case errors.As(err, &unfit):
			say("#%d cannot run on %s (%s); it waits here again, in its place", j.ID(), chosen.Name, unfit.Why)
			d.Ask([]map[string]any{{"id": j.ID(), "unplace": true,
				"set": map[string]any{"refused": append(refused, chosen.Name), "placement": chosen.Name + ": " + unfit.Why}}}, 5, func() { EnsureLeader(d) })
		default:
			for k, v := range place.ImageOf(qlog.Tail(j.S("log_path"), 120)) { // written down beside its exit code
				j[k] = v
			}
			return &placed{code, chosen.Name}
		}
		return nil
	}
}

func sentOf(cur, j store.Job, need place.Need) place.Sent {
	cores := cur.F("cores")
	if cores == 0 {
		cores = cur.F("req_cores")
	}
	return place.Sent{ID: j.ID(), Label: cur.S("label"), Priority: cur.S("priority"), Kind: cur.S("kind"), Timeout: cur.F("timeout_min"),
		Cores: cores, RAMGB: cur.F("req_ram_gb"), MaxRAM: cur.F("max_ram_gb"), ReadsOnly: cur.B("reads_only"), Offline: cur.B("offline"),
		Stated: need.Stated, UID: j.S("uid"), Worker: j.S("worker"), Cwd: cur.S("cwd"), Portable: len(need.Names) == 0}
}

// spawnTee starts argv in a session of its own, its output in the job's log and on this terminal.
func spawnTee(argv []string, lg *qlog.Writer, started func(pid int)) (func() int, error) {
	cmd := exec.Command(argv[0], argv[1:]...)
	cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
	so, _ := cmd.StdoutPipe()
	se, _ := cmd.StderrPipe()
	if err := cmd.Start(); err != nil {
		return nil, err
	}
	started(cmd.Process.Pid)
	var wg sync.WaitGroup
	for _, pipe := range []struct {
		r  io.Reader
		to *os.File
	}{{so, os.Stdout}, {se, os.Stderr}} {
		wg.Add(1)
		go func() { defer wg.Done(); qlog.Tee(pipe.r, &syncOut{pipe.to}, lg) }()
	}
	return func() int {
		wg.Wait() // the pipes first: Wait closes them
		return exitOf(cmd.Wait())
	}, nil
}

// children stops what runs a job elsewhere when this process is told to stop, and ends with the signal.
type children struct {
	mu   sync.Mutex
	pids []int
	ch   chan os.Signal
}

func forwardToChildren() *children {
	c := &children{ch: make(chan os.Signal, 4)}
	signalNotify(c.ch)
	go func() {
		for s := range c.ch {
			c.mu.Lock()
			for _, p := range c.pids {
				_ = machine.SignalGroup(p, syscall.SIGTERM)
			}
			c.mu.Unlock()
			if sig, ok := s.(syscall.Signal); ok {
				os.Exit(128 + int(sig))
			}
		}
	}()
	return c
}

func (c *children) add(pid int) { c.mu.Lock(); c.pids = append(c.pids, pid); c.mu.Unlock() }
func (c *children) stop()       { signalStop(c.ch) }

// remoteRun runs the job on host with its output in this job's log and on this terminal: the exit code.
func remoteRun(p place.Place, host place.Host, j place.Sent, argv []string, logPath string) (int, error) {
	lg := qlog.Open(logPath)
	defer lg.Close()
	c := forwardToChildren()
	defer c.stop()
	return p.Execute(host, j, argv, func(a []string) (func() int, error) { return spawnTee(a, lg, c.add) }, func(s string) { say("%s", s) })
}

// teeRun runs argv (the cno worker's command) with its output in the job's log and on this terminal: the exit code.
func teeRun(j store.Job, argv []string) int {
	lg := qlog.Open(j.S("log_path"))
	defer lg.Close()
	c := forwardToChildren()
	defer c.stop()
	wait, err := spawnTee(argv, lg, c.add)
	if err != nil {
		say("%s: %v", argv[0], err)
		return 127
	}
	return wait()
}
