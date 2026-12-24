"""Screen geometry, machine layouts and the "walk off the edge" math.

Coordinates
-----------
Every machine reports its monitors in its own *virtual desktop* coordinates
(the same space `GetCursorPos` uses: the primary monitor's top-left is
(0,0), other monitors may be negative).

Arrangement
-----------
Machines are placed on an abstract grid (``col``, ``row``) - the same idea as
the 2x2 layout box in Mouse Without Borders.  A machine's rectangle in
"arrangement space" is its own virtual desktop size, anchored at the top-left
of its grid cell.  Two machines are neighbours when their rectangles *touch*
along an edge and overlap on the perpendicular axis.

Crossing
--------
When the local cursor leaves through the right edge and a machine touches that
edge, the entry point on the other side is the cursor height mapped
proportionally onto the shared edge:

    rel      = (y_arr - overlap.top) / overlap.height
    entry_y  = peer_layout.top + rel * peer_layout.height

The same numbers, used in reverse, put the cursor back at exactly the height
it left from - so a round trip never drifts.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass
from typing import Mapping, Sequence


class Direction(str, enum.Enum):
    LEFT = "left"
    RIGHT = "right"
    UP = "up"
    DOWN = "down"

    @property
    def opposite(self) -> "Direction":
        return {
            Direction.LEFT: Direction.RIGHT,
            Direction.RIGHT: Direction.LEFT,
            Direction.UP: Direction.DOWN,
            Direction.DOWN: Direction.UP,
        }[self]


@dataclass(frozen=True)
class Point:
    x: int
    y: int

    def __iter__(self):
        yield self.x
        yield self.y


@dataclass(frozen=True)
class Rect:
    left: int
    top: int
    right: int
    bottom: int

    @property
    def width(self) -> int:
        return self.right - self.left

    @property
    def height(self) -> int:
        return self.bottom - self.top

    def contains(self, x: float, y: float) -> bool:
        return self.left <= x < self.right and self.top <= y < self.bottom

    def clamp(self, x: float, y: float) -> tuple[int, int]:
        # -1 because the last addressable pixel is right-1 / bottom-1
        cx = min(max(round(x), self.left), self.right - 1)
        cy = min(max(round(y), self.top), self.bottom - 1)
        return cx, cy

    def to_dict(self) -> dict:
        return {"l": self.left, "t": self.top, "r": self.right, "b": self.bottom}

    @classmethod
    def from_dict(cls, d: Mapping) -> "Rect":
        return cls(int(d["l"]), int(d["t"]), int(d["r"]), int(d["b"]))


@dataclass(frozen=True)
class Monitor:
    x: int
    y: int
    w: int
    h: int
    name: str = ""
    primary: bool = False

    @property
    def rect(self) -> Rect:
        return Rect(self.x, self.y, self.x + self.w, self.y + self.h)

    def to_dict(self) -> dict:
        return {"x": self.x, "y": self.y, "w": self.w, "h": self.h,
                "name": self.name, "primary": self.primary}

    @classmethod
    def from_dict(cls, d: Mapping) -> "Monitor":
        return cls(int(d["x"]), int(d["y"]), int(d["w"]), int(d["h"]),
                   str(d.get("name", "")), bool(d.get("primary", False)))


@dataclass(frozen=True)
class MachineLayout:
    machine_id: str
    name: str
    monitors: tuple[Monitor, ...]

    @property
    def virtual_rect(self) -> Rect:
        if not self.monitors:
            return Rect(0, 0, 1920, 1080)
        left = min(m.x for m in self.monitors)
        top = min(m.y for m in self.monitors)
        right = max(m.x + m.w for m in self.monitors)
        bottom = max(m.y + m.h for m in self.monitors)
        return Rect(left, top, right, bottom)

    def to_dict(self) -> dict:
        return {
            "id": self.machine_id,
            "name": self.name,
            "monitors": [m.to_dict() for m in self.monitors],
        }

    @classmethod
    def from_dict(cls, d: Mapping) -> "MachineLayout":
        monitors = tuple(Monitor.from_dict(m) for m in d.get("monitors", []))
        return cls(str(d.get("id", "")), str(d.get("name", "")), monitors)


@dataclass(frozen=True)
class Crossing:
    """Result of "this cursor left my right edge, who is over there?"."""

    peer_id: str
    entry: Point          # in the peer's virtual desktop coordinates
    return_dir: Direction  # the direction the peer moves to hand control back
    rel: float             # 0..1 position along the shared edge


class Arrangement:
    """Grid placement of machines plus edge-crossing queries."""

    def __init__(self, positions: Mapping[str, Sequence[int]] | None = None):
        self._positions = {
            str(k): (int(v[0]), int(v[1])) for k, v in (positions or {}).items()
        }

    def positions_for(self, layouts: Mapping[str, MachineLayout]) -> dict[str, tuple[int, int]]:
        """Explicit positions win; machines without one are laid out in a row."""
        ids = sorted(layouts)
        explicit = {mid: self._positions[mid] for mid in ids if mid in self._positions}
        auto = [mid for mid in ids if mid not in explicit]
        if not auto:
            return explicit
        used_cols = {c for c, _ in explicit.values()}
        col = 0
        for mid in auto:
            while col in used_cols:
                col += 1
            explicit[mid] = (col, 0)
            used_cols.add(col)
            col += 1
        return explicit

    def resolve(self, layouts: Mapping[str, MachineLayout]) -> dict[str, Rect]:
        """Map every machine to its rectangle in arrangement space."""
        if not layouts:
            return {}
        positions = self.positions_for(layouts)
        sizes = {mid: layouts[mid].virtual_rect for mid in layouts}

        cols = sorted({c for c, _ in positions.values()})
        rows = sorted({r for _, r in positions.values()})
        col_w = {c: max(sizes[mid].width for mid, (cc, _) in positions.items() if cc == c)
                 for c in cols}
        row_h = {r: max(sizes[mid].height for mid, (_, rr) in positions.items() if rr == r)
                 for r in rows}

        x_origin: dict[int, int] = {}
        acc = 0
        for c in cols:
            x_origin[c] = acc
            acc += col_w[c]
        y_origin: dict[int, int] = {}
        acc = 0
        for r in rows:
            y_origin[r] = acc
            acc += row_h[r]

        out: dict[str, Rect] = {}
        for mid, (c, r) in positions.items():
            s = sizes[mid]
            x0, y0 = x_origin[c], y_origin[r]
            out[mid] = Rect(x0, y0, x0 + s.width, y0 + s.height)
        return out

    # ------------------------------------------------------------------ #
    # edges
    # ------------------------------------------------------------------ #
    def _shared_edge(
        self,
        layouts: Mapping[str, MachineLayout],
        placements: Mapping[str, Rect],
        from_id: str,
        direction: Direction,
    ) -> tuple[str, Rect, tuple[int, int]] | None:
        """Find the machine touching ``from_id`` in ``direction``.

        Returns (peer_id, overlap_range, peer_rect) where overlap_range is the
        shared segment on the perpendicular axis, in arrangement coordinates.
        """
        if from_id not in placements:
            return None
        me = placements[from_id]
        best: tuple[str, tuple[int, int], Rect] | None = None
        for other_id, other in placements.items():
            if other_id == from_id:
                continue
            if direction is Direction.RIGHT:
                if other.left != me.right:
                    continue
                ov = (max(me.top, other.top), min(me.bottom, other.bottom))
            elif direction is Direction.LEFT:
                if other.right != me.left:
                    continue
                ov = (max(me.top, other.top), min(me.bottom, other.bottom))
            elif direction is Direction.DOWN:
                if other.top != me.bottom:
                    continue
                ov = (max(me.left, other.left), min(me.right, other.right))
            else:  # UP
                if other.bottom != me.top:
                    continue
                ov = (max(me.left, other.left), min(me.right, other.right))
            if ov[0] >= ov[1]:
                continue  # rectangles touch but do not overlap
            if best is None or (ov[1] - ov[0]) > (best[1][1] - best[1][0]):
                best = (other_id, ov, other)
        return best

    def cross(
        self,
        layouts: Mapping[str, MachineLayout],
        from_id: str,
        direction: Direction,
        x: float,
        y: float,
    ) -> Crossing | None:
        """Cursor at (x, y) leaves ``from_id`` via ``direction``.

        (x, y) must already be clamped inside the local virtual desktop; the
        caller passes the position on the edge the cursor would have reached.
        """
        if from_id not in layouts:
            return None
        placements = self.resolve(layouts)
        edge = self._shared_edge(layouts, placements, from_id, direction)
        if edge is None:
            return None
        peer_id, ov, peer_rect = edge
        me = placements[from_id]
        my_layout = layouts[from_id]
        peer_layout = layouts[peer_id]
        my_vr = my_layout.virtual_rect
        peer_vr = peer_layout.virtual_rect

        if direction in (Direction.LEFT, Direction.RIGHT):
            y_arr = me.top + (y - my_vr.top)
            if not (ov[0] - 1 <= y_arr <= ov[1] + 1):
                return None  # not on the shared segment -> no machine there
            rel = min(max((y_arr - ov[0]) / max(1, ov[1] - ov[0]), 0.0), 1.0)
            entry_y = peer_vr.top + rel * peer_vr.height
            entry_x = peer_vr.left if direction is Direction.RIGHT else peer_vr.right - 1
        else:
            x_arr = me.left + (x - my_vr.left)
            if not (ov[0] - 1 <= x_arr <= ov[1] + 1):
                return None
            rel = min(max((x_arr - ov[0]) / max(1, ov[1] - ov[0]), 0.0), 1.0)
            entry_x = peer_vr.left + rel * peer_vr.width
            entry_y = peer_vr.top if direction is Direction.DOWN else peer_vr.bottom - 1

        ex, ey = peer_vr.clamp(entry_x, entry_y)
        return Crossing(
            peer_id=peer_id,
            entry=Point(ex, ey),
            return_dir=direction.opposite,
            rel=rel,
        )

    def warp(
        self,
        layouts: Mapping[str, MachineLayout],
        from_id: str,
        to_id: str,
        direction: Direction,
        rel: float,
    ) -> Point | None:
        """Inverse of :meth:`cross` - where on *my* screen do I reappear?

        ``from_id`` is the machine currently hosting the cursor, ``direction``
        is the way it is leaving, ``rel`` is the normalised position along that
        shared edge.
        """
        if from_id not in layouts or to_id not in layouts:
            return None
        placements = self.resolve(layouts)
        edge = self._shared_edge(layouts, placements, from_id, direction)
        if edge is None or edge[0] != to_id:
            return None
        _, ov, _ = edge
        to_rect = placements[to_id]
        to_vr = layouts[to_id].virtual_rect
        rel = min(max(rel, 0.0), 1.0)
        if direction in (Direction.LEFT, Direction.RIGHT):
            y_arr = ov[0] + rel * (ov[1] - ov[0])
            target_y = to_vr.top + (y_arr - to_rect.top)
            target_x = to_vr.right - 1 if direction is Direction.LEFT else to_vr.left
        else:
            x_arr = ov[0] + rel * (ov[1] - ov[0])
            target_x = to_vr.left + (x_arr - to_rect.left)
            target_y = to_vr.bottom - 1 if direction is Direction.UP else to_vr.top
        return Point(*to_vr.clamp(target_x, target_y))

    def direction_to(
        self,
        layouts: Mapping[str, MachineLayout],
        from_id: str,
        to_id: str,
    ) -> Direction | None:
        placements = self.resolve(layouts)
        for d in Direction:
            edge = self._shared_edge(layouts, placements, from_id, d)
            if edge is not None and edge[0] == to_id:
                return d
        return None

    def neighbours(self, layouts: Mapping[str, MachineLayout], machine_id: str) -> dict[Direction, str]:
        placements = self.resolve(layouts)
        out: dict[Direction, str] = {}
        for d in Direction:
            edge = self._shared_edge(layouts, placements, machine_id, d)
            if edge is not None:
                out[d] = edge[0]
        return out
