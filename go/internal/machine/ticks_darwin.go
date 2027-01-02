//go:build darwin && cgo

package machine

/*
#include <mach/mach.h>
*/
import "C"
import "unsafe"

// CPUTicks is (busy, all) ticks since boot, or nil. The counters are 32 bits wide and wrap; BusyPct reads that as no reading.
func CPUTicks() *[2]uint64 {
	var info C.host_cpu_load_info_data_t
	count := C.mach_msg_type_number_t(C.HOST_CPU_LOAD_INFO_COUNT)
	if C.host_statistics(C.mach_host_self(), C.HOST_CPU_LOAD_INFO, C.host_info_t(unsafe.Pointer(&info)), &count) != 0 {
		return nil
	}
	t := info.cpu_ticks // user, system, idle, nice
	user, system, idle, nice := uint64(t[0]), uint64(t[1]), uint64(t[2]), uint64(t[3])
	return &[2]uint64{user + system + nice, user + system + idle + nice}
}
