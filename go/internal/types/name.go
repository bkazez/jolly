// Package types holds what the queue and the board's server share.
package types

import (
	"os"
	"strings"
)

// Name is the command's name, the start of its environment variables and the name of its folders.
const Name = "stile"

// Before is the name the queue had in Python. Its variables are still read, and its folders moved here, while jobs it
// started, and worktrees from before the change, are about.
const Before = "simq"

var prefix, beforePrefix = strings.ToUpper(Name) + "_", strings.ToUpper(Before) + "_"

// Var is the environment variable KEY is read from and handed on as: STILE_KEY.
func Var(key string) string { return prefix + key }

// Vars are the names a job is handed KEY under: STILE_KEY, and SIMQ_KEY for the scripts that test it to know they
// run inside the queue already, and would otherwise queue again behind themselves.
func Vars(key string) []string { return []string{prefix + key, beforePrefix + key} }

// LookupEnv is STILE_KEY, or else SIMQ_KEY.
func LookupEnv(key string) (string, bool) {
	if v, ok := os.LookupEnv(prefix + key); ok {
		return v, true
	}
	return os.LookupEnv(beforePrefix + key)
}

// Getenv is STILE_KEY, or else SIMQ_KEY; "" when neither is set.
func Getenv(key string) string {
	v, _ := LookupEnv(key)
	return v
}

// Switch is STILE (or SIMQ): "off" runs every command at once.
func Switch() string {
	if v, ok := os.LookupEnv(strings.ToUpper(Name)); ok {
		return v
	}
	return os.Getenv(strings.ToUpper(Before))
}

// Ours: an environment variable of the queue's, under either name.
func Ours(k string) bool { return strings.HasPrefix(k, prefix) || strings.HasPrefix(k, beforePrefix) }

// Marker is the start of the comment a script describes itself to the queue with: "# stile: portable".
func Marker(line string) (string, bool) {
	s := strings.TrimSpace(line)
	if !strings.HasPrefix(s, "#") {
		return "", false
	}
	s = strings.TrimSpace(s[1:])
	for _, n := range []string{Name, Before} {
		if rest, ok := strings.CutPrefix(s, n+":"); ok {
			return strings.TrimSpace(rest), true
		}
	}
	return "", false
}
