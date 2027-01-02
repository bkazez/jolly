package place

import (
	"bytes"
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"runtime"
	"sort"
	"strings"
	"time"

	"jolly/internal/machine"
	"jolly/internal/shell"
	"jolly/internal/types"
)

const (
	MaxTreeBytes = 2 << 30
	Missing      = 199 // the command is not installed there: the job goes back in line here, for this computer only
)

// Lost: the other computer went away, or would not take the job. It goes back in line here.
type Lost struct{ Why string }

func (e Lost) Error() string { return e.Why }

// Unfit: this job cannot run on that computer (a command it lacks). It goes back in line, and not there.
type Unfit struct{ Why string }

func (e Unfit) Error() string { return e.Why }

// rsyncBin is the rsync on PATH, or Homebrew's where that is Apple's: openrsync refuses `-s`, so every copy would fail.
func rsyncBin() string {
	found, err := exec.LookPath("rsync")
	if err != nil {
		return "rsync"
	}
	if found == "/usr/bin/rsync" && runtime.GOOS == "darwin" {
		for _, dir := range []string{"/opt/homebrew/bin", "/usr/local/bin"} {
			if _, err := os.Stat(filepath.Join(dir, "rsync")); err == nil {
				return filepath.Join(dir, "rsync")
			}
		}
	}
	return found
}

// tree is the files to copy and their bytes: what git tracks and what it does not ignore, secrets left out.
func tree(top string) ([]string, int64) {
	cmd := exec.Command("git", "-C", top, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
	r := runFor(cmd, 60*time.Second)
	seen := map[string]bool{}
	for _, n := range strings.Split(string(r.out), "\x00") {
		seen[n] = true
	}
	var names []string
	for n := range seen {
		names = append(names, n)
	}
	sort.Strings(names)
	var files []string
	var size int64
	for _, name := range names {
		if name == "" || Secret.MatchString(name) {
			continue
		}
		st, err := os.Lstat(filepath.Join(top, name))
		if err != nil || !(st.Mode().IsRegular() || st.Mode()&os.ModeSymlink != 0) {
			continue
		}
		files = append(files, name)
		size += st.Size()
	}
	return files, size
}

func remoteDir(h Host, id int, repo string) string {
	base := h.Home
	if base == "" && h.Cloud {
		base = CloudHome
	}
	rel := fmt.Sprintf(".cache/%s-placed/%s/%s-%d", types.Name, repo, machine.Hostname(), id)
	if base == "" {
		return rel
	}
	return base + "/" + rel
}

func (p Place) rsyncOpts(h Host) []string {
	opts := []string{"-e", shell.Join(p.rsh(h))}
	if w := wrap(h); len(w) > 0 {
		opts = append(opts, "--rsync-path="+shell.Join(append(append([]string{}, w...), "rsync")))
	}
	return opts
}

func (p Place) remote(h Host, script string, timeout time.Duration) result {
	argv := p.RemoteArgv(h, script)
	return runFor(exec.Command(argv[0], argv[1:]...), timeout)
}

func tail(b []byte, n int) string {
	s := strings.ToValidUTF8(string(b), "�")
	if len(s) > n {
		s = s[len(s)-n:]
	}
	return s
}

// push copies files of top to dest on h.
func (p Place) push(h Host, top string, files []string, dest string) error {
	parent := dest[:max(0, strings.LastIndex(dest, "/"))]
	if parent == "" {
		parent = "."
	}
	if r := p.remote(h, "mkdir -p "+shell.Quote(parent), 60*time.Second); r.code != 0 {
		return Lost{"cannot reach it"}
	}
	args := append(append([]string{"-a", "--from0", "--files-from=-"}, p.rsyncOpts(h)...), top+"/", h.Name+":"+dest+"/")
	cmd := exec.Command(rsyncBin(), args...)
	cmd.Stdin = bytes.NewReader([]byte(strings.Join(files, "\x00") + "\x00"))
	if r := runFor(cmd, 1800*time.Second); r.code != 0 {
		return Lost{fmt.Sprintf("copy failed (%d): %s", r.code, tail(r.err, 200))}
	}
	return nil
}

// pull brings what the job wrote or changed there back into top. A newer file here stays.
func (p Place) pull(h Host, top, dest string) (int, string) {
	args := []string{"-a", "--update"}
	for _, g := range SecretGlobs {
		args = append(args, "--exclude="+g)
	}
	args = append(append(args, p.rsyncOpts(h)...), h.Name+":"+dest+"/", top+"/")
	r := runFor(exec.Command(rsyncBin(), args...), 1800*time.Second)
	return r.code, tail(r.err, 200)
}

func (p Place) tidy(h Host, dest string) { p.remote(h, "rm -rf "+shell.Quote(dest), 120*time.Second) }

// Sent is what the other computer's queue is told of a job sent to it.
type Sent struct {
	ID                            int
	Label, Priority, Kind         string
	Timeout, Cores, RAMGB, MaxRAM float64
	ReadsOnly, Offline, Stated    bool
	UID, Worker, Cwd              string
	Portable                      bool // it needs nothing named: it may run in the host's image
}

func g(x float64) string { return fmt.Sprintf("%g", x) }

// command is the shell line that runs the job there: in its copy, under that computer's queue, with nothing of this
// environment.
func command(h Host, j Sent, argv []string, rel, dest string) string {
	q, ceiling := types.Name, "${"+types.Var("CEILING_GB")+"}"
	label := j.Label
	if len(label) > 120 {
		label = label[:120]
	}
	opts := []string{"--label", fmt.Sprintf("%s (from %s #%d)", label, machine.Hostname(), j.ID), "--timeout", g(j.Timeout),
		"--priority", j.Priority, "--cores", g(j.Cores), "--ram", g(j.RAMGB)}
	env := types.Var("NO_PLACE") + "=1"
	if j.UID != "" { // so that its time in the line there, and its run, are on the same record
		sender, _ := json.Marshal(map[string]any{"uid": j.UID, "worker": j.Worker, "guest": true})
		env += " " + types.Var("FOR") + "=" + shell.Quote(string(sender))
	}
	if j.Kind == "heavy" {
		opts = append(opts, "--heavy")
	}
	if j.ReadsOnly {
		opts = append(opts, "--reads-only")
	}
	if j.MaxRAM != 0 {
		opts = append(opts, "--max-ram", g(j.MaxRAM))
	}
	prog := argv[0]
	cwd := dest
	in := "/work"
	if rel != "" && rel != "." {
		cwd, in = dest+"/"+rel, "/work/"+rel
	}
	has := fmt.Sprintf("command -v %s >/dev/null 2>&1 || exit %d", shell.Quote(prog), Missing)
	run := fmt.Sprintf("%s %s run %s -- %s", env, q, shell.Join(opts), shell.Join(argv))
	image := ""
	if j.Portable {
		image = h.Image
	}
	if image == "" {
		return fmt.Sprintf("cd %s && { %s; } && %s exec %s run %s -- %s", shell.Quote(cwd), has, env, q, shell.Join(opts), shell.Join(argv))
	}
	// In the image, with the cores the job was given, as the user who owns the copy. It may grow to the same memory
	// ceiling as outside one, which that computer's queue puts in the environment. The image's id is printed after: it is
	// what the result was made with. A computer without the image builds it, and one that cannot runs the job as it is.
	network := "bridge"
	if j.Offline {
		network = "none"
	}
	boxed := shell.Join(append([]string{"docker", "run", "--rm", "--network", network, "--cpus", g(j.Cores),
		"--memory", ceiling + "g", "--user", "$(id -u):$(id -g)",
		"-e", "HOME=/tmp", // the image knows no such user: its home would be /, closed to it
		"-v", dest + ":/work", "-w", in, image, "sh", "-c", has + `; exec "$@"`, "sh"}, argv...))
	for _, there := range []string{"$(id -u):$(id -g)", ceiling + "g"} { // worked out on that computer
		boxed = strings.ReplaceAll(boxed, "'"+there+"'", there)
	}
	boxed += `; c=$?; [ $c -ne 137 ] || echo "` + q + `: killed in the image; its memory limit there is ` + ceiling + ` GB ` +
		`(--max-ram sets it)" >&2; exit $c`
	boxed = fmt.Sprintf("%s %s run %s -- sh -c %s", env, q, shell.Join(opts), shell.Quote(boxed))
	qi := shell.Quote(image)
	build := fmt.Sprintf(`docker image inspect %s >/dev/null 2>&1 || { echo '%s: building image %s there' >&2; `+
		`printf %%s %s | docker build -q -t %s - >/dev/null 2>&1; }; `, qi, q, image, shell.Quote(Dockerfile), qi)
	return fmt.Sprintf(`cd %s && %sif docker image inspect %s >/dev/null 2>&1; then %s; c=$?; `+
		`echo "%s: ran in image %s $(docker image inspect --format '{{.Id}}' %s)" >&2; exit $c; `+
		`else echo '%s: no image %s there, ran as it is' >&2; %s; %s; fi`,
		shell.Quote(cwd), build, qi, boxed, q, image, qi, q, image, has, strings.Replace(run, q+" run", "exec "+q+" run", 1))
}

var ranIn = regexp.MustCompile(`(?m)^\S+: ran in image (\S+) (sha256:[0-9a-f]+)`)

// ImageOf is {image, image_id} of the image a job's output says it ran in, or nothing: what its result was made with.
func ImageOf(output string) map[string]any {
	found := ranIn.FindAllStringSubmatch(output, -1)
	if len(found) == 0 {
		return map[string]any{}
	}
	last := found[len(found)-1]
	return map[string]any{"image": last[1], "image_id": last[2]}
}

// Spawn starts the ssh that runs the job there: its exit code once it and its output are done.
type Spawn func(argv []string) (wait func() int, err error)

// Execute runs the job on h and brings its files back: the command's exit code. The error is Lost or Unfit.
func (p Place) Execute(h Host, j Sent, argv []string, spawn Spawn, say func(string)) (int, error) {
	top := Toplevel(j.Cwd)
	files, size := tree(top)
	if size > MaxTreeBytes {
		return 0, Unfit{fmt.Sprintf("its tree is %.1f GB", float64(size)/(1<<30))}
	}
	dest := remoteDir(h, j.ID, filepath.Base(top))
	rel, _ := filepath.Rel(top, j.Cwd)
	if err := p.push(h, top, files, dest); err != nil {
		return 0, err
	}
	kept := false
	defer func() {
		if !kept {
			p.tidy(h, dest)
		}
	}()
	wait, err := spawn(p.RemoteArgv(h, command(h, j, argv, rel, dest)))
	if err != nil {
		return 0, Lost{err.Error()}
	}
	code := wait()
	switch {
	case code == 255:
		return 0, Lost{"the connection dropped"}
	case code == Missing:
		return 0, Unfit{argv[0] + " is not installed there"}
	case code != 0 && !j.Stated: // it may have missed a tool nobody named: only a failure here is the job's own
		return 0, Unfit{fmt.Sprintf("exit %d there, and it does not say what it needs; `# %s: portable` in the script makes that final", code, types.Name)}
	}
	if !j.ReadsOnly {
		if rc, why := p.pull(h, top, dest); rc != 0 { // it ran: running it again here would be worse than leaving its files there
			kept = true
			say(fmt.Sprintf("its files did not come back (%d: %s); they are in %s:%s", rc, why, h.Name, dest))
		}
	}
	return code, nil
}
