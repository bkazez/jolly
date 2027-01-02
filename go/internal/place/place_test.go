package place

import (
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
)

func status(cpus, busy, used, waiting float64) Status {
	b, _ := json.Marshal(map[string]any{"cpus": cpus, "ram_gb": 64, "memory_pressure": 1, "cpu_busy_pct": busy, "waiting": waiting,
		"budget": map[string]any{"cores_used": used, "cores_allocatable": cpus - 2, "ram_gb_used": 0, "ram_gb_allocatable": 48}})
	var st Status
	_ = json.Unmarshal(b, &st)
	return st
}

func idle() Status { return status(16, 10, 0, 0) }

// repo is a git checkout named name, in a directory of the test's own.
func repo(t *testing.T, name string, files map[string]string) string {
	t.Helper()
	dir := filepath.Join(t.TempDir(), name)
	if err := os.MkdirAll(dir, 0o755); err != nil {
		t.Fatal(err)
	}
	if out, err := exec.Command("git", "-C", dir, "init", "-q").CombinedOutput(); err != nil {
		t.Fatal(string(out))
	}
	for f, text := range files {
		if err := os.WriteFile(filepath.Join(dir, f), []byte(text), 0o755); err != nil {
			t.Fatal(err)
		}
	}
	return dir
}

func TestNeeds(t *testing.T) {
	here := repo(t, "suite", map[string]string{"t.sh": "#!/bin/bash\necho hi\n", "x.sh": "#!/bin/bash\nxcodebuild test\n",
		"m.sh": "#!/bin/bash\n# stile: macos\necho hi\n", "au.sh": "#!/bin/bash\n# simq: needs au\n",
		"fixture-test": "#!/usr/bin/env python3\nFIXTURE = 'xcodebuild -version; xcrun simctl boot x; /Users/ben/Music/Recordings'\n",
		"echo-test":    "#!/bin/bash\n# xcodebuild would need a Mac\necho 'xcodebuild'\ncat <<EOF\nxcrun simctl\nEOF\nx=$(true)\n",
		"run-test":     "#!/bin/bash\nset -e\nif true; then\n  sudo xcrun simctl list\nfi\n"})
	got := func(script string, asked []string, calm bool) Need {
		return Needs([]string{"bash", script}, here, asked, calm, filepath.Join(here, script))
	}
	if n := got("t.sh", nil, false); n.OS != "any" || n.Stay != "" {
		t.Errorf("a plain script may run anywhere: %+v", n)
	}
	if n := got("x.sh", nil, false); n.OS != "macos" || !strings.Contains(n.Why, "xcodebuild") {
		t.Errorf("a script that calls xcodebuild needs macOS, and says why: %+v", n)
	}
	if n := got("m.sh", nil, false); n.OS != "macos" {
		t.Errorf("a script may say it needs macOS itself: %+v", n)
	}
	if n := got("t.sh", []string{"macos"}, false); n.OS != "macos" {
		t.Errorf("--needs macos wins: %+v", n)
	}
	if n := Needs([]string{"xcrun", "simctl", "boot", "x"}, here, nil, false, ""); n.OS != "macos" {
		t.Errorf("a job that boots a simulator needs macOS: %+v", n)
	}
	if n := got("t.sh", nil, true); n.OS != "macos" {
		t.Errorf("a recording stays where it is typed: %+v", n)
	}
	if n := Needs([]string{"bash", "t.sh"}, t.TempDir(), nil, false, ""); n.Stay == "" {
		t.Errorf("outside a git checkout nothing can be copied: %+v", n)
	}
	if n := Needs([]string{"cno", "mix", "--device", "mps"}, here, nil, false, ""); !reflect.DeepEqual(n.Names, []string{"macos", "metal"}) {
		t.Errorf("Metal is named from the command: %+v", n)
	}
	if n := Needs([]string{"bash", "t.sh"}, here, nil, false, filepath.Join(here, "au.sh")); !reflect.DeepEqual(n.Names, []string{"au", "macos"}) {
		t.Errorf("a script may name what it needs: %+v", n)
	}
	for name, want := range map[string][]string{"fixture-test": {}, "echo-test": {}, "run-test": {"macos", "simulator", "xcode"}} {
		if n := got(name, nil, false); !reflect.DeepEqual(n.Names, want) {
			t.Errorf("%s: needs come from what it runs, not from its text: %v", name, n.Names)
		}
	}
	root, _ := filepath.Abs("../../..")
	suite := filepath.Join(root, "bin/stile-test")
	if n := Needs([]string{"python3", "bin/stile-test"}, root, nil, false, suite); len(n.Names) != 0 {
		t.Errorf("the queue's suite, whose text names xcrun, needs nothing from a Mac: %+v", n)
	}
	if n := Needs([]string{"python3", "/Users/runner/work/bin/stile-test"}, root, nil, false, suite); !reflect.DeepEqual(n.Names, []string{"macos"}) {
		t.Errorf("a command line with a Mac path stays on a Mac: it is sent as it is: %+v", n)
	}
	if n := Needs([]string{"true"}, repo(t, "billing", nil), nil, false, ""); n.Stay == "" {
		t.Errorf("a guarded repo never leaves: %+v", n)
	}
}

func TestKnownNeeds(t *testing.T) {
	_, err := KnownNeeds("metall")
	if err == nil || !strings.Contains(err.Error(), "metall") || !strings.Contains(err.Error(), "coreaudio") || !strings.Contains(err.Error(), "metal (") {
		t.Errorf("an unknown need is refused with the known ones: %v", err)
	}
	if names, err := KnownNeeds("Metal, macos"); err != nil || !reflect.DeepEqual(names, []string{"macos", "metal"}) {
		t.Errorf("known needs are read: %v %v", names, err)
	}
}

func TestChooseByNeed(t *testing.T) {
	hs := []Host{{Name: "homebase", OS: "macos", Offers: []string{"macos", "metal"}, Rsh: "ssh"}, {Name: "ops", OS: "linux", Offers: []string{"linux"}}}
	j := Job{Cores: 0.5, RAMGB: 1}
	sts := map[string]Status{"homebase": idle(), "ops": idle()}
	if h, why := Choose(j, Need{Names: []string{"metal"}, OS: "macos", Why: "asked"}, hs, sts, nil); h == nil || h.Name != "homebase" {
		t.Errorf("a job that needs Metal goes only to a computer that offers it: %s", why)
	}
	if h, why := Choose(j, Need{Names: []string{"au"}, OS: "macos", Why: "asked"}, hs, sts, nil); h != nil || !strings.Contains(why, "no au") {
		t.Errorf("and stays when none does, saying which lacks what: %s", why)
	}
}

func TestChoice(t *testing.T) {
	j := Job{Cores: 0.5, RAMGB: 1.5}
	hs := []Host{{Name: "homebase", OS: "macos"}, {Name: "ops", OS: "linux"}, {Name: "ops-burst", OS: "linux"}}
	anyNeed := Need{OS: "any"}
	full := status(16, 99, 0, 0) // 0.16 cores idle of 16
	name := func(h *Host) string {
		if h == nil {
			return ""
		}
		return h.Name
	}
	cases := []struct {
		what  string
		j     Job
		need  Need
		sts   map[string]Status
		taken map[string][2]float64
		host  string
		says  string
	}{
		{"the computer with idle cores gets the job", j, anyNeed,
			map[string]Status{"homebase": status(16, 100, 0, 0), "ops": full, "ops-burst": status(8, 5, 0, 0)}, nil, "ops-burst", ""},
		{"the one with the most idle cores, when several have room", j, anyNeed,
			map[string]Status{"homebase": status(16, 100, 0, 0), "ops": status(16, 40, 0, 0), "ops-burst": status(8, 5, 0, 0)}, nil, "ops", ""},
		{"nobody has room: it stays, and says what keeps each", j, anyNeed, map[string]Status{"ops": full}, nil, "", "idle cores"},
		{"a computer with a line of its own is not taken", j, anyNeed, map[string]Status{"ops": status(16, 10, 0, 3)}, nil, "",
			"3 jobs already wait there for room"},
		{"a job that only waits for its own checkout there keeps nobody out", j, anyNeed,
			map[string]Status{"ops": func() Status { s := idle(); s["waiting"], s["waiting_for_room"] = 1.0, 0.0; return s }()}, nil, "ops", ""},
		{"a macOS job goes to no Linux computer, and says so", j, Need{Names: []string{"macos", "xcode"}, OS: "macos", Why: "uses xcodebuild"},
			map[string]Status{"ops": idle(), "ops-burst": idle()}, nil, "", "needs macos, xcode (uses xcodebuild)"},
		{"a job that books more than is idle does not go", Job{Cores: 4, RAMGB: 1.5}, anyNeed, map[string]Status{"ops": status(16, 90, 0, 0)}, nil, "", ""},
		{"a computer that lacked the command is not asked again for that job", Job{Cores: 0.5, RAMGB: 1.5, Refused: []string{"ops-burst"}}, anyNeed,
			map[string]Status{"ops": full, "ops-burst": idle()}, nil, "", ""},
		{"what was just sent counts against a computer", j, anyNeed, map[string]Status{"ops": full, "ops-burst": status(8, 5, 0, 0)},
			map[string][2]float64{"ops-burst": {7.8, 0}}, "", ""},
	}
	for _, c := range cases {
		h, why := Choose(c.j, c.need, hs, c.sts, c.taken)
		if name(h) != c.host || !strings.Contains(why, c.says) {
			t.Errorf("%s: got %q, %s", c.what, name(h), why)
		}
	}
	if _, why := Choose(j, anyNeed, hs, map[string]Status{"ops": full}, nil); !strings.Contains(why, "ops:") {
		t.Errorf("each computer is named: %s", why)
	}
}

func TestRoute(t *testing.T) {
	was := onOps
	onOps = func() bool { return true }
	defer func() { onOps = was }()
	hs := []Host{{Name: "homebase", OS: "macos"}, {Name: "ops-burst", OS: "linux"}}
	_, why := Choose(Job{Cores: 0.5, RAMGB: 1}, Need{OS: "any"}, hs, map[string]Status{}, nil)
	if !strings.Contains(why, "homebase: no route from here") || strings.Contains(why, "homebase: unreachable") {
		t.Errorf("ops says 'no route from here' for homebase, not 'unreachable': %s", why)
	}
	if !strings.Contains(why, "ops-burst: unreachable") {
		t.Errorf("and a burst machine that is down is 'unreachable': %s", why)
	}
}

// TestCloudLogin: from outside Google's network ssh signs in as gcloud does, and a computer that gives no status says why.
func TestCloudLogin(t *testing.T) {
	dir := t.TempDir()
	bin := filepath.Join(dir, "bin")
	_ = os.MkdirAll(bin, 0o755)
	tool := func(name, text string) {
		_ = os.WriteFile(filepath.Join(bin, name), []byte("#!/bin/bash\n"+text+"\n"), 0o755)
	}
	log := filepath.Join(dir, "gcloud.log")
	tool("gcloud", `echo "$*" >> `+log+`; echo cloud_user`)
	tool("ssh", `printf "%s\n" "$@" > `+dir+`/ssh.args; cat `+dir+`/err >&2; cat `+dir+`/out; exit $(cat `+dir+`/code)`)
	t.Setenv("PATH", bin+":"+os.Getenv("PATH"))
	t.Setenv("HOME", dir)
	answer := func(code, out, err string) {
		for n, text := range map[string]string{"code": code, "out": out, "err": err} {
			_ = os.WriteFile(filepath.Join(dir, n), []byte(text), 0o644)
		}
	}
	was := fromOutside
	fromOutside = func(h Host) bool { return h.Cloud }
	defer func() { fromOutside = was }()
	p := Place{Cache: filepath.Join(dir, "hosts.json"), Lock: filepath.Join(dir, "hosts.lock"), Login: filepath.Join(dir, "login.json")}
	ops := Host{Name: "ops", OS: "linux", Cloud: true}
	b, _ := json.Marshal(idle())
	answer("0", string(b), "")
	if st := p.probe(ops); st.f("cpus", 0) != 16 {
		t.Errorf("the cloud computer's status is read: %v", st)
	}
	raw, _ := os.ReadFile(filepath.Join(dir, "ssh.args"))
	args := strings.Split(strings.TrimSpace(string(raw)), "\n")
	at := func(flag string) string {
		for i, a := range args {
			if a == flag && i+1 < len(args) {
				return args[i+1]
			}
		}
		return ""
	}
	joined := strings.Join(args, "\n")
	if at("-l") != "cloud_user" || !strings.HasSuffix(at("-i"), "/.ssh/google_compute_engine") || !strings.Contains(joined, "IdentitiesOnly=yes") {
		t.Errorf("ssh uses gcloud's user and key, and no other key: %v", args)
	}
	if !strings.Contains(strings.Join(p.rsyncOpts(ops), " "), "-l cloud_user") {
		t.Errorf("rsync goes the same way: %v", p.rsyncOpts(ops))
	}
	if l, _ := os.ReadFile(log); strings.Count(string(l), "\n") != 1 {
		t.Errorf("gcloud is asked for the user once: %s", l)
	}
	if !strings.Contains(joined, "ConnectTimeout=30") || TunnelSec < 20 {
		t.Errorf("the tunnel gets the time gcloud needs to open it: %v", args)
	}
	if plain := strings.Join(p.rsh(Host{Name: "homebase", OS: "macos"}), " "); strings.Contains(plain, "google_compute_engine") || strings.Contains(plain, " -l ") {
		t.Errorf("a computer outside the cloud gets no cloud login: %s", plain)
	}
	closed := "Connection closed by UNKNOWN port 65535\n"
	for _, c := range []struct{ err, want string }{
		{"me@ops: Permission denied (publickey).\n" + closed, "login refused"},
		{"ERROR: Error while connecting [4047: 'Failed to lookup instance'].\n" + closed, "switched off"},
		{closed, strings.TrimSpace(closed)}, {"", "no answer (exit 255)"}} {
		answer("255", "", c.err)
		st := p.probe(ops)
		if h, why := Choose(Job{Cores: 0.5, RAMGB: 1}, Need{}, []Host{ops}, map[string]Status{"ops": st}, nil); h != nil || why != "stays here: ops: "+c.want {
			t.Errorf("a job says 'ops: %s': %s", c.want, why)
		}
		if _, err := os.Stat(p.Login); c.want == "login refused" && err == nil {
			t.Errorf("a refused login is asked of gcloud again")
		}
	}
	answer("0", "not json", "")
	if st := p.probe(ops); st.Err() == "" || !strings.Contains(st.Err(), "gave no status") {
		t.Errorf("an answer that is no status is said as such: %v", st)
	}
	answer("255", "", "Permission denied")
	p.Survey([]Host{ops}, 1000)
	answer("0", string(b), "")
	if st := p.Survey([]Host{ops}, 1060)["ops"]; st.Err() != "login refused" {
		t.Errorf("the reason stays while the computer is left alone: %v", st)
	}
	if st := p.Survey([]Host{ops}, 1000+DownSec+1)["ops"]; st.f("cpus", 0) != 16 {
		t.Errorf("and goes once it answers: %v", st)
	}
	var asked []Status
	wasProbe := probe
	probe = func(Place, Host) Status {
		asked = append(asked, p.Survey([]Host{ops}, 2000)["ops"]) // another job looks while this one still asks: it must not wait for the lock
		return status(8, 10, 0, 0)
	}
	defer func() { probe = wasProbe }()
	if st := p.Survey([]Host{ops}, 2000)["ops"]; st.f("cpus", 0) != 8 || len(asked) != 1 || asked[0].f("cpus", 0) != 16 {
		t.Errorf("while one job asks a computer, others use its last answer and do not ask too: %v %v", st, asked)
	}
}

func TestTimingsReadTheQueuesOwnNames(t *testing.T) {
	t.Setenv("PLACE_AFTER", "99")
	if PlaceAfterSec() != 10 {
		t.Fatalf("a bare PLACE_AFTER was read: %v", PlaceAfterSec())
	}
	t.Setenv("SIMQ_PLACE_AFTER", "3")
	if PlaceAfterSec() != 3 {
		t.Fatalf("SIMQ_PLACE_AFTER: %v", PlaceAfterSec())
	}
	t.Setenv("STILE_PLACE_AFTER", "1")
	if PlaceAfterSec() != 1 {
		t.Fatalf("STILE_PLACE_AFTER: %v", PlaceAfterSec())
	}
}
