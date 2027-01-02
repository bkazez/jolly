// The queue: one static program that is the command people type and the leader that decides.
package main

import (
	"fmt"
	"os"

	"jolly/internal/client"
	"jolly/internal/lead"
	"jolly/internal/store"
	"jolly/internal/types"
)

func main() {
	args := os.Args[1:]
	d := store.Default()
	d.Make()
	if len(args) == 0 {
		fmt.Fprintf(os.Stderr, "usage: %s run|hold|ls|status|log|priority|due|reorder|rm|reap|calm|lead\n", types.Name)
		os.Exit(2)
	}
	cmd, rest := args[0], args[1:]
	switch cmd {
	case "run":
		client.Run(d, rest)
	case "hold":
		client.Hold(d, rest)
	case "ls":
		client.Ls(d, rest)
	case "status":
		client.Status(d, rest)
	case "rm":
		client.Rm(d, rest)
	case "priority":
		client.Priority(d, rest)
	case "due":
		client.Due(d, rest)
	case "reorder":
		client.Reorder(d, rest)
	case "log":
		client.Log(d, rest)
	case "calm":
		client.Calm(rest)
	case "reap":
		client.Reap(d)
	case "lead":
		lead.Main(d, rest)
	case "-h", "--help", "help":
		fmt.Println("see bin/simq --help")
	default:
		fmt.Fprintf(os.Stderr, "%s: no command %s\n", types.Name, cmd)
		os.Exit(2)
	}
}
