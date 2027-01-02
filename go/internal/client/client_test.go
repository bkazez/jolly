package client

import (
	"bytes"
	"os"
	"os/exec"
	"strings"
	"testing"

	"jolly/internal/store"
	"jolly/internal/types"
)

// TestALineThatIsBehind: the line still calls job 2 running, and number 2 already belongs to a job that waits.
func TestALineThatIsBehind(t *testing.T) {
	d := store.New(t.TempDir())
	d.Make()
	if f, err := os.Create(d.Leader); err == nil {
		f.Close()
	}
	d.Touch() // a leader that has just passed: none is started
	mine := store.Job{"id": 1.0, "state": "waiting", "enqueued": now()}
	for _, w := range []struct {
		path string
		v    any
	}{{d.JobPath(1), mine}, {d.JobPath(2), store.Job{"id": 2.0, "state": "waiting"}},
		{d.Line, map[string]any{"order": []int{1}, "why": map[string]string{}, "running": []int{2}}}} {
		if err := store.WriteJSON(w.path, w.v); err != nil {
			t.Fatal(err)
		}
	}
	var out bytes.Buffer
	old := said
	said = &out
	defer func() { said = old }()
	passes := 0
	got, _ := waitForRoom(d, mine, 3600, func() bool { return true }, func() *placed {
		if passes++; passes == 1 {
			store.WriteJSON(d.JobPath(1), store.Job{"id": 1.0, "state": "running"})
			d.Touch()
		}
		return nil
	})
	if got.S("state") != "running" || out.String() != types.Name+": #1 waiting, 1 in line; running: \n" {
		t.Errorf("a job waits on when the line names a job that is not running: %v %q", got, out.String())
	}
}

func TestSignature(t *testing.T) {
	for _, c := range []struct {
		argv []string
		kind string
	}{
		{[]string{"bin/board-test", "orders"}, "board-test"}, {[]string{"bash", "/tmp/x/run2.sh"}, "run2.sh"},
		{[]string{"python3", "-u", "t/a.py"}, "a.py"}, {[]string{"env", "A=1", "nice", "-n", "10", "bin/stile-test"}, "stile-test"},
		{[]string{"bash", "-c", "true"}, ""}, {[]string{"sleep", "5"}, ""}, {[]string{"bash", "-c", "cd x && cmake ."}, "cmake"},
		{[]string{"python3", "-m", "pytest"}, "pytest"},
	} {
		if got := Signature(c.argv); got != c.kind {
			t.Errorf("the kind of `%s` is %q, not %q", strings.Join(c.argv, " "), c.kind, got)
		}
	}
}

func TestShimWaitsForItsQueue(t *testing.T) {
	for _, goAhead := range []bool{false, true} {
		r, w, err := os.Pipe()
		if err != nil {
			t.Fatal(err)
		}
		mark := t.TempDir() + "/ran"
		cmd := exec.Command("sh", "-c", shim, "sh", "touch", mark)
		cmd.ExtraFiles = []*os.File{r} // fd 3
		if err := cmd.Start(); err != nil {
			t.Fatal(err)
		}
		r.Close()
		if goAhead {
			w.WriteString("1\n")
		}
		w.Close()
		cmd.Wait()
		if _, err := os.Stat(mark); (err == nil) != goAhead {
			t.Errorf("go ahead %v, yet the command ran: %v", goAhead, err == nil)
		}
	}
}

// TestAJobKnowsItIsInside: a script that tests either name to know it runs inside the queue finds this job's id.
func TestAJobKnowsItIsInside(t *testing.T) {
	env := strings.Join(JobEnv(store.Job{"id": 41.0, "state": "running", "cores": 2.0, "ram_gb": 1.0}), "\n") + "\n"
	for _, want := range []string{"STILE_JOB=41\n", "SIMQ_JOB=41\n", "STILE_CEILING_GB=", "SIMQ_CEILING_GB="} {
		if !strings.Contains(env, want) {
			t.Errorf("job environment lacks %q", want)
		}
	}
}
