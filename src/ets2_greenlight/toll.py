"""RHODES-NAV • SPDX-License-Identifier: GPL-3.0-only
Causal plaza reminders. HUD presentation and actual audio starts have separate locks.
"""

from __future__ import annotations
from collections import deque
from dataclasses import dataclass
import math
import time
import wave

from .audio import PRIORITY_TOLL
from .geometry import heading_turns_to_forward_xz
from .models import ChannelStatus, TollAdvice
from .toll_index import DISPLAY_ONLY, TollStore


REMINDER_RANGE_M = 800.0
DISPLAY_HOLD_SEC = 1.5
DISPLAY_RECOVERY_SEC = 3.0


@dataclass(frozen=True)
class DisplayGap:
    started: float
    distance: float
    progress: float


@dataclass
class Passage:
    station: tuple
    occurrence: int
    progress: float
    shown: bool = False
    spoken: bool = False
    closed: bool = False
    skipped: bool = False
    missing_clip: bool = False
    passed_at: float | None = None
    origin: tuple | None = None


class TollController:
    def __init__(self, lock, detect, announcer, voices, recorder):
        self.lock = lock
        self.store = TollStore(lock, detect)
        self.audio = announcer
        self.voices = voices
        self.recorder = recorder
        self.history = deque(maxlen=128)
        self.passages = {}
        self.progress = 0.0
        self.position = None
        self.current = None
        self.revision = None
        self.token = 0
        self.visible = False
        self.display_gap = None
        self.pending = False
        self.request = None
        self.playing = False
        self.last = None
        self.since = None
        self.advice = TollAdvice()

    def event(self, name, stamp=None, **details):
        self.recorder.write_event(
            "toll",
            dict(
                event=name,
                mono=time.monotonic() if stamp is None else stamp,
                station=self.advice.station,
                occurrence=self.advice.occurrence,
                distance_m=self.advice.distance_m,
                **details,
            ),
        )

    def cancel(self, abort=False):
        if self.pending or self.request:
            self.event("cancel")
        self.pending = False
        if self.request or (abort and self.playing):
            self.request = None
            if abort and self.playing:
                self.event("cancel_active")
            self.audio.cancel_by_tag("toll", abort_active=abort)
            if abort:
                self.playing = False

    def _hide(self, reason):
        if self.visible:
            self.event("hide", reason=reason)
        self.visible = False
        self.token += 1

    def clear(self, abort=True, *, reason="reset"):
        self.cancel(abort)
        self._hide(reason)
        self.display_gap = None
        self.since = None
        self.history.clear()

    def reset(self):
        self.clear()
        self.store.reset()
        self.current = None
        self.last = self.position = self.revision = None
        self.passages.clear()
        self.progress = 0.0
        self.advice = TollAdvice()

    def disable(self):
        if self.current:
            self.current.skipped = True
            self.current.closed = True
        self.clear(reason="disabled")
        self.store.reset()

    def mute(self):
        if self.current:
            self.current.skipped = True
        self.cancel(True)

    def presented(self, token, visible):
        with self.lock:
            if token != self.token or not self.current or not self.advice.show:
                return False
            if visible and not self.visible:
                if self.current.shown and not self.display_gap:
                    return False
                self.event("resume" if self.current.shown else "show")
                self.display_gap = None
                self.current.shown = True
            if not visible and self.visible:
                self._hide("hud_hidden")
                self.display_gap = None
            self.visible = visible
            return visible

    def threshold(self, now, speed, highway):
        self.history.append((now, speed))
        while self.history[0][0] < now - 2:
            self.history.popleft()
        start, previous = self.history[0]
        elapsed = now - start
        decel = min(1.5, max(0.0, (previous - speed) / elapsed)) if elapsed >= 1 else 0.0
        horizon = 24 if highway else 20
        drop = min(0.35 * speed, 4 * decel)
        return min(REMINDER_RANGE_M, horizon * speed - (horizon - 2) * drop)

    def submit(self, now):
        try:
            clip = self.voices.resolve_event("toll_ahead")
        except (OSError, ValueError, EOFError, wave.Error):
            clip = None
        passage = self.current
        self.pending = False
        if clip is None:
            passage.missing_clip = True
            passage.skipped = True
            return
        request = object()
        self.request = request

        def valid():
            with self.lock:
                return (
                    self.request is request
                    and self.current is passage
                    and not passage.spoken
                    and not passage.closed
                    and not passage.skipped
                    and time.monotonic() - self.last <= 0.3
                )

        def started(stamp, label):
            with self.lock:
                if self.request is request:
                    passage.spoken = True
                    self.request = None
                    self.playing = request
                    self.event("start", stamp)

        def done(result):
            with self.lock:
                if self.playing is request:
                    self.playing = False
                    self.event("preempt" if result.preempted else "done", reason=result.reason)
                if self.request is request:
                    self.request = None
                    self.event("cancel", reason=result.reason)

        ok = self.audio.trigger_async(
            request_mono=now,
            clip=clip,
            tag="toll",
            priority=PRIORITY_TOLL,
            recheck_fn=valid,
            on_start=started,
            on_done=done,
            start_guard=self.lock,
        )
        if not ok and self.request is request:
            self.request = None

    def _display_continuous(self, now, hit, speed, revision):
        last_distance = self.advice.distance_m
        if (
            not self.current or self.current.closed or not self.current.shown
            or hit.station != self.current.station or hit.occurrence != self.current.occurrence
            or revision != self.revision or hit.reason or hit.branch or not hit.highway
            or self.last is None or last_distance is None or not 0 < now - self.last <= 0.3
            or not 0 < hit.distance < last_distance or not math.isfinite(speed) or speed < 2
        ):
            return False
        if abs(last_distance - hit.distance - speed * (now - self.last)) > 1.5:
            return False
        if self.display_gap is None:
            return self.visible
        gap = self.display_gap
        return (
            now - gap.started <= DISPLAY_RECOVERY_SEC
            and abs(gap.distance - hit.distance - (self.progress - gap.progress)) <= 2
        )

    def _track_display(self, now, hit, reason):
        """A live, but not yet admissible, projection can only sustain an existing icon."""
        if self.display_gap is None:
            self.display_gap = DisplayGap(self.last, self.advice.distance_m, self.current.progress)
            if reason != "lateral_diverging":
                self.event("hold", now, reason=reason)
        self.cancel(abort=True)
        self.history.clear()
        self.since = None
        gap = self.display_gap
        if self.visible and reason == "lateral_diverging":
            self._hide(reason)
        elif self.visible and (now - gap.started > DISPLAY_HOLD_SEC or gap.distance - hit.distance > 40):
            self._hide("hold_expired")
        self.last = now
        self.advice = TollAdvice(
            reason=reason, station=str(hit.station), occurrence=hit.occurrence,
            distance_m=hit.distance, token=self.token, visible=self.visible, show=self.visible,
        )
        return self.advice

    def update(self, now, hit, speed, revision, voice, reason=""):
        if self.last is not None and not 0 < now - self.last <= 0.30000001:
            self.clear(reason="frame_gap")
        provisional = reason in DISPLAY_ONLY
        confirmed = False
        if hit and (provisional or (self.display_gap and not reason)):
            if not self._display_continuous(now, hit, speed, revision):
                if provisional:
                    hit, reason = None, "continuity_lost"
                else:
                    self.clear(reason="continuity_lost")
            elif provisional:
                return self._track_display(now, hit, reason)
            elif self.visible:
                self.display_gap = None
                confirmed = True
        self.last = now
        if not hit:
            reason = reason or "no_plaza"
            self.clear(reason=reason)
            self.advice = TollAdvice(reason=reason)
            return self.advice
        station = hit.station
        passage = self.passages.get(station)
        # A real return requires both leaving the entry and forward travel.
        # A truncated prefix or a remote repeat in the GPS list alone is insufficient.
        if (
            passage
            and passage.passed_at is not None
            and passage.origin
            and self.position
            and 0 < hit.distance <= REMINDER_RANGE_M
            and self.progress - passage.passed_at > 500
            and math.dist(self.position, passage.origin) > 150
        ):
            passage = None
        if passage is None:
            passage = Passage(station, hit.occurrence, self.progress)
            self.passages[station] = passage
        if passage is not self.current:
            self.clear(reason="passage_changed")
            self.current = passage
        elif revision != self.revision or passage.occurrence != hit.occurrence:
            # A changed route cannot authorize recovery of a hidden icon.
            self.cancel()
            self.history.clear()
            self.since = None
        passage.occurrence = hit.occurrence
        passage.progress = self.progress
        self.revision = revision
        d = hit.distance
        if d <= 0:
            passage.closed = True
            if passage.passed_at is None:
                passage.passed_at = self.progress
                passage.origin = self.position
        if (
            reason
            or hit.reason
            or passage.closed
            or not math.isfinite(d)
            or not math.isfinite(speed)
            or speed < 0
        ):
            reason = reason or hit.reason or "closed"
            self.clear(reason=reason)
        advice = TollAdvice(
            reason=reason or "ready",
            station=str(station),
            occurrence=hit.occurrence,
            distance_m=d,
            branch=hit.branch,
            token=self.token,
            visible=self.visible,
        )
        self.advice = advice
        if reason:
            return advice
        if confirmed:
            self.event("confirmed", now)
        if d <= REMINDER_RANGE_M:
            if self.since is None:
                self.since = now
            first_show = not passage.shown and now - self.since >= 1.2 - 1e-8
            advice.show = self.visible or (d >= 2 * speed and (first_show or self.display_gap is not None))
        else:
            self.since = None
            if self.visible:
                self.clear(reason="out_of_range")
        threshold = self.threshold(now, speed, hit.highway)
        eligible = len(self.history) >= 2 and speed >= 2 and 5 * speed <= d <= threshold
        if not voice and eligible:
            passage.skipped = True
        if not eligible or passage.spoken or passage.skipped or not voice:
            self.cancel()
        elif self.pending and not self.audio.busy:
            self.submit(now)
        elif not self.pending and not self.request:
            self.pending = True
            self.event("queue", now)
        if passage.missing_clip and voice:
            advice.audio = "missing_clip"
        else:
            advice.audio = (
                "started" if passage.spoken else "waiting" if self.pending or self.request else ""
            )
        return advice

    def advance(self, tel):
        point = (tel.world_x, tel.world_z)
        if self.position:
            distance = math.dist(point, self.position)
            if distance <= 12 and not tel.is_reversing:
                self.progress += distance
        self.position = point
        # A distant reappearance cannot consume a previous lock. Only retire a
        # passage after leaving the whole search horizon on a continuous drive.
        for key, passage in list(self.passages.items()):
            if self.progress - passage.progress > 2000:
                del self.passages[key]

    def step(self, now, tel, route, cfg, main, env, arbiter):
        if not cfg.toll_enabled:
            if self.store.index or self.store.cancel:
                self.disable()
            return TollAdvice()
        reason = arbiter.global_block_reason
        index = self.store.index
        if not reason and not cfg.map_compat_mode:
            index = self.store.ensure(main, env, cfg.allow_partial_map_index)
        if cfg.map_compat_mode:
            reason = "compat_mode_pure_sdk"
        elif not tel.is_valid_driving_data or tel.is_reversing:
            reason = "paused" if tel.paused else "reverse" if tel.is_reversing else "disconnected"
        elif not reason and not index:
            reason = self.store.state
        elif not reason and (route.status != ChannelStatus.ONLINE or len(route.nodes) < 2):
            reason = "no_navigation"
        if reason:
            if index:
                index.reset_pose()
            if tel.teleport_or_reload and self.current:
                self.current.closed = True
            self.position = None
            return self.update(now, None, 0, None, False, reason)
        if not all(
            math.isfinite(v) for v in (tel.world_x, tel.world_z, tel.heading_turns, tel.speed_mps)
        ):
            index.reset_pose()
            return self.update(now, None, 0, None, False, "missing_pose")
        self.advance(tel)
        if self.last is not None and not 0 < now - self.last <= 0.30000001:
            index.reset_pose()
        args = (route.nodes, tel.world_x, tel.world_z, *heading_turns_to_forward_xz(tel.heading_turns))
        if route.rerouted:
            self.cancel()
            self.history.clear()
            self.since = None
            index.reset_pose()
        track_display = (
            (self.visible or self.display_gap is not None)
            and route.route_hash == self.revision and not route.rerouted
            and not tel.blinker_left and not tel.blinker_right
        )
        hit, reason = index.locate(now, args, tel.world_y, track_display=track_display)
        if arbiter.toll_corridor_blocked(reason) and (not reason or reason in DISPLAY_ONLY):
            reason = "corridor_recovery"
        return self.update(
            now,
            hit,
            tel.speed_mps,
            route.route_hash,
            cfg.voice_enabled and cfg.toll_voice_enabled,
            reason,
        )
