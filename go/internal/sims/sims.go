// Package sims shuts down the simulators a job leaves running. A port of lib/simq_sims.py.
package sims

import (
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"syscall"
	"time"

	"jolly/internal/machine"
	"jolly/internal/store"
	"jolly/internal/types"
)

const idleMinutes = 10

// All of them together stay under the leader's wait for an unlaunched job: a simulator job reaps before it starts.
var psTimeout, shutdownTimeout = 10 * time.Second, 45 * time.Second

func turnSec() float64 { return machine.ForcedFloat("reap_turn_sec", 15) }

// hostCommands is the command line of every process that may be using a simulator; none when ps says nothing. Not the
// simulators' own, and not one shutting a simulator down: another queue's reap would count as a user of it.
func hostCommands() []string {
	var out []string
	for _, l := range strings.Split(machine.Output(psTimeout, "ps", "-axo", "command="), "\n") {
		if l == "" || strings.Contains(l, "/CoreSimulator/Devices/") || strings.Contains(l, "launchd_sim") ||
			strings.Contains(l, "simq") || strings.Contains(l, types.Name) || strings.Contains(l, "simctl shutdown") {
			continue
		}
		out = append(out, l)
	}
	return out
}

var launchd = regexp.MustCompile(`^(\w+ +\w+ +\d+ [\d:]+ \d+) +launchd_sim .*/CoreSimulator/Devices/([0-9A-F-]{36})/`)

// booted is {udid: when it booted} for every running simulator, from its launchd_sim process: `simctl list` can take
// minutes on a loaded Mac. nil when ps says nothing.
func booted() map[string]float64 {
	if machine.Linux {
		return map[string]float64{}
	}
	text := machine.Output(psTimeout, "ps", "-axo", "lstart=,command=")
	if text == "" {
		return nil
	}
	found := map[string]float64{}
	for _, l := range strings.Split(text, "\n") {
		if m := launchd.FindStringSubmatch(strings.TrimSpace(l)); m != nil {
			if t, err := time.ParseInLocation("Mon Jan 2 15:04:05 2006", strings.Join(strings.Fields(m[1]), " "), time.Local); err == nil {
				found[m[2]] = float64(t.Unix())
			}
		}
	}
	return found
}

func deviceName(udid string) string {
	home, _ := os.UserHomeDir()
	plist := filepath.Join(home, "Library/Developer/CoreSimulator/Devices", udid, "device.plist")
	if name := strings.TrimSpace(machine.Output(5*time.Second, "plutil", "-extract", "name", "raw", "-o", "-", plist)); name != "" {
		return name
	}
	return udid
}

// span is a job's time: when it started and, once over, when it ended.
type span struct {
	started, ended float64
	heavy          bool
}

// inTimeOf is whether a simulator booted at boot did so while the job ran; ps gives whole seconds.
func (s span) inTimeOf(boot float64) bool {
	return float64(int64(s.started)) <= boot && (s.ended == 0 || boot <= s.ended)
}

// FinishedWith is which of sims ({udid: boot time}) to shut down. Never one a process has named, nor one that booted
// while a running job ran, which may be that job's. Of the rest, one that booted while a job now over ran goes at once;
// any other after idleMinutes, and not while a simulator job runs: a job that launches an app and then only watches its
// files names no simulator for minutes at a time, and the Wavelength film was shut down at frame 72 that way. A heavy
// job uses no simulator it did not boot.
func finishedWith(sims map[string]float64, named map[string]bool, running, over []span, idleSince map[string]float64, now float64) []string {
	var out []string
	allHeavy := true
	for _, j := range running {
		allHeavy = allHeavy && j.heavy
	}
	for u, boot := range sims {
		if named[u] || bootedIn(running, boot) {
			continue
		}
		since, ok := idleSince[u]
		if !ok {
			since = now
		}
		if bootedIn(over, boot) || (now-since >= idleMinutes*60 && allHeavy) {
			out = append(out, u)
		}
	}
	return out
}

func bootedIn(js []span, boot float64) bool {
	for _, j := range js {
		if j.inTimeOf(boot) {
			return true
		}
	}
	return false
}

// Reap shuts down every simulator finishedWith picks. ensure starts the leader when jobs wait.
func Reap(d store.Dirs, ensure func()) {
	d.Make()
	if len(d.JobIDs()) > 0 {
		ensure()
	}
	turn, err := os.OpenFile(filepath.Join(d.Root, "reap"), os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o644)
	if err != nil {
		return
	}
	until := time.Now().Add(time.Duration(turnSec() * float64(time.Second)))
	for !store.TryLock(turn, syscall.LOCK_EX) {
		if time.Now().After(until) {
			turn.Close()
			return // the record of this job stays, for the next reap
		}
		time.Sleep(200 * time.Millisecond)
	}
	sims, now := booted(), float64(time.Now().UnixNano())/1e9
	if sims == nil {
		turn.Close()
		return
	}
	over := map[int]span{}
	for _, id := range d.EndedIDs() {
		var r map[string]any
		if store.ReadJSON(filepath.Join(d.Ended, strconv.Itoa(id)+".json"), &r) {
			s, _ := r["started"].(float64)
			e, _ := r["ended"].(float64)
			over[id] = span{started: s, ended: e}
		}
	}
	var done []string
	names := map[string]string{}
	if len(sims) > 0 {
		var running []span
		simJob := false
		for _, j := range d.ReadJobs() {
			if _, isOver := over[j.ID()]; j.S("state") != "running" || isOver {
				continue
			}
			running = append(running, span{started: j.F("started"), heavy: j.S("kind") == "heavy"})
			simJob = simJob || j.S("kind") != "heavy"
		}
		host := hostCommands()
		if len(host) == 0 {
			turn.Close()
			return
		}
		named := map[string]bool{}
		for u := range sims {
			names[u] = deviceName(u)
			for _, l := range host {
				if strings.Contains(l, u) || strings.Contains(l, "name="+names[u]) {
					named[u] = true
					break
				}
			}
		}
		seenPath := filepath.Join(d.Root, "idle-since.json")
		var was map[string]float64
		store.ReadJSON(seenPath, &was)
		seen := map[string]float64{}
		if !simJob {
			for u := range sims {
				if named[u] {
					continue
				}
				if t, ok := was[u]; ok {
					seen[u] = t
				} else {
					seen[u] = now
				}
			}
		}
		var overs []span
		for _, s := range over {
			overs = append(overs, s)
		}
		done = finishedWith(sims, named, running, overs, seen, now)
		for _, u := range done {
			delete(seen, u)
		}
		_ = store.WriteJSON(seenPath, seen)
	}
	turn.Close()
	// All at once: one at a time took two minutes each under load.
	stopping := map[string]*exec.Cmd{}
	for _, u := range done {
		c := exec.Command("xcrun", "simctl", "shutdown", u)
		if c.Start() == nil {
			stopping[u] = c
		}
	}
	deadline := time.Now().Add(shutdownTimeout)
	for u, c := range stopping {
		ended := make(chan error, 1)
		go func() { ended <- c.Wait() }()
		var err error
		select {
		case err = <-ended:
		case <-time.After(time.Until(deadline)):
			_ = c.Process.Kill()
			err = <-ended
			if err == nil {
				err = fmt.Errorf("killed")
			}
		}
		if err == nil {
			fmt.Fprintf(os.Stderr, "%s: shut down %s (%s), nobody is using it\n", types.Name, names[u], u)
		} else {
			fmt.Fprintf(os.Stderr, "%s: could not shut down %s (%s); the next reap tries again\n", types.Name, names[u], u)
		}
	}
	// A record stays until every simulator of its time is down, so a failed shutdown is tried again.
	if len(done) > 0 {
		sims = booted()
	}
	if sims == nil {
		return
	}
	clearing := map[int]bool{} // the leader has yet to clear these, and would write the record again
	for _, id := range d.JobIDs() {
		clearing[id] = true
	}
	for id, r := range over {
		keep := clearing[id]
		for _, boot := range sims {
			keep = keep || r.inTimeOf(boot)
		}
		if !keep {
			_ = os.Remove(filepath.Join(d.Ended, strconv.Itoa(id)+".json"))
		}
	}
}
