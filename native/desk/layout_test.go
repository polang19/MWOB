package desk

import "testing"

func TestTransitions(t *testing.T) {
	a, b := Rect{-1920, -500, 1920, 1080}, Rect{100, -200, 3840, 2160}
	for s, p := range []Point{{-1, -100}, {-1920, 10}, {-500, 579}, {-800, -500}} {
		side := Side(s)
		if !a.At(p, side) {
			t.Fatal(side)
		}
		q := Enter(a, b, p, side)
		if q != b.Clamp(q) {
			t.Fatal(q)
		}
		m := Motion{From: a, To: b, Side: side, Position: q, Speed: 1}
		d := []Point{{-2, 0}, {2, 0}, {0, -2}, {0, 2}}[s]
		got, back := m.Step(d.X, d.Y)
		if !back || got != a.Clamp(got) || a.At(got, side) {
			t.Fatal(side, got)
		}
	}
}
func TestSpeedAndClipping(t *testing.T) {
	m := Motion{From: Rect{0, 0, 100, 100}, To: Rect{0, 0, 200, 200}, Speed: 0.25, Scale: true}
	if p, _ := m.Step(1, 1); p != (Point{}) {
		t.Fatal(p)
	}
	if p, _ := m.Step(1, 1); p != (Point{1, 1}) {
		t.Fatal(p)
	}
	if p, _ := m.Step(1000, 1000); p != (Point{199, 199}) {
		t.Fatal(p)
	}
}
func TestMonitorGaps(t *testing.T) {
	screens := []Rect{{-100, 0, 100, 200}, {0, 100, 100, 100}}
	if q := Nearest(Point{1, 20}, screens); q != (Point{-1, 20}) {
		t.Fatal(q)
	}
	if (Rect{0, 0, 0, 0}).Valid() {
		t.Fatal("empty monitor")
	}
}
