"""RHODES-NAV • SPDX-License-Identifier: GPL-3.0-only
Causal shadow decisions. No clock, SDK, UI or sound backend.
"""

from collections import defaultdict, deque
from dataclasses import dataclass
import math

MODES = ("D0", "D1", "D2", "preview", "mute", "D3")
TIMINGS = ("300m", "500m", "12s", "15s", "18s", "20s", "dynamic")


class Arms:
    """Observe all plausible directed exits. Confirmation belongs to sample three."""

    def __init__(self):
        self.last = None
        self.previous = None
        self.streak = 0
        self.confirmed = None

    def observe(self, t, distances):
        order = sorted(distances, key=distances.get)
        best = None
        if len(order) >= 2:
            a, b = order[:2]
            if distances[a] <= 4 and distances[b] - distances[a] > 1.5:
                best = a
        continuous = self.last is not None and 0 < t - self.last <= 0.2 + 1e-8
        self.streak = self.streak + 1 if continuous and best == self.previous else 1
        self.previous, self.last = best, t
        if best is not None and self.streak >= 3:
            self.confirmed = best
        return best, self.confirmed


@dataclass(frozen=True)
class Frame:
    t: float
    m: float | None
    speed: float
    target: tuple  # station group, entry, exit, route occurrence
    valid: bool = True
    unresolved: bool = False
    conflict: bool = False
    event: str = ""
    busy: str = ""
    highway: bool = False
    trusted: bool = True
    revision: int = 0


class Journal:
    def __init__(self):
        self.events = defaultdict(list)

    def mark(self, name, f, once=False):
        if not once or not self.events.get(name):
            self.events[name].append((f.t, f.m))

    def columns(self):
        def encode(item):
            t, m = item
            return f"{t:.3f}@" + ("?" if m is None else f"{m:.2f}")

        return {key: "|".join(map(encode, items)) for key, items in self.events.items()}


class Shadow:
    """One encounter controller with a private waiting slot (priority 4)."""

    def __init__(self, mode="D3", timing=None):
        self.mode = mode
        self.timing = timing or ("dynamic" if mode == "D3" else "500m")
        self.history = deque()
        self.log = Journal()
        self.spoken = set()
        self.shown = set()
        self.closed = set()
        self.ambiguous = set()
        self.identity = None
        self.pending = None
        self.visible = False
        self.streak = 0
        self.last = None
        self.playing_until = -math.inf

    def cancel(self, f):
        if self.pending is not None:
            self.log.mark("cancel", f)
            self.pending = None

    def clear(self, f):
        self.cancel(f)
        if self.visible:
            self.log.mark("hide", f)
        self.visible = False
        self.streak = 0
        self.history.clear()

    def threshold(self, f):
        self.history.append((f.t, f.speed))
        while self.history[0][0] < f.t - 2:
            self.history.popleft()
        if self.timing.endswith("m"):
            return float(self.timing[:-1])
        if self.timing.endswith("s"):
            return float(self.timing[:-1]) * f.speed
        start, speed = self.history[0]
        elapsed = f.t - start
        decel = min(1.5, max(0.0, (speed - f.speed) / elapsed)) if elapsed >= 1 else 0.0
        horizon = 18 if f.highway else 15
        # Extrapolate braking for four seconds only, then hold the reduced speed.
        drop = min(0.35 * f.speed, 4 * decel)
        return min(500.0, horizon * f.speed - (horizon - 2) * drop)

    def step(self, f):
        mark = self.log.mark
        identity = (f.target, f.revision)
        if self.last is not None and f.t <= self.last:
            raise ValueError("clock must advance")
        if self.last is not None and f.t - self.last > 0.3:
            self.clear(f)
        elif identity != self.identity:
            if self.mode == "D3" and self.identity and self.identity[0] == f.target:
                # A positive match to the same physical occurrence may keep an icon.
                # Drop queued speech and revalidate the current sample below.
                self.cancel(f)
                self.streak = 0
                self.history.clear()
            else:
                self.clear(f)
        self.last, self.identity = f.t, identity
        if f.event in ("load", "jump", "swap", "passed", "inside") or (
            f.m is not None and f.m <= 0
        ):
            self.closed.add(f.target)
        if f.busy and self.playing_until > f.t:
            mark("preempt", f)
            self.playing_until = f.t
        if (
            not f.trusted
            or not f.valid
            or f.target in self.closed
            or f.event
            or f.m is None
            or not math.isfinite(f.m)
            or not math.isfinite(f.speed)
            or f.speed < 0
        ):
            self.clear(f)
            return
        mark("candidate", f, True)
        if f.m <= 500:
            mark("window", f, True)
        if f.unresolved:
            self.ambiguous.add(f.target)
        if (self.mode != "D0" and f.conflict) or (
            self.mode == "mute" and f.target in self.ambiguous
        ):
            self.clear(f)
            return
        if self.mode in ("D2", "D3") and f.unresolved:
            self.clear(f)
            return
        limit = self.threshold(f)
        self.streak += 1
        if self.streak < 2:
            return
        if (
            not self.visible
            and f.m <= 500
            and (self.mode != "D3" or (f.m >= 2 * f.speed and f.target not in self.shown))
        ):
            mark("show", f)
            self.visible = True
            self.shown.add(f.target)
        if self.mode == "preview" and f.unresolved:
            self.cancel(f)
            return
        moving = f.speed >= 2 if self.mode == "D3" else f.speed > 0
        timely = moving and f.m >= 5 * f.speed
        if f.target in self.spoken:
            return
        if self.mode == "D3" and (not timely or f.m > limit):
            self.cancel(f)
            return
        if self.pending == identity and timely and not f.busy and f.t >= self.playing_until:
            mark("start", f)
            self.pending = None
            self.spoken.add(f.target)
            self.playing_until = f.t + 2
        elif self.pending is None and f.m <= limit:
            mark("allow", f)
            mark("queue", f)
            self.pending = identity


def score(controller, labels, crossing, bypass=False):
    """Future labels are joined only after all decisions."""
    events = controller.log.events
    starts = events.get("start", [])
    shows = events.get("show", [])
    hides = events.get("hide", [])
    first = labels.events.get("separation", [(math.inf, None)])[0][0]
    confirmed = labels.events.get("confirm", [(math.inf, None)])[0][0]
    cancels = events.get("cancel", [])
    queues = events.get("queue", [])
    stale = (
        sum(
            t <= confirmed and not any(t <= end <= confirmed for end, _ in starts + cancels)
            for t, _ in queues
        )
        if bypass and math.isfinite(confirmed)
        else 0
    )
    return dict(
        **labels.columns(),
        **controller.log.columns(),
        starts=len(starts),
        icons=len(shows),
        flashes=sum(b[0] - a[0] < 1 - 1e-8 for a, b in zip(shows, hides)),
        repeated_icons=len(shows) - len(controller.shown),
        duplicates=len(starts) - len(controller.spoken),
        pre_split=sum(t < first for t, _ in starts) if bypass else 0,
        between=sum(first <= t < confirmed for t, _ in starts) if bypass else 0,
        post_confirm=sum(t >= confirmed for t, _ in starts) if bypass else 0,
        stale_pending=stale,
        silent=int(bypass and not starts),
        miss=int(not bypass and not starts),
        late=sum(crossing is not None and crossing - t < 5 for t, _ in starts),
        after=sum(crossing is not None and t >= crossing for t, _ in starts),
        lead_s=round(crossing - starts[0][0], 3) if starts and crossing is not None else None,
        icon_lead_s=round(crossing - shows[0][0], 3) if shows and crossing is not None else None,
    )
