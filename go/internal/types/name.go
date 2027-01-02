// Package types holds what the queue and the board's server share.
package types

// Name is the command's name; the only place it is written. A var so the comparison build against the Python tests can
// say "simq" (-ldflags "-X jolly/internal/types.Name=simq").
var Name = "stile"
