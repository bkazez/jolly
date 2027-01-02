//go:build darwin

package machine

import (
	"encoding/binary"
	"syscall"
	"unsafe"

	"golang.org/x/sys/unix"
)

const zombie = 5 // SZOMB

// clock is CLOCK_UPTIME_RAW: it stops while the Mac sleeps, as the Python queue's did.
func clock() float64 {
	var ts unix.Timespec
	_ = unix.ClockGettime(unix.CLOCK_UPTIME_RAW, &ts)
	return float64(ts.Sec) + float64(ts.Nsec)/1e9
}

func ramSize() float64 {
	if n, err := unix.SysctlUint64("hw.memsize"); err == nil {
		return float64(n) / (1 << 30)
	}
	return 16
}

func MemoryPressure() int {
	if v, ok := Forced()["memory_pressure"].(float64); ok {
		return int(v)
	}
	if n, err := unix.SysctlUint32("kern.memorystatus_vm_pressure_level"); err == nil && n > 0 {
		return int(n)
	}
	return 1
}

// load1 is from vm.loadavg: struct loadavg { fixpt_t ldavg[3]; long fscale; }.
func load1() float64 {
	raw, err := unix.SysctlRaw("vm.loadavg")
	if err != nil || len(raw) < 16 {
		return 0
	}
	scale := binary.LittleEndian.Uint64(raw[len(raw)-8:])
	if scale == 0 {
		return 0
	}
	return float64(binary.LittleEndian.Uint32(raw[0:4])) / float64(scale)
}

func kinfo(name string, args ...int) []unix.KinfoProc {
	ps, err := unix.SysctlKinfoProcSlice(name, args...)
	if err != nil {
		return nil
	}
	return ps
}

// ProcessCount is (processes alive, how many one user may have).
func ProcessCount() (int, int) {
	count := len(kinfo("kern.proc.all"))
	most := 1 << 30
	if n, err := unix.SysctlUint32("kern.maxprocperuid"); err == nil {
		most = int(n)
	}
	if v, ok := Forced()["processes"].(float64); ok {
		count = int(v)
	}
	if v, ok := Forced()["process_limit"].(float64); ok {
		most = int(v)
	}
	return count, most
}

func startOf(k unix.KinfoProc) float64 {
	return float64(k.Proc.P_starttime.Sec) + float64(k.Proc.P_starttime.Usec)/1e6
}

// Processes is everything alive, asked of the kernel as `ps` does, or nil when it says nothing: no news is not death.
// Memory is not in it: see FootprintGB.
func Processes() Table {
	t := Table{}
	for _, k := range kinfo("kern.proc.all") {
		if k.Proc.P_stat == zombie {
			continue
		}
		t[int(k.Proc.P_pid)] = Proc{PPID: int(k.Eproc.Ppid), PGID: int(k.Eproc.Pgid), Start: startOf(k)}
	}
	if len(t) == 0 {
		return nil
	}
	return t
}

// Started is when pid started, seconds since 1970, or 0 if it is gone.
func Started(pid int) float64 {
	for _, k := range kinfo("kern.proc.pid", pid) {
		if int(k.Proc.P_pid) == pid {
			return startOf(k)
		}
	}
	return 0
}

// rusage is proc_pid_rusage: __proc_info(PROC_INFO_CALL_PIDRUSAGE, pid, flavor, 0, buffer, 0). rusage_info_v0 is a
// 16-byte uuid, then ten counters; v1 adds the same counters of ended children.
func rusage(pid, flavor int) ([18]uint64, bool) {
	var u [18]uint64
	_, _, e := syscall.Syscall6(unix.SYS_PROC_INFO, 9, uintptr(pid), uintptr(flavor), 0, uintptr(unsafe.Pointer(&u[0])), 0)
	return u, e == 0
}

// FootprintGB is the memory pid really costs: its footprint. RSS leaves out what is compressed or swapped, and showed
// 14 GB for a mix that held 26.
func FootprintGB(pid int, t Table) float64 {
	if u, ok := rusage(pid, 0); ok {
		return float64(u[9]) / (1 << 30)
	}
	return t[pid].RSSGB
}

// secondTicks is how many units of the kernel's process times make a second: the timebase, from hw.tbfrequency.
func secondTicks() float64 {
	if n, err := unix.SysctlUint64("hw.tbfrequency"); err == nil && n > 0 {
		return float64(n)
	}
	return 1e9
}

// CPUSeconds is (CPU seconds pid used, those of its waited-for children), ok false once it is gone.
func CPUSeconds(pid int) (own, kids float64, ok bool) {
	u, ok := rusage(pid, 1)
	if !ok {
		return 0, 0, false
	}
	s := secondTicks()
	return float64(u[2]+u[3]) / s, float64(u[12]+u[13]) / s, true
}
