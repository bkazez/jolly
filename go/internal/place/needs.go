// Package place is where a job runs. A job that waits here may run on another computer that has room now: its working
// tree is copied over, the command runs under that computer's own queue (so what it books is booked there), and its
// files, output and exit code come back. The computer a job is typed on stays the one that decides, so no server is
// needed and nothing listens.
//
// What a job needs, not where it goes: Needs says "macos" (and why) or "any". Hosts are the other computers that may take
// work; a host is asked `status --json` (at most every ProbeSec, shared by every job waiting here) and is taken only when
// it has idle cores, booked room and no line of its own.
package place

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"time"

	"jolly/internal/machine"
	"jolly/internal/types"
)

// Need is what a job needs, as its record keeps it.
type Need struct {
	Names  []string `json:"names"`
	OS     string   `json:"os"`
	Why    string   `json:"why"`
	Stay   string   `json:"stay"`   // why it may not leave at all, or ""
	Stated bool     `json:"stated"` // somebody said so; false is a guess from its words
}

// NeedNames is what a job may ask for by name, and what each computer offers. The one table: a job goes only to a
// computer that offers all it needs, and a name not here is refused. A job that names none may run on any computer.
var NeedNames = []struct{ Name, What string }{
	{"macos", "a Mac: its tools, folders and session audio"},
	{"xcode", "Xcode and the Swift toolchain"},
	{"simulator", "the iOS simulators"},
	{"metal", "a Metal GPU"},
	{"coreaudio", "CoreAudio devices"},
	{"au", "Audio Unit plug-ins"},
	{"linux", "Linux"},
}

var MacOffers = []string{"macos", "xcode", "simulator", "metal", "coreaudio", "au"}

func isNeed(n string) bool {
	for _, k := range NeedNames {
		if k.Name == n {
			return true
		}
	}
	return false
}

// KnownNeeds is the names in text (comma-separated), or an error that lists what is known.
func KnownNeeds(text string) ([]string, error) {
	var names, bad []string
	for _, n := range strings.Split(text, ",") {
		if n = strings.ToLower(strings.TrimSpace(n)); n == "" {
			continue
		}
		names = append(names, n)
		if !isNeed(n) {
			bad = append(bad, n)
		}
	}
	if len(bad) > 0 || len(names) == 0 {
		what := strings.Join(bad, ", ")
		if what == "" {
			what = fmt.Sprintf("'%s'", text)
		}
		var known []string
		for _, k := range NeedNames {
			known = append(known, fmt.Sprintf("%s (%s)", k.Name, k.What))
		}
		return nil, errors.New("no such need " + what + "; known: " + strings.Join(known, ", "))
	}
	return sortedSet(names), nil
}

func sortedSet(xs []string) []string {
	seen := map[string]bool{}
	var out []string
	for _, x := range xs {
		if !seen[x] {
			seen[x] = true
			out = append(out, x)
		}
	}
	sort.Strings(out)
	return out
}

// What only a Mac has: the tools, the folders and the plug-ins. Read in the command and in the script it runs.
var macWords = regexp.MustCompile(`(?i)\b(xcodebuild|xcrun|simctl|swiftc|osascript|afplay|sips|hdiutil|launchctl|codesign|plutil|pmset|diskutil|auval|xctest|` +
	`TestFlight|CoreAudio|AudioUnit|install-app|iphonesimulator)\b|\bswift\s+(build|test|run|package)\b|Music/Recordings|` +
	`/Users/|From Agents|\.app/Contents|Continuo\.app`)

var wordNeeds = []struct {
	re   *regexp.Regexp
	name string
}{ // what in a command says which of the names it needs
	{regexp.MustCompile(`(?i)\b(xcodebuild|xcrun|swiftc|xctest|TestFlight|install-app)\b|\bswift\s+(build|test|run|package)\b`), "xcode"},
	{regexp.MustCompile(`(?i)\b(simctl|iphonesimulator)\b`), "simulator"},
	{regexp.MustCompile(`(?i)\bauval\b|\bAudioUnit\b|\bAU:`), "au"},
	{regexp.MustCompile(`(?i)\bCoreAudio\b`), "coreaudio"},
	{regexp.MustCompile(`(?i)--device\s+mps|\bMetal\b|\bMPS\b`), "metal"},
}

var macRepo = regexp.MustCompile(`(?i)(?:^|/)(?:arc-ios|[^/]+-ios|wavelength|facing|legato|arc-build)(?:-|/|$)`)

// Secret is a path whose file never leaves this computer.
var Secret = regexp.MustCompile(`(?i)(^|/)(\.env(\..*)?|.*\.(pem|key|p12|p8|mobileprovision|keychain)|id_(rsa|ed25519|ecdsa)(\.pub)?|` +
	`credentials(\..*)?|.*secret.*|\.netrc|\.npmrc|\.pypirc|\.ssh|\.aws)$`)

var SecretGlobs = []string{".env", ".env.*", "*.pem", "*.key", "*.p12", "*.p8", "*.mobileprovision", "id_rsa*", "id_ed25519*", "credentials*",
	"*secret*", ".netrc", ".npmrc", ".pypirc", ".ssh", ".aws", ".git"}

var guarded = []string{"secrets", "infra", "billing", "credentials", "nessie"}

// guardedRepos are the repos whose secrets stay where they are: the list agents keep prompts for, and the few that always were.
func guardedRepos() []string {
	names := append([]string{}, guarded...)
	path := os.Getenv("JOLLY_GUARDED_REPOS_FILE")
	if path == "" {
		dir := os.Getenv("JOLLY_CONFIG_DIR")
		if dir == "" {
			home, _ := os.UserHomeDir()
			dir = filepath.Join(home, ".config/jolly")
		}
		path = filepath.Join(dir, "guarded-repos")
	}
	if b, err := os.ReadFile(expand(path)); err == nil {
		for _, ln := range strings.Split(string(b), "\n") {
			if ln = strings.TrimSpace(ln); ln != "" && !strings.HasPrefix(ln, "#") {
				names = append(names, ln[strings.LastIndex(ln, "/")+1:])
			}
		}
	}
	return names
}

func expand(p string) string {
	if strings.HasPrefix(p, "~/") {
		home, _ := os.UserHomeDir()
		return filepath.Join(home, p[2:])
	}
	return p
}

func isGuarded(name string) bool {
	for _, g := range guardedRepos() {
		if name == g || strings.HasPrefix(name, g+"-") {
			return true
		}
	}
	return false
}

// Toplevel is the git checkout cwd is in, or "".
func Toplevel(cwd string) string {
	return strings.TrimSpace(machine.Output(5*time.Second, "git", "-C", cwd, "rev-parse", "--show-toplevel"))
}

func head(path string) string {
	f, err := os.Open(path)
	if err != nil {
		return ""
	}
	defer f.Close()
	b := make([]byte, 256*1024)
	n, _ := f.Read(b)
	return strings.ToValidUTF8(string(b[:n]), "�")
}

var markRe = regexp.MustCompile(`^\s*#\s*(?:` + types.Name + `|` + types.Before + `):\s*(?:needs\s+)?([\w,\s-]+?)\s*$`)

// marker is what a script says of itself with a line `# stile: needs NAME,...` (or `macos`, `portable`): the names, with
// ok false when it says nothing.
func marker(text string) (names []string, ok bool) {
	lines := strings.Split(text, "\n")
	if len(lines) > 100 {
		lines = lines[:100]
	}
	for _, line := range lines {
		m := markRe.FindStringSubmatch(strings.TrimSuffix(line, "\r"))
		if m == nil {
			continue
		}
		first := strings.TrimSpace(strings.Split(m[1], ",")[0])
		if !isNeed(first) && first != "portable" {
			continue
		}
		if strings.TrimSpace(m[1]) == "portable" {
			return []string{}, true
		}
		names, err := KnownNeeds(m[1])
		if err != nil {
			return nil, false
		}
		return names, true
	}
	return nil, false
}

var toolNeeds = map[string]string{"xcodebuild": "xcode", "xcrun": "xcode", "swiftc": "xcode", "xctest": "xcode", "auval": "au", "osascript": "macos",
	"afplay": "macos", "sips": "macos", "hdiutil": "macos", "launchctl": "macos", "codesign": "macos", "plutil": "macos",
	"pmset": "macos", "diskutil": "macos", "install-app": "xcode"}
var leading = map[string]bool{"sudo": true, "env": true, "exec": true, "time": true, "nice": true, "command": true, "then": true, "do": true,
	"else": true, "if": true, "!": true, "{": true, "(": true}

var (
	shebangSh = regexp.MustCompile(`^#!.*\b(ba|z|da)?sh\b`)
	hereDoc   = regexp.MustCompile(`<<-?\s*['"]?(\w+)['"]?`)
	quoted    = regexp.MustCompile(`'[^']*'|"[^"]*"`)
	segments  = regexp.MustCompile("(;|&&|\\|\\||\\||\\$\\(|`|\n)")
	assign    = regexp.MustCompile(`^\w+=`)
)

// executedTools is {need: tool} for the Mac tools a shell script runs: a tool is run only where a command starts (after
// ; && || | or $( ), never where a test mentions it in a string, a comment, a heredoc or an argument. Other languages
// say what they need themselves.
func executedTools(script string) map[string]string {
	found := map[string]string{}
	if !shebangSh.MatchString(script) {
		return found
	}
	hereEnd := ""
	for _, line := range strings.Split(script, "\n") {
		if hereEnd != "" {
			if strings.TrimSpace(line) == hereEnd {
				hereEnd = ""
			}
			continue
		}
		if m := hereDoc.FindStringSubmatch(line); m != nil {
			hereEnd = m[1]
		}
		code := quoted.ReplaceAllString(strings.SplitN(line, " #", 2)[0], "''")
		for _, seg := range segments.Split(code, -1) {
			var words []string
			for _, w := range strings.Fields(seg) {
				if !leading[w] && !assign.MatchString(w) {
					words = append(words, w)
				}
			}
			if len(words) == 0 {
				continue
			}
			tool := filepath.Base(words[0])
			if need, ok := toolNeeds[tool]; ok {
				found[need] = tool
				if tool == "xcrun" {
					for _, w := range words {
						if w == "simctl" {
							found["simulator"] = "simctl"
						}
					}
				}
			}
		}
	}
	return found
}

// Needs is what a job needs. The default is what the job is: a Mac tool, a Mac folder or a GPU flag name their needs; a
// script says so (`# stile: needs au`) or the caller does (asked). A job that needs nothing named may run anywhere.
func Needs(argv []string, cwd string, asked []string, calm bool, programPath string) Need {
	text := strings.Join(argv, " ")
	script := ""
	if programPath != "" {
		script = head(programPath)
	}
	mark, marked := marker(script)
	names := map[string]bool{}
	why := ""
	switch {
	case len(asked) > 0:
		for _, n := range asked {
			names[n] = true
		}
		why = "asked for " + strings.Join(asked, ", ")
	case len(mark) > 0:
		for _, n := range mark {
			names[n] = true
		}
		why = "the script says it needs " + strings.Join(mark, ", ")
	default:
		for _, w := range wordNeeds { // the command line is what is executed: its words count
			if m := w.re.FindString(text); m != "" {
				names[w.name] = true
				if why == "" {
					why = "uses " + strings.TrimSpace(m)
				}
			}
		}
		if len(names) == 0 {
			if m := macWords.FindString(text); m != "" {
				names["macos"] = true
				why = "uses " + strings.TrimSpace(m)
			}
		}
		if !(marked && len(mark) == 0) { // a script counts only for the tools it runs
			tools := executedTools(script)
			var order []string
			for n := range tools {
				order = append(order, n)
			}
			sort.Strings(order)
			for _, n := range order {
				names[n] = true
				if why == "" {
					why = "runs " + tools[n]
				}
			}
		}
	}
	if calm {
		names, why = map[string]bool{"macos": true}, "a recording runs alone on the machine it is typed on"
	}
	for _, n := range MacOffers {
		if names[n] {
			names["macos"] = true
		}
	}
	var list []string
	for n := range names {
		list = append(list, n)
	}
	sort.Strings(list)
	if list == nil {
		list = []string{}
	}
	r := Need{Names: list, OS: "any", Why: why, Stated: len(asked) > 0 || marked}
	if len(list) > 0 {
		r.OS = "macos"
	}
	top := ""
	if cwd != "" {
		top = Toplevel(cwd)
	}
	switch {
	case top == "":
		r.Stay = "not in a git checkout, nothing to copy"
	case isGuarded(filepath.Base(top)):
		r.Stay = filepath.Base(top) + " is a guarded repo: its secrets stay where they are"
	case len(list) == 0 && macRepo.MatchString(top+"/"):
		r.Names, r.OS, r.Why = []string{"macos"}, "macos", filepath.Base(top)+" is a macOS project"
	}
	return r
}
