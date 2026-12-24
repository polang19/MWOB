// Package desk maps virtual desktops in physical pixels. All rectangles
// are half-open and can have negative origins.
package desk

import "math"

type Rect struct{ X, Y, W, H int }
type Point struct{ X, Y int }
type Side int

const (
	Right Side = iota
	Left
	Down
	Up
)

func (r Rect) Valid() bool {
	return r.W > 1 && r.H > 1 && r.W <= 100000 && r.H <= 100000 && r.X >= -100000 && r.X <= 100000 && r.Y >= -100000 && r.Y <= 100000
}
func clamp(n, start, size int) int { return max(start, min(start+size-1, n)) }
func (r Rect) Clamp(p Point) Point { return Point{clamp(p.X, r.X, r.W), clamp(p.Y, r.Y, r.H)} }
func (r Rect) At(p Point, s Side) bool {
	if !r.Valid() || p != r.Clamp(p) {
		return false
	}
	switch s {
	case Right:
		return p.X == r.X+r.W-1
	case Left:
		return p.X == r.X
	case Down:
		return p.Y == r.Y+r.H-1
	case Up:
		return p.Y == r.Y
	}
	return false
}

// Nearest projects a point out of any gap between monitors.
func Nearest(p Point, screens []Rect) Point {
	best, d := p, math.Inf(1)
	for _, r := range screens {
		if !r.Valid() {
			continue
		}
		q := r.Clamp(p)
		dist := math.Hypot(float64(q.X-p.X), float64(q.Y-p.Y))
		if dist < d {
			best, d = q, dist
		}
	}
	return best
}
func Enter(a, b Rect, p Point, s Side) Point {
	x := b.X + (p.X-a.X)*(b.W-1)/max(1, a.W-1)
	y := b.Y + (p.Y-a.Y)*(b.H-1)/max(1, a.H-1)
	switch s {
	case Right:
		x = b.X + 1
	case Left:
		x = b.X + b.W - 2
	case Down:
		y = b.Y + 1
	case Up:
		y = b.Y + b.H - 2
	}
	return b.Clamp(Point{x, y})
}

type Motion struct {
	From, To Rect
	Side     Side
	Speed    float64
	Scale    bool
	Position Point
	fx, fy   float64
}

func (m *Motion) Step(dx, dy int) (Point, bool) {
	sx, sy := m.Speed, m.Speed
	if m.Scale {
		sx *= float64(m.To.W) / float64(m.From.W)
		sy *= float64(m.To.H) / float64(m.From.H)
	}
	m.fx += float64(dx) * sx
	m.fy += float64(dy) * sy
	p := Point{m.Position.X + int(m.fx), m.Position.Y + int(m.fy)}
	m.fx -= float64(int(m.fx))
	m.fy -= float64(int(m.fy))
	r := m.To
	back := (m.Side == Right && p.X < r.X) || (m.Side == Left && p.X >= r.X+r.W) || (m.Side == Down && p.Y < r.Y) || (m.Side == Up && p.Y >= r.Y+r.H)
	m.Position = r.Clamp(p)
	if back {
		return Enter(r, m.From, m.Position, m.Side^1), true
	}
	return m.Position, false
}
