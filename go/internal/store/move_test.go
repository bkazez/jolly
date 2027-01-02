package store

import (
	"os"
	"path/filepath"
	"testing"
)

func TestMoveInSwapsTheOldFolderForALink(t *testing.T) {
	parent := t.TempDir()
	old := filepath.Join(parent, "simq")
	if err := os.MkdirAll(filepath.Join(old, "jobs"), 0o755); err != nil {
		t.Fatal(err)
	}
	held, err := os.Create(filepath.Join(old, "jobs", "7.json")) // a job of the old queue, open while the move is made
	if err != nil {
		t.Fatal(err)
	}
	dir := MoveIn(parent)
	if st, err := os.Lstat(dir); err != nil || !st.IsDir() {
		t.Fatalf("%s is not a folder: %v", dir, err)
	}
	if to, err := os.Readlink(old); err != nil || to != "stile" {
		t.Fatalf("simq is not a link to stile: %q %v", to, err)
	}
	if _, err := held.WriteString("{}"); err != nil {
		t.Fatal(err)
	}
	held.Close()
	if b, err := os.ReadFile(filepath.Join(old, "jobs", "7.json")); err != nil || string(b) != "{}" {
		t.Fatalf("the old path does not reach the job: %q %v", b, err)
	}
	if again := MoveIn(parent); again != dir {
		t.Fatalf("a second move gave %s", again)
	}
}

func TestMoveInWithoutAnOldQueueMakesNothing(t *testing.T) {
	parent := t.TempDir()
	MoveIn(parent)
	if ents, _ := os.ReadDir(parent); len(ents) != 0 {
		t.Fatalf("made %v", ents)
	}
}

func TestMoveInReplacesALinkLeftByAnInterruptedMove(t *testing.T) {
	parent := t.TempDir()
	old := filepath.Join(parent, "simq")
	if err := os.Mkdir(old, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink("stile", filepath.Join(parent, "stile")); err != nil {
		t.Fatal(err)
	}
	if st, err := os.Lstat(MoveIn(parent)); err != nil || !st.IsDir() {
		t.Fatalf("not moved: %v", err)
	}
}
