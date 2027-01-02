package sims

import (
	"reflect"
	"testing"
)

func TestFinishedWith(t *testing.T) {
	over := func(start, end float64) span { return span{started: start, ended: end} }
	pick := func(up map[string]float64, named []string, going, done []span, idle map[string]float64) []string {
		n := map[string]bool{}
		for _, u := range named {
			n[u] = true
		}
		if idle == nil {
			idle = map[string]float64{}
		}
		return finishedWith(up, n, going, done, idle, 10000)
	}
	a150, a50 := map[string]float64{"A": 150}, map[string]float64{"A": 50}
	ended := []span{over(100, 200)}
	for _, c := range []struct {
		what string
		got  []string
		want []string
	}{
		{"a simulator booted while an ended job ran goes", pick(a150, nil, nil, ended, nil), []string{"A"}},
		{"even while another job runs", pick(a150, nil, []span{over(180, 0)}, ended, nil), []string{"A"}},
		{"not one a running job may have booted", pick(a150, nil, []span{over(120, 0)}, ended, nil), nil},
		{"not one a process names", pick(a150, []string{"A"}, nil, ended, nil), nil},
		{"one no job booted waits out the idle minutes", pick(a50, nil, nil, nil, map[string]float64{"A": 9990}), nil},
		{"and then goes", pick(a50, nil, nil, nil, map[string]float64{"A": 1}), []string{"A"}},
		{"a simulator job keeps an idle one up", pick(a50, nil, []span{over(100, 0)}, nil, map[string]float64{"A": 1}), nil},
		{"a heavy job does not", pick(a50, nil, []span{{started: 100, heavy: true}}, nil, map[string]float64{"A": 1}), []string{"A"}},
	} {
		if !reflect.DeepEqual(c.got, c.want) {
			t.Errorf("%s: %v", c.what, c.got)
		}
	}
}
