package qlog

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestOneWriteLargerThanTheBoundKeepsTheTail(t *testing.T) {
	t.Setenv("STILE_LOG_MAX_BYTES", "8192")
	path := filepath.Join(t.TempDir(), "1.log")
	w := Open(path)
	var b strings.Builder
	for i := 0; i < 600; i++ {
		b.WriteString(strings.Repeat("x", 40) + "-line-" + string(rune('a'+i%26)) + "\n")
	}
	b.WriteString("the last line\n")
	_, _ = w.Write([]byte(b.String()))
	_, _ = w.Write([]byte("and one more\n"))
	w.Close()
	got, _ := os.ReadFile(path)
	if len(got) > 8192 {
		t.Fatalf("log is %d bytes, past its bound of 8192", len(got))
	}
	if !strings.HasSuffix(string(got), "the last line\nand one more\n") {
		t.Fatalf("the tail was lost: %q", string(got[len(got)-40:]))
	}
}
