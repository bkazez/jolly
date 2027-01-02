package client

import (
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"time"
)

var relRe = regexp.MustCompile(`^(?:in\s+|\+)\s*(?:(\d+)\s*d)?\s*(?:(\d+)\s*h)?\s*(?:(\d+)\s*m)?\s*(?:(\d+)\s*s)?$`)
var isoRe = regexp.MustCompile(`^\d{4}-\d{2}-\d{2}[T\s]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|z|[+-]\d{2}:?\d{2})?$`)

// ParseDeadline is a deadline spec as canonical UTC ISO-8601. Offsets and ISO timestamps are read here; wall-clock words
// with a time zone ("10pm CET") are asked of lib/deadlines.py, which board shares, until that is ported too.
func ParseDeadline(spec string) (string, error) {
	raw := strings.TrimSpace(spec)
	if raw == "" {
		return "", nil
	}
	if m := relRe.FindStringSubmatch(raw); m != nil && (m[1] != "" || m[2] != "" || m[3] != "" || m[4] != "") {
		n := func(s string) int { v, _ := strconv.Atoi(s); return v }
		d := time.Duration(n(m[1]))*24*time.Hour + time.Duration(n(m[2]))*time.Hour + time.Duration(n(m[3]))*time.Minute + time.Duration(n(m[4]))*time.Second
		return time.Now().UTC().Add(d).Format("2006-01-02T15:04:05Z"), nil
	}
	if isoRe.MatchString(raw) {
		c := strings.Replace(strings.Replace(raw, " ", "T", 1), "z", "Z", 1)
		for _, l := range []string{"2006-01-02T15:04:05Z07:00", "2006-01-02T15:04Z07:00", "2006-01-02T15:04:05.999999999Z07:00"} {
			if t, err := time.Parse(l, c); err == nil {
				return t.UTC().Format("2006-01-02T15:04:05Z"), nil
			}
		}
		for _, l := range []string{"2006-01-02T15:04:05", "2006-01-02T15:04"} {
			if t, err := time.ParseInLocation(l, c, time.Local); err == nil {
				return t.UTC().Format("2006-01-02T15:04:05Z"), nil
			}
		}
	}
	exe, _ := os.Executable()
	lib := filepath.Join(filepath.Dir(filepath.Dir(exe)), "lib")
	if _, err := os.Stat(filepath.Join(lib, "deadlines.py")); err != nil {
		if wd, e := os.Getwd(); e == nil {
			lib = filepath.Join(wd, "lib")
		}
	}
	out, err := exec.Command("python3", "-c", "import sys; sys.path.insert(0, sys.argv[1]); import deadlines; print(deadlines.parse_deadline(sys.argv[2]))", lib, spec).Output()
	if err != nil {
		return "", fmt.Errorf("cannot parse deadline: %q (examples: '2026-12-26T21:00Z', '10pm Europe/Berlin', '22:00 CET', '+90m')", spec)
	}
	return strings.TrimSpace(string(out)), nil
}

// FormatDue is "due in 2h" or "OVERDUE 5m" for a stored deadline.
func FormatDue(iso string) string {
	t, err := time.Parse(time.RFC3339, iso)
	if err != nil {
		return ""
	}
	sec := time.Until(t).Seconds()
	abs := sec
	if abs < 0 {
		abs = -abs
	}
	var dur string
	switch {
	case abs >= 86400:
		dur = fmt.Sprintf("%dd%dh", int(abs/86400), int(abs)%86400/3600)
	case abs >= 3600:
		dur = fmt.Sprintf("%dh%02dm", int(abs/3600), int(abs)%3600/60)
	default:
		dur = fmt.Sprintf("%dm", int(abs/60))
	}
	if sec <= 0 {
		return "OVERDUE " + dur
	}
	return "due in " + dur
}
