package sched

import (
	"encoding/json"
	"math"
	"os"
	"reflect"
	"strconv"
	"testing"
)

type tcase struct {
	Waiting   []Job              `json:"waiting"`
	Running   []Job              `json:"running"`
	Budget    [2]float64         `json:"budget"`
	Now       float64            `json:"now"`
	Barred    map[string]string  `json:"barred"`
	Stop      string             `json:"stop"`
	Free      *float64           `json:"free"`
	Start     []int              `json:"start"`
	Why       map[string]string  `json:"why"`
	MoveIDs   []int              `json:"move_ids"`
	MoveAfter *int               `json:"move_after"`
	Moved     map[string]float64 `json:"moved"`
}

// The same 600 random lines of jobs that lib/simq_sched.py answered must get the same answers here.
func TestPlanAndMoveAgreeWithPython(t *testing.T) {
	raw, err := os.ReadFile("../../testdata/plan_cases.json")
	if err != nil {
		t.Fatal(err)
	}
	var cases []tcase
	if err := json.Unmarshal(raw, &cases); err != nil {
		t.Fatal(err)
	}
	for n, c := range cases {
		barred := map[int]string{}
		for k, v := range c.Barred {
			i, _ := strconv.Atoi(k)
			barred[i] = v
		}
		free := math.Inf(1)
		if c.Free != nil {
			free = *c.Free
		}
		start, why := Plan(c.Waiting, c.Running, Budget{c.Budget[0], c.Budget[1]}, c.Now, barred, c.Stop, free)
		ids := []int{}
		for _, j := range start {
			ids = append(ids, j.ID)
		}
		if !reflect.DeepEqual(ids, append([]int{}, c.Start...)) && !(len(ids) == 0 && len(c.Start) == 0) {
			t.Fatalf("case %d start: go %v python %v", n, ids, c.Start)
		}
		for id, w := range why {
			if c.Why[strconv.Itoa(id)] != w {
				t.Fatalf("case %d why #%d: go %q python %q", n, id, w, c.Why[strconv.Itoa(id)])
			}
		}
		if len(why) != len(c.Why) {
			t.Fatalf("case %d why size: go %d python %d", n, len(why), len(c.Why))
		}
		after := 0
		if c.MoveAfter != nil {
			after = *c.MoveAfter
		}
		moved := Move(c.Waiting, c.MoveIDs, after)
		if len(moved) != len(c.Moved) {
			t.Fatalf("case %d move size: go %v python %v", n, moved, c.Moved)
		}
		for id, at := range moved {
			if math.Abs(c.Moved[strconv.Itoa(id)]-at) > 1e-6 {
				t.Fatalf("case %d move #%d: go %v python %v", n, id, at, c.Moved[strconv.Itoa(id)])
			}
		}
	}
}
