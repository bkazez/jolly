//go:build darwin && !cgo

package machine

// CPUTicks needs host_statistics, which only cgo reaches: built without it, the Mac has no CPU reading.
func CPUTicks() *[2]uint64 { return nil }
