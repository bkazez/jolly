// Package sched decides which waiting jobs start now. Pure: no clock, files or processes, so tests can run years of
// queue in seconds. It is a line-for-line port of lib/simq_sched.py; replay_test.go holds both to the same answers.
package sched

import (
	"fmt"
	"math"
	"sort"
)

const (
	Hour           = 3600.0
	DeadlineMargin = 12 * Hour
	LongSec        = Hour
	SameCheckout   = "another job is running in this checkout"
	PatienceSec    = 600.0 // a job waits this long for idle CPU, then starts without: a full CPU only slows work
)

// ShortLane is the cores and GB that long jobs together leave to short ones.
var ShortLane = Budget{Cores: 4, RAM: 8}

var HeadStart = map[string]float64{"urgent": 7 * 24 * Hour, "high": 6 * Hour, "normal": 0, "low": -6 * Hour}

type Budget struct{ Cores, RAM float64 }

// Job is what the scheduler needs to know. TimeoutMin 0 is a held slot (a CI runner), planned as an hour.
type Job struct {
	ID         int      `json:"id"`
	At         float64  `json:"at"`
	Enqueued   *float64 `json:"enqueued"` // absent: queued this instant
	ReqCores   float64  `json:"req_cores"`
	ReqRAM     float64  `json:"req_ram_gb"`
	NowGB      float64  `json:"now_gb"`
	TimeoutMin float64  `json:"timeout_min"`
	Ran        float64  `json:"ran"`
	Calm       bool     `json:"calm"`
	Cwd        string   `json:"cwd"`
	ReadsOnly  bool     `json:"reads_only"`
	Idle       bool     `json:"idle"` // running, but only waiting: it books no cores and only the memory it holds
}

// OrderNumber is the place in line, fixed when the job is queued: two jobs never swap places by waiting.
func OrderNumber(enqueued float64, priority string, due *float64, estSec float64) float64 {
	at := enqueued - HeadStart[priority]
	if due == nil {
		return at
	}
	return math.Min(at, *due-estSec-DeadlineMargin)
}

func InLine(waiting []Job) []Job {
	line := append([]Job(nil), waiting...)
	sort.SliceStable(line, func(a, b int) bool {
		if line[a].At != line[b].At {
			return line[a].At < line[b].At
		}
		return line[a].ID < line[b].ID
	})
	return line
}

// Move returns {id: new order number} that puts jobs ids, in that order, right behind job after (0 = first in line).
func Move(waiting []Job, ids []int, after int) map[int]float64 {
	line := InLine(waiting)
	isMoved := map[int]bool{}
	for _, i := range ids {
		isMoved[i] = true
	}
	var moved, rest []Job
	for _, i := range ids {
		for _, j := range line {
			if j.ID == i {
				moved = append(moved, j)
			}
		}
	}
	for _, j := range line {
		if !isMoved[j.ID] {
			rest = append(rest, j)
		}
	}
	cut := 0
	for n, j := range rest {
		if j.ID == after {
			cut = n + 1
			break
		}
	}
	before, behind := rest[:cut], rest[cut:]
	var low, high float64
	n := float64(len(moved))
	switch {
	case len(before) > 0:
		low = before[len(before)-1].At
	case len(behind) > 0:
		low = behind[0].At - n - 1
	default:
		low = moved[0].At - n - 1
	}
	if len(behind) > 0 {
		high = behind[0].At
	} else {
		high = low + n + 1
	}
	step := (high - low) / (n + 1)
	type pair struct {
		j  Job
		at float64
	}
	var all []pair
	for k, j := range moved {
		all = append(all, pair{j, low + step*float64(k+1)})
	}
	for _, j := range behind {
		all = append(all, pair{j, j.At})
	}
	changed := map[int]float64{}
	last := math.Inf(-1)
	if len(before) > 0 {
		last = low
	}
	for _, p := range all {
		at := math.Max(p.at, last+0.001)
		if at != p.j.At {
			changed[p.j.ID] = at
		}
		last = at
	}
	return changed
}

// LimitSec is how long the job may run. A held slot has no limit and is planned as an hour.
func LimitSec(j Job) float64 {
	if j.TimeoutMin != 0 {
		return j.TimeoutMin * 60
	}
	return Hour
}

// Ends is the latest the job can end. One already past its limit is being stopped; a held slot past its hour is given
// another, or planned as over it would keep every other job from starting.
func Ends(j Job, now float64) float64 {
	left := LimitSec(j) - j.Ran
	switch {
	case left > 0:
		return now + left
	case j.TimeoutMin != 0:
		return now
	}
	return now + Hour
}

func Used(jobs []Job) Budget {
	var b Budget
	for _, j := range jobs {
		if j.Idle {
			b.RAM += j.NowGB
			continue
		}
		b.Cores += j.ReqCores
		b.RAM += math.Max(j.ReqRAM, j.NowGB)
	}
	return b
}

// Clash: two jobs in one checkout where one of them may write there.
func Clash(a, b Job) bool {
	return a.Cwd != "" && a.Cwd == b.Cwd && !(a.ReadsOnly && b.ReadsOnly)
}

func g(x float64) string { return fmt.Sprintf("%g", x) }

// Misfit says why the jobs may not all run together, or "". A job alone always may.
func Misfit(jobs []Job, budget Budget) string {
	if len(jobs) < 2 {
		return ""
	}
	for _, j := range jobs {
		if j.Calm {
			return "a calm job runs alone"
		}
	}
	u := Used(jobs)
	if u.Cores > budget.Cores+1e-9 {
		return fmt.Sprintf("cores %s of %s", g(round1(u.Cores)), g(budget.Cores))
	}
	if u.RAM > budget.RAM+1e-9 {
		return fmt.Sprintf("memory %.1f of %.1f GB", u.RAM, budget.RAM)
	}
	var long []Job
	for _, j := range jobs {
		if LimitSec(j) > LongSec {
			long = append(long, j)
		}
	}
	if len(long) > 1 {
		l := Used(long)
		if l.Cores > budget.Cores-ShortLane.Cores+1e-9 || l.RAM > budget.RAM-ShortLane.RAM+1e-9 {
			return fmt.Sprintf("long jobs leave %s cores and %s GB for short ones", g(ShortLane.Cores), g(ShortLane.RAM))
		}
	}
	return ""
}

func round1(x float64) float64 { return math.RoundToEven(x*10) / 10 }

// Opening is when the job is sure to have room, and which of running are still going then.
func Opening(job Job, running []Job, budget Budget, now float64) (float64, []Job) {
	left := append([]Job(nil), running...)
	sort.SliceStable(left, func(a, b int) bool { return Ends(left[a], now) < Ends(left[b], now) })
	when := now
	for len(left) > 0 && Misfit(append(append([]Job(nil), left...), job), budget) != "" {
		when = Ends(left[0], now)
		left = left[1:]
	}
	return when, left
}

// Plan returns the jobs to start now and {id: why it waits}. barred gives a job's own reason to wait (a low battery);
// stop is a reason to start nothing beside what runs. free is the idle cores, whatever is booked (Inf if unknown).
func Plan(waiting, running []Job, budget Budget, now float64, barred map[int]string, stop string, free float64) ([]Job, map[int]string) {
	going := append([]Job(nil), running...)
	var start []Job
	why := map[int]string{}
	var first, short *Job
	var when float64
	var beside []Job
	for _, job := range InLine(waiting) {
		job := job
		reason := barred[job.ID]
		if reason == "" && stop != "" && len(going) > 0 {
			reason = stop
		}
		if reason == "" {
			for _, j := range going {
				if Clash(job, j) {
					reason = SameCheckout
					break
				}
			}
		}
		if reason != "" {
			why[job.ID] = reason
			continue
		}
		reason = Misfit(append(append([]Job(nil), going...), job), budget)
		if first == nil && reason != "" {
			f := job
			first = &f
			when, beside = Opening(job, going, budget, now)
		} else if first != nil && reason == "" {
			inTime := Ends(job, now) <= when && when < math.Inf(1)
			clear := Misfit(append(append(append([]Job(nil), beside...), *first), job), budget) == "" && !Clash(job, *first)
			if !inTime && !clear {
				reason = fmt.Sprintf("it would delay #%d, ahead of it", first.ID)
			}
		}
		if reason == "" && len(going) > 0 && job.ReqCores > free {
			enq := now
			if job.Enqueued != nil {
				enq = *job.Enqueued
			}
			if now-enq < PatienceSec {
				reason = fmt.Sprintf("CPU has %.1f cores idle, it books %s", math.Max(0, free), g3(job.ReqCores))
				if short == nil {
					s := job
					short = &s
				}
			} else if short != nil {
				reason = fmt.Sprintf("#%d, ahead of it, waits for idle CPU", short.ID)
			}
		}
		if reason != "" {
			why[job.ID] = reason
			continue
		}
		if first != nil && Ends(job, now) > when {
			beside = append(beside, job)
		}
		free -= job.ReqCores
		going = append(going, job)
		start = append(start, job)
	}
	return start, why
}

// g3 formats like Python's "%.2g".
func g3(x float64) string { return fmt.Sprintf("%.2g", x) }
