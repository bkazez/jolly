package machine

// CpuMeter counts the CPU seconds of a job, including processes too short-lived for any pass to see: those arrive in their
// parent's count of ended children, less what was already counted while they were seen alive.
type CpuMeter struct {
	seen    map[int]seen
	counted map[int]float64
	Total   float64
}

type seen struct {
	ppid      int
	own, kids float64
}

// CPUSeconds is (CPU seconds pid used, those of its waited-for children), ok false once it is gone; tests swap it.
var CPUSeconds = cpuSeconds

func NewCpuMeter() *CpuMeter { return &CpuMeter{seen: map[int]seen{}, counted: map[int]float64{}} }

func (m *CpuMeter) Read(pids map[int]bool, t Table) float64 {
	now := map[int]seen{}
	for p := range pids {
		if own, kids, ok := CPUSeconds(p); ok {
			now[p] = seen{t[p].PPID, own, kids}
		}
	}
	for pid, s := range m.seen {
		if _, ok := now[pid]; ok {
			continue
		}
		ppid := s.ppid
		for {
			_, inSeen := m.seen[ppid]
			_, inNow := now[ppid]
			if !inSeen || inNow {
				break
			}
			ppid = m.seen[ppid].ppid
		}
		m.counted[ppid] += s.own + s.kids + m.counted[pid]
		delete(m.counted, pid)
	}
	for pid, s := range now {
		before := m.seen[pid]
		if s.own < before.own || s.kids < before.kids { // the number belongs to another process now
			before = seen{}
		}
		newKids := s.kids - before.kids
		known := newKids
		if c := m.counted[pid]; c < known {
			known = c
		}
		if known != 0 {
			m.counted[pid] -= known
		}
		m.Total += s.own - before.own + newKids - known
	}
	m.seen = now
	return m.Total
}
