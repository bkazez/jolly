package client

import (
	"encoding/json"
	"math"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"time"

	"jolly/internal/sims"
	"jolly/internal/store"
	"jolly/internal/types"
)

// profiler is session-profile's command line (agent-ops): what earlier runs of a label took, and where this one goes.
// The queue runs without it.
func profiler(args ...string) *exec.Cmd {
	home, _ := os.UserHomeDir()
	lib := filepath.Join(home, "Projects/agent-ops/lib/session_profile.py")
	if _, err := os.Stat(lib); err != nil {
		return nil
	}
	return exec.Command("python3", append([]string{lib}, args...)...)
}

// limits is how long a job labelled label may wait and run before either is an overrun; none without history.
func limits(label string) (wait, run float64) {
	wait, run = math.Inf(1), math.Inf(1)
	cmd := profiler(types.Name+"-limits", label)
	if cmd == nil {
		return
	}
	out, err := runFor(cmd, 10*time.Second)
	var got [2]float64
	if err != nil || json.Unmarshal([]byte(strings.TrimSpace(out)), &got) != nil {
		return
	}
	return got[0], got[1]
}

// record tells the profiler how the job went.
func record(j store.Job, code int, ended float64) {
	cmd := profiler(types.Name + "-record")
	if cmd == nil {
		return
	}
	b, _ := json.Marshal(map[string]any{"job": j, "code": code, "ended": ended})
	cmd.Stdin = strings.NewReader(string(b))
	_, _ = runFor(cmd, 10*time.Second)
}

func runFor(cmd *exec.Cmd, timeout time.Duration) (string, error) {
	var out strings.Builder
	cmd.Stdout = &out
	if err := cmd.Start(); err != nil {
		return "", err
	}
	done := make(chan error, 1)
	go func() { done <- cmd.Wait() }()
	select {
	case err := <-done:
		return out.String(), err
	case <-time.After(timeout):
		_ = cmd.Process.Kill()
		<-done
		return out.String(), os.ErrDeadlineExceeded
	}
}

// Reap is `reap`: it shuts down the simulators no job is using.
func Reap(d store.Dirs) { sims.Reap(d, func() { EnsureLeader(d) }) }
