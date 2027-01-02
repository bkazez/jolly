package cno

import gotest "testing"

func TestRefuseOnRedMain(t *gotest.T) {
	const red = "main is red at 9a0e64bf; bin/gate 9a0e64bf says why"
	old := RedMain
	defer func() { RedMain = old }()
	for _, c := range []struct {
		what string
		argv []string
		why  string
		want int
	}{
		{"red stops cno mix", []string{"cno", "mix", "song.cno"}, red, 4},
		{"red stops a mix inside a shell script", []string{"bash", "-c", "cd x && cno mix song.cno"}, red, 4},
		{"red stops a ride pass", []string{"cno", "auto-fader-ride", "song.cno"}, red, 4},
		{"green runs cno mix", []string{"cno", "mix", "song.cno"}, "", -1},
		{"red leaves reading alone", []string{"cno", "brief", "song.cno"}, red, -1},
		{"red leaves a dry run alone", []string{"cno", "mix", "song.cno", "--dry-run"}, red, -1},
		{"red leaves other jobs alone", []string{"bin/test"}, red, -1},
	} {
		RedMain = func() string { return c.why }
		if got := RefuseOnRedMain(c.argv); got != c.want {
			t.Errorf("%s: %d, not %d", c.what, got, c.want)
		}
	}
}
