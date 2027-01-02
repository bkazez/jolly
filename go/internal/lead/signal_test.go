package lead

import (
	"os"
	"syscall"
	"testing"

	"jolly/internal/machine"
)

func TestSignalAllRefusesZeroMinusOneAndSelf(t *testing.T) {
	var sent []int
	old := machine.Kill
	machine.Kill = func(pid int, sig syscall.Signal) error { sent = append(sent, pid); return nil }
	defer func() { machine.Kill = old }()
	SignalAll([]int{0, -1, 1, os.Getpid(), 4242}, syscall.SIGTERM)
	if len(sent) != 1 || sent[0] != 4242 {
		t.Fatalf("sent %v, want only 4242", sent)
	}
}
