package machine

import (
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"syscall"
	"testing"
)

func record(t *testing.T) *[]int {
	var sent []int
	old := Kill
	Kill = func(pid int, sig syscall.Signal) error { sent = append(sent, pid); return nil }
	t.Cleanup(func() { Kill = old })
	return &sent
}

func TestSignalRefusesNumbersThatMeanMany(t *testing.T) {
	sent := record(t)
	for _, p := range []int{0, -1, -42, 1, os.Getpid()} {
		if Signal(p, syscall.SIGTERM) == nil {
			t.Errorf("Signal(%d) was allowed", p)
		}
	}
	for _, g := range []int{0, -1, 1, syscall.Getpgrp()} {
		if SignalGroup(g, syscall.SIGTERM) == nil {
			t.Errorf("SignalGroup(%d) was allowed", g)
		}
	}
	if len(*sent) != 0 {
		t.Fatalf("reached kill(2) with %v", *sent)
	}
	if Signal(4242, syscall.SIGTERM) != nil || SignalGroup(4242, syscall.SIGTERM) != nil {
		t.Fatal("a real pid was refused")
	}
	if want := []int{4242, -4242}; len(*sent) != 2 || (*sent)[0] != want[0] || (*sent)[1] != want[1] {
		t.Fatalf("sent %v, want %v", *sent, want)
	}
}

func TestFamilyOfNoPidIsEmpty(t *testing.T) {
	tab := Table{1: {PGID: 1}, 2: {PPID: 0, PGID: 0}, 30: {PPID: 2, PGID: 0}, 40: {PPID: 1, PGID: 40}}
	for _, root := range []int{0, -1, 1} {
		if f := Family(root, 0, tab); len(f) != 0 {
			t.Errorf("Family(%d) = %v", root, f)
		}
	}
}

// No code outside Signal and SignalGroup may call kill(2) itself: that is how a missing pid once became kill(-1).
func TestOnlyTheGuardCallsKill(t *testing.T) {
	_, here, _, _ := runtime.Caller(0)
	root := filepath.Join(filepath.Dir(here), "..", "..")
	out, _ := exec.Command("grep", "-rln", "--include=*.go", `syscall\.Kill\|unix\.Kill`, root).Output()
	for _, f := range strings.Fields(string(out)) {
		if base := filepath.Base(f); base != "machine.go" && !strings.HasSuffix(base, "_test.go") {
			t.Errorf("%s calls kill(2) directly; use machine.Signal or machine.SignalGroup", f)
		}
	}
}
