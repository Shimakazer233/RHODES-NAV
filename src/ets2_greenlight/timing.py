"""Traffic light timing verifier, cycle learner, and time-to-green estimator (Sections 5.2 & 2.1).

Key principles:
- Uses monotonic wall clock to verify that `time_remaining` decrements cleanly in real seconds.
- Detects frozen timers, unexpected jumps, or unconfirmed units/speeds.
- Observes per-intersection-group phase transitions:
    RED(2) -> GREEN(8) => direct_verified
    RED(2) -> ORANGE_TO_GREEN(4) -> GREEN(8) => red_yellow_verified (with measured transition duration)
- Spatial proximity fallback (<= 30m) enforces intersection/facing-direction (<= 35 deg) AND
  lamp-group constraints so adjacent/opposing approaches NEVER cross-contaminate calibration.
- Learns complete phase cycle durations (green, orange_to_red, red, orange_to_green) across
  cycles so Green Wave can verify >= 2 consistent full cycles before forecasting future windows.
- Persists verified per-intersection timing profiles locally (`data/verified_timings.json`).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
import uuid
import math
from pathlib import Path
from typing import Any

from .config import AppConfig
from .geometry import angle_between_xz_deg, semaphore_direction_xz
from .models import SemaphoreItem, TimingEstimate, TrafficLightState


@dataclass
class VerifiedIntersectionTiming:
    group_id: str
    mode: str  # "direct_verified" | "red_yellow_verified" | "unstable"
    orange_to_green_samples: list[float] = field(default_factory=list)
    direct_count: int = 0
    world_x: float | None = None
    world_z: float | None = None
    facing_x: float | None = None
    facing_z: float | None = None
    lamp_id: int | None = None
    # Full-cycle duration samples for Green Wave forecasting (Section 2.1.1)
    green_durations: list[float] = field(default_factory=list)
    orange_to_red_durations: list[float] = field(default_factory=list)
    red_durations: list[float] = field(default_factory=list)
    complete_cycles: int = 0
    cycle_unstable: bool = False

    @property
    def orange_to_green_sec(self) -> float | None:
        if not self.orange_to_green_samples:
            return None
        return sum(self.orange_to_green_samples) / len(self.orange_to_green_samples)

    @property
    def green_duration_sec(self) -> float | None:
        if not self.green_durations:
            return None
        return sum(self.green_durations) / len(self.green_durations)

    @property
    def orange_to_red_sec(self) -> float | None:
        if not self.orange_to_red_durations:
            return None
        return sum(self.orange_to_red_durations) / len(self.orange_to_red_durations)

    @property
    def red_duration_sec(self) -> float | None:
        if not self.red_durations:
            return None
        return sum(self.red_durations) / len(self.red_durations)

    @property
    def is_stable(self) -> bool:
        if self.mode == "direct_verified":
            return self.direct_count >= 1 and len(self.orange_to_green_samples) == 0
        if self.mode == "red_yellow_verified":
            if not self.orange_to_green_samples:
                return False
            avg = self.orange_to_green_sec or 0.0
            return all(abs(s - avg) <= 0.6 for s in self.orange_to_green_samples)
        return False

    @property
    def effective_complete_cycles(self) -> int:
        """Count verified full cycles including phases learned across separate sessions."""
        cross_session = min(len(self.green_durations), len(self.red_durations))
        return max(self.complete_cycles, cross_session)

    @property
    def is_cycle_consistent(self) -> bool:
        if self.cycle_unstable or not self.is_stable:
            return False
        if self.effective_complete_cycles < 1 or not self.green_durations or not self.red_durations:
            return False
        for arr in (self.green_durations, self.red_durations, self.orange_to_red_durations):
            if len(arr) >= 2:
                avg = sum(arr) / len(arr)
                if any(abs(x - avg) > max(1.0, avg * 0.08) for x in arr):
                    return False
        return True


@dataclass
class _LampTrack:
    group_id: str
    lamp_id: int
    last_mono: float
    last_state: int
    last_remaining: float
    last_rate: float | None = None
    rate_samples: list[float] = field(default_factory=list)
    frozen_since_mono: float | None = None
    otg_enter_mono: float | None = None
    otg_initial_rem: float | None = None
    last_jump_detected: bool = False
    # Phase entry tracking for complete-cycle verification
    phase_enter_mono: float | None = None
    phase_started_clean: bool = False
    cycle_has_green: bool = False
    cycle_has_red: bool = False


class TimingEstimator:
    """Tracks every visible semaphore's countdown semantics, transitions, and cycle durations."""

    def __init__(self, config: AppConfig, cache_path: Path | None = None) -> None:
        self.cfg = config
        self._cache_path = cache_path
        self._verified: dict[str, VerifiedIntersectionTiming] = {}
        self._tracks: dict[tuple[str, str], _LampTrack] = {}
        if cache_path is not None:
            self.load_cache(cache_path)

    def load_cache(self, path: Path) -> None:
        if not path.exists():
            return
        try:
            with path.open("r", encoding="utf-8") as fh:
                raw = json.load(fh)
            for gid, entry in raw.items():
                self._verified[gid] = VerifiedIntersectionTiming(
                    group_id=gid,
                    mode=str(entry.get("mode", "unstable")),
                    orange_to_green_samples=[float(x) for x in entry.get("orange_to_green_samples", [])],
                    direct_count=int(entry.get("direct_count", 0)),
                    world_x=float(entry["world_x"]) if entry.get("world_x") is not None else None,
                    world_z=float(entry["world_z"]) if entry.get("world_z") is not None else None,
                    facing_x=float(entry["facing_x"]) if entry.get("facing_x") is not None else None,
                    facing_z=float(entry["facing_z"]) if entry.get("facing_z") is not None else None,
                    lamp_id=int(entry["lamp_id"]) if entry.get("lamp_id") is not None else None,
                    green_durations=[float(x) for x in entry.get("green_durations", [])],
                    orange_to_red_durations=[float(x) for x in entry.get("orange_to_red_durations", [])],
                    red_durations=[float(x) for x in entry.get("red_durations", [])],
                    complete_cycles=int(entry.get("complete_cycles", 0)),
                    cycle_unstable=bool(entry.get("cycle_unstable", False)),
                )
        except Exception:
            self._verified.clear()

    def save_cache(self, path: Path | None = None) -> None:
        target = path or self._cache_path
        if target is None:
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        payload: dict[str, Any] = {gid: asdict(rec) for gid, rec in self._verified.items()}
        temp = target.with_name(f"{target.name}.{uuid.uuid4().hex}.tmp")
        try:
            with temp.open("x", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2)
            temp.replace(target)
        finally:
            temp.unlink(missing_ok=True)

    def register_verified_timing(
        self,
        group_id: str,
        *,
        mode: str,
        orange_to_green_sec: float | None = None,
        green_duration_sec: float | None = None,
        orange_to_red_sec: float | None = None,
        red_duration_sec: float | None = None,
        complete_cycles: int = 0,
        world_x: float | None = None,
        world_z: float | None = None,
        facing_x: float | None = None,
        facing_z: float | None = None,
        lamp_id: int | None = None,
    ) -> None:
        """Explicitly seed a verified timing profile for an intersection group (calibration/tests)."""
        g_list = [float(green_duration_sec)] * max(1, complete_cycles) if green_duration_sec is not None else []
        otr_list = [float(orange_to_red_sec)] * max(1, complete_cycles) if orange_to_red_sec is not None else []
        r_list = [float(red_duration_sec)] * max(1, complete_cycles) if red_duration_sec is not None else []
        if mode == "direct_verified":
            self._verified[group_id] = VerifiedIntersectionTiming(
                group_id=group_id,
                mode="direct_verified",
                direct_count=max(1, complete_cycles),
                world_x=world_x,
                world_z=world_z,
                facing_x=facing_x,
                facing_z=facing_z,
                lamp_id=lamp_id,
                green_durations=g_list,
                orange_to_red_durations=otr_list,
                red_durations=r_list,
                complete_cycles=complete_cycles,
            )
        elif mode == "red_yellow_verified" and orange_to_green_sec is not None:
            self._verified[group_id] = VerifiedIntersectionTiming(
                group_id=group_id,
                mode="red_yellow_verified",
                orange_to_green_samples=[float(orange_to_green_sec)],
                world_x=world_x,
                world_z=world_z,
                facing_x=facing_x,
                facing_z=facing_z,
                lamp_id=lamp_id,
                green_durations=g_list,
                orange_to_red_durations=otr_list,
                red_durations=r_list,
                complete_cycles=complete_cycles,
            )

    def reset_transient_tracks(self) -> None:
        """Clear live frame-to-frame tracks (e.g. after pause/teleport/disconnect), keeping verified table."""
        self._tracks.clear()

    def _profile_key(
        self,
        group_id: str,
        lamp_id: int | None,
        facing_x: float | None = None,
        facing_z: float | None = None,
    ) -> str:
        parts = [group_id]
        if lamp_id is not None:
            parts.append(f"L{lamp_id}")
        if facing_x is not None and facing_z is not None and math.hypot(facing_x, facing_z) > 1e-3:
            # Quantize facing direction into 8 octants (45 deg) so each approach is isolated
            octant = int(round(math.atan2(facing_x, facing_z) / (math.pi / 4.0))) % 8
            parts.append(f"D{octant}")
        return ":".join(parts)

    def get_verified_profile(
        self,
        group_id: str,
        world_x: float | None = None,
        world_z: float | None = None,
        *,
        facing_x: float | None = None,
        facing_z: float | None = None,
        lamp_id: int | None = None,
    ) -> VerifiedIntersectionTiming | None:
        # 1. Exact direction-and-lamp scoped key
        scoped_key = self._profile_key(group_id, lamp_id, facing_x, facing_z)
        direct = self._verified.get(scoped_key)
        if direct is not None and self._matches_constraints(
            direct, facing_x=facing_x, facing_z=facing_z, lamp_id=lamp_id
        ):
            return direct

        # 2. Legacy / test-seeded bare group_id key (only if constraints pass)
        if scoped_key != group_id:
            direct_gid = self._verified.get(group_id)
            if direct_gid is not None and self._matches_constraints(
                direct_gid, facing_x=facing_x, facing_z=facing_z, lamp_id=lamp_id
            ):
                return direct_gid

        # 2b. Unscoped group-id query (used by diagnostics/legacy callers without lamp/facing args)
        if lamp_id is None and facing_x is None and facing_z is None and world_x is None:
            prefix = f"{group_id}:"
            for k, prof in self._verified.items():
                if k.startswith(prefix):
                    return prof

        # 3. Constrained spatial fallback (<= 30m) requiring matching facing direction (<= 35 deg) & lamp_id!
        if world_x is not None and world_z is not None:
            best: VerifiedIntersectionTiming | None = None
            best_d = 30.0
            for prof in self._verified.values():
                if prof.world_x is None or prof.world_z is None:
                    continue
                # Never cross-match two explicitly different Prefab IDs
                if (
                    group_id.startswith("PF_")
                    and prof.group_id.startswith("PF_")
                    and prof.group_id.split(":")[0] != group_id.split(":")[0]
                ):
                    continue
                if not self._matches_constraints(prof, facing_x=facing_x, facing_z=facing_z, lamp_id=lamp_id):
                    continue
                d = math.hypot(world_x - prof.world_x, world_z - prof.world_z)
                if d <= best_d:
                    best_d = d
                    best = prof
            return best
        return None

    @staticmethod
    def _matches_constraints(
        prof: VerifiedIntersectionTiming,
        *,
        facing_x: float | None,
        facing_z: float | None,
        lamp_id: int | None,
    ) -> bool:
        if lamp_id is not None and prof.lamp_id is not None and prof.lamp_id != lamp_id:
            return False
        if (
            facing_x is not None
            and facing_z is not None
            and prof.facing_x is not None
            and prof.facing_z is not None
        ):
            ang = angle_between_xz_deg(facing_x, facing_z, prof.facing_x, prof.facing_z)
            if ang > 35.0:
                return False
        return True

    def _get_or_create_profile(
        self,
        group_id: str,
        world_x: float,
        world_z: float,
        facing_x: float,
        facing_z: float,
        lamp_id: int,
        initial_mode: str,
    ) -> VerifiedIntersectionTiming:
        rec = self.get_verified_profile(
            group_id,
            world_x,
            world_z,
            facing_x=facing_x,
            facing_z=facing_z,
            lamp_id=lamp_id,
        )
        if rec is None:
            pkey = self._profile_key(group_id, lamp_id, facing_x, facing_z)
            rec = VerifiedIntersectionTiming(
                group_id=pkey,
                mode=initial_mode,
                world_x=round(world_x, 1),
                world_z=round(world_z, 1),
                facing_x=round(facing_x, 4),
                facing_z=round(facing_z, 4),
                lamp_id=lamp_id,
            )
            self._verified[pkey] = rec
        else:
            # Backfill spatial/facing/lamp metadata on legacy cache entries once observed
            if rec.world_x is None or rec.world_z is None:
                rec.world_x = round(world_x, 1)
                rec.world_z = round(world_z, 1)
            if rec.facing_x is None:
                rec.facing_x = round(facing_x, 4)
                rec.facing_z = round(facing_z, 4)
            if rec.lamp_id is None:
                rec.lamp_id = lamp_id
        return rec

    def _record_direct_transition(
        self, group_id: str, world_x: float, world_z: float, fx: float, fz: float, lamp_id: int
    ) -> VerifiedIntersectionTiming:
        rec = self._get_or_create_profile(group_id, world_x, world_z, fx, fz, lamp_id, "direct_verified")
        if rec.mode in ("direct_verified", "learning"):
            rec.mode = "direct_verified"
            rec.direct_count += 1
        else:
            rec.mode = "unstable"
            rec.cycle_unstable = True
        return rec

    def _record_otg_transition(
        self,
        group_id: str,
        duration_sec: float,
        world_x: float,
        world_z: float,
        fx: float,
        fz: float,
        lamp_id: int,
    ) -> VerifiedIntersectionTiming | None:
        if not (0.2 <= duration_sec <= 10.0):
            return None
        rec = self._get_or_create_profile(group_id, world_x, world_z, fx, fz, lamp_id, "red_yellow_verified")
        if rec.mode in ("red_yellow_verified", "learning"):
            rec.mode = "red_yellow_verified"
            rec.orange_to_green_samples.append(round(duration_sec, 3))
            rec.orange_to_green_samples = rec.orange_to_green_samples[-8:]
            if not rec.is_stable:
                rec.mode = "unstable"
                rec.cycle_unstable = True
        else:
            rec.mode = "unstable"
            rec.cycle_unstable = True
        return rec

    def _record_phase_duration(
        self,
        rec: VerifiedIntersectionTiming,
        phase_state: int,
        duration_sec: float,
        completed_cycle: bool,
    ) -> None:
        if not (0.5 <= duration_sec <= 180.0):
            return
        dur = round(duration_sec, 2)
        if phase_state == TrafficLightState.GREEN:
            rec.green_durations.append(dur)
            rec.green_durations = rec.green_durations[-6:]
        elif phase_state == TrafficLightState.ORANGE_TO_RED:
            rec.orange_to_red_durations.append(dur)
            rec.orange_to_red_durations = rec.orange_to_red_durations[-6:]
        elif phase_state == TrafficLightState.RED:
            rec.red_durations.append(dur)
            rec.red_durations = rec.red_durations[-6:]
        if completed_cycle:
            rec.complete_cycles += 1
        if rec.is_stable and not rec.is_cycle_consistent and rec.effective_complete_cycles >= 2:
            rec.cycle_unstable = True

    def apply_map_timing_fallback(
        self,
        est: TimingEstimate,
        map_intervals: tuple[float, float, float, float] | None,
        map_profile_name: str = "",
    ) -> TimingEstimate:
        """Attach verified map-defined signal intervals as first-visit fallback with live cross-check.

        Never overrides live-learned consistent cycles, and rejects map timing immediately if the
        live countdown is frozen/jumping/abnormal or exceeds the declared phase duration.
        """
        if map_intervals is None or len(map_intervals) != 4:
            return est
        if est.transition_mode in ("frozen", "jump", "paused"):
            return est
        if est.decrement_rate is not None and not (0.65 <= est.decrement_rate <= 1.35):
            return est
        if est.cycle_consistent and est.cycle_verified_count >= self.cfg.greenwave_min_verified_cycles:
            est.timing_source = "live_learned"
            return est

        g, otr, r, otg = (float(x) for x in map_intervals)
        if not (4.0 <= g <= 90.0 and 0.0 <= otr <= 8.0 and 4.0 <= r <= 120.0 and 0.0 <= otg <= 6.0):
            return est

        # Live cross-check: live remaining seconds must not contradict map phase duration
        rem = est.raw_remaining_sec
        if not math.isfinite(rem) or rem < 0.0:
            return est
        if est.state == TrafficLightState.GREEN and rem > g + 1.5:
            return est
        if est.state == TrafficLightState.ORANGE_TO_RED and rem > max(otr, 1.0) + 1.5:
            return est
        if est.state == TrafficLightState.RED and rem > r + 1.5:
            return est
        if est.state == TrafficLightState.ORANGE_TO_GREEN and rem > max(otg, 2.0) + 1.5:
            return est

        # Prefer live-observed phase durations when already measured, filling missing phases from map
        est.green_duration_sec = est.green_duration_sec if est.green_duration_sec is not None else g
        est.orange_to_red_sec = est.orange_to_red_sec if est.orange_to_red_sec is not None else otr
        est.red_duration_sec = est.red_duration_sec if est.red_duration_sec is not None else r
        if est.transition_mode == "direct_verified":
            est.orange_to_green_sec = 0.0
        elif est.transition_mode == "red_yellow_verified" and est.orange_to_green_sec is not None:
            pass
        else:
            est.orange_to_green_sec = otg
        est.map_timing_available = True
        est.map_profile_name = map_profile_name
        est.timing_source = "map_profile"
        return est

    def observe(
        self,
        group_id: str,
        item: SemaphoreItem,
        now_mono: float,
        *,
        paused: bool = False,
    ) -> TimingEstimate:
        """Update per-lamp timing model and return current time-to-green & cycle estimate."""
        fx, fz = semaphore_direction_xz(
            item.qw, item.qx, item.qy, item.qz, axis=self.cfg.semaphore_facing_axis
        )
        key = (group_id, item.physical_key)
        track = self._tracks.get(key)

        if paused:
            if track is not None:
                track.last_mono = now_mono
                track.last_remaining = item.time_remaining
                track.frozen_since_mono = None
                track.phase_started_clean = False
            return TimingEstimate(
                lamp_id=item.lamp_id,
                group_id=group_id,
                state=item.state,
                raw_remaining_sec=item.time_remaining,
                eta_to_green_sec=None,
                timing_trusted=False,
                transition_mode="paused",
                reason="game_paused",
            )

        jump_detected = False
        frozen = False
        decrement_rate: float | None = None

        if track is None:
            track = _LampTrack(
                group_id=group_id,
                lamp_id=item.lamp_id,
                last_mono=now_mono,
                last_state=item.state,
                last_remaining=item.time_remaining,
                phase_enter_mono=now_mono,
                phase_started_clean=False,
            )
            if item.state == TrafficLightState.ORANGE_TO_GREEN:
                track.otg_enter_mono = now_mono
                track.otg_initial_rem = item.time_remaining
            self._tracks[key] = track
        else:
            dt = now_mono - track.last_mono
            if dt > 3.0:
                track.last_mono = now_mono
                track.last_state = item.state
                track.last_remaining = item.time_remaining
                track.rate_samples.clear()
                track.frozen_since_mono = None
                track.otg_enter_mono = now_mono if item.state == TrafficLightState.ORANGE_TO_GREEN else None
                track.last_jump_detected = False
                track.phase_enter_mono = now_mono
                track.phase_started_clean = False
                track.cycle_has_green = False
                track.cycle_has_red = False
            elif item.state != track.last_state:
                prev_state = track.last_state
                prev_dur = (
                    (now_mono - track.phase_enter_mono)
                    if (track.phase_started_clean and track.phase_enter_mono is not None)
                    else None
                )

                rec_updated: VerifiedIntersectionTiming | None = None
                if prev_state == TrafficLightState.RED and item.state == TrafficLightState.GREEN:
                    rec_updated = self._record_direct_transition(
                        group_id, item.world_x, item.world_z, fx, fz, item.lamp_id
                    )
                    if prev_dur is not None:
                        track.cycle_has_red = True
                        completed = track.cycle_has_green and track.cycle_has_red
                        self._record_phase_duration(rec_updated, TrafficLightState.RED, prev_dur, completed)
                        if completed:
                            track.cycle_has_green = False
                            track.cycle_has_red = False
                    self.save_cache()
                elif prev_state == TrafficLightState.RED and item.state == TrafficLightState.ORANGE_TO_GREEN:
                    track.otg_enter_mono = now_mono
                    track.otg_initial_rem = item.time_remaining
                    if prev_dur is not None:
                        track.cycle_has_red = True
                        prof = self._get_or_create_profile(
                            group_id, item.world_x, item.world_z, fx, fz, item.lamp_id, "learning"
                        )
                        self._record_phase_duration(prof, TrafficLightState.RED, prev_dur, False)
                        self.save_cache()
                elif prev_state == TrafficLightState.ORANGE_TO_GREEN and item.state == TrafficLightState.GREEN:
                    if track.otg_enter_mono is not None:
                        elapsed_otg = now_mono - track.otg_enter_mono
                        rec_updated = self._record_otg_transition(
                            group_id, elapsed_otg, item.world_x, item.world_z, fx, fz, item.lamp_id
                        )
                        if rec_updated is not None and track.cycle_has_green and track.cycle_has_red:
                            rec_updated.complete_cycles += 1
                            track.cycle_has_green = False
                            track.cycle_has_red = False
                        self.save_cache()
                    track.otg_enter_mono = None
                else:
                    track.otg_enter_mono = None
                    if prev_dur is not None and prev_state in (TrafficLightState.GREEN, TrafficLightState.ORANGE_TO_RED):
                        if prev_state == TrafficLightState.GREEN:
                            track.cycle_has_green = True
                        prof = self._get_or_create_profile(
                            group_id, item.world_x, item.world_z, fx, fz, item.lamp_id, "learning"
                        )
                        self._record_phase_duration(prof, prev_state, prev_dur, False)
                        self.save_cache()

                track.last_mono = now_mono
                track.last_state = item.state
                track.last_remaining = item.time_remaining
                track.frozen_since_mono = None
                track.last_jump_detected = False
                track.phase_enter_mono = now_mono
                track.phase_started_clean = True
            elif dt >= 0.05:
                d_rem = track.last_remaining - item.time_remaining
                if abs(d_rem) < 0.005:
                    if track.frozen_since_mono is None:
                        track.frozen_since_mono = track.last_mono
                    if (now_mono - track.frozen_since_mono) >= 0.8:
                        frozen = True
                else:
                    track.frozen_since_mono = None
                    if abs(d_rem - dt) > 1.5 or d_rem < -0.25:
                        jump_detected = True
                        track.phase_started_clean = False
                    else:
                        rate = d_rem / dt
                        track.last_rate = rate
                        track.rate_samples.append(rate)
                        if len(track.rate_samples) > 10:
                            track.rate_samples.pop(0)

                track.last_mono = now_mono
                track.last_remaining = item.time_remaining
                track.last_jump_detected = jump_detected

        if track.rate_samples:
            decrement_rate = sum(track.rate_samples) / len(track.rate_samples)

        rate_ok = decrement_rate is None or (0.65 <= decrement_rate <= 1.35)
        rate_confirmed = len(track.rate_samples) >= 1

        profile = self.get_verified_profile(
            group_id,
            item.world_x,
            item.world_z,
            facing_x=fx,
            facing_z=fz,
            lamp_id=item.lamp_id,
        )

        cycle_kwargs: dict[str, Any] = {}
        if profile is not None:
            eff_cycles = profile.effective_complete_cycles
            cycle_kwargs = {
                "cycle_verified_count": eff_cycles,
                "green_duration_sec": profile.green_duration_sec,
                "orange_to_red_sec": profile.orange_to_red_sec,
                "red_duration_sec": profile.red_duration_sec,
                "cycle_consistent": profile.is_cycle_consistent,
                "timing_source": "live_learned" if (profile.is_cycle_consistent and eff_cycles >= 1) else "live_unverified",
            }

        if frozen:
            return TimingEstimate(
                lamp_id=item.lamp_id,
                group_id=group_id,
                state=item.state,
                raw_remaining_sec=item.time_remaining,
                eta_to_green_sec=None,
                timing_trusted=False,
                transition_mode="frozen",
                decrement_rate=0.0,
                reason="remaining_timer_frozen",
                **cycle_kwargs,
            )

        if jump_detected:
            return TimingEstimate(
                lamp_id=item.lamp_id,
                group_id=group_id,
                state=item.state,
                raw_remaining_sec=item.time_remaining,
                eta_to_green_sec=None,
                timing_trusted=False,
                transition_mode="jump",
                decrement_rate=decrement_rate,
                reason="remaining_timer_jump_detected",
                **cycle_kwargs,
            )

        if not rate_ok:
            return TimingEstimate(
                lamp_id=item.lamp_id,
                group_id=group_id,
                state=item.state,
                raw_remaining_sec=item.time_remaining,
                eta_to_green_sec=None,
                timing_trusted=False,
                transition_mode="unverified",
                decrement_rate=decrement_rate,
                reason=f"abnormal_countdown_rate_{decrement_rate:.2f}",
                **cycle_kwargs,
            )

        if item.state not in (TrafficLightState.RED, TrafficLightState.ORANGE_TO_GREEN):
            return TimingEstimate(
                lamp_id=item.lamp_id,
                group_id=group_id,
                state=item.state,
                raw_remaining_sec=item.time_remaining,
                eta_to_green_sec=None,
                timing_trusted=rate_confirmed and item.state in (TrafficLightState.GREEN, TrafficLightState.ORANGE_TO_RED),
                transition_mode="non_red",
                decrement_rate=decrement_rate,
                reason="not_red_phase",
                **cycle_kwargs,
            )

        if item.state == TrafficLightState.ORANGE_TO_GREEN:
            return TimingEstimate(
                lamp_id=item.lamp_id,
                group_id=group_id,
                state=item.state,
                raw_remaining_sec=item.time_remaining,
                eta_to_green_sec=max(0.0, item.time_remaining),
                timing_trusted=rate_confirmed,
                transition_mode="in_orange_to_green",
                decrement_rate=decrement_rate,
                reason="in_orange_to_green_phase" if rate_confirmed else "awaiting_rate_confirmation",
                **cycle_kwargs,
            )

        # State is RED (2)
        if profile is not None and profile.is_stable:
            if profile.mode == "direct_verified":
                return TimingEstimate(
                    lamp_id=item.lamp_id,
                    group_id=group_id,
                    state=item.state,
                    raw_remaining_sec=item.time_remaining,
                    eta_to_green_sec=max(0.0, item.time_remaining),
                    timing_trusted=rate_confirmed,
                    transition_mode="direct_verified",
                    orange_to_green_sec=0.0,
                    decrement_rate=decrement_rate,
                    reason="ok_direct_verified" if rate_confirmed else "awaiting_rate_confirmation",
                    **cycle_kwargs,
                )
            if profile.mode == "red_yellow_verified" and profile.orange_to_green_sec is not None:
                otg = profile.orange_to_green_sec
                return TimingEstimate(
                    lamp_id=item.lamp_id,
                    group_id=group_id,
                    state=item.state,
                    raw_remaining_sec=item.time_remaining,
                    eta_to_green_sec=max(0.0, item.time_remaining + otg),
                    timing_trusted=rate_confirmed,
                    transition_mode="red_yellow_verified",
                    orange_to_green_sec=otg,
                    decrement_rate=decrement_rate,
                    reason="ok_red_yellow_verified" if rate_confirmed else "awaiting_rate_confirmation",
                    **cycle_kwargs,
                )

        if profile is not None and profile.mode == "unstable":
            return TimingEstimate(
                lamp_id=item.lamp_id,
                group_id=group_id,
                state=item.state,
                raw_remaining_sec=item.time_remaining,
                eta_to_green_sec=None,
                timing_trusted=False,
                transition_mode="unverified",
                decrement_rate=decrement_rate,
                reason="transition_duration_unstable",
                **cycle_kwargs,
            )

        if self.cfg.strict_transition_verification:
            return TimingEstimate(
                lamp_id=item.lamp_id,
                group_id=group_id,
                state=item.state,
                raw_remaining_sec=item.time_remaining,
                eta_to_green_sec=None,
                timing_trusted=False,
                transition_mode="unverified",
                decrement_rate=decrement_rate,
                reason="unverified_first_visit_waiting_cycle",
                **cycle_kwargs,
            )

        return TimingEstimate(
            lamp_id=item.lamp_id,
            group_id=group_id,
            state=item.state,
            raw_remaining_sec=item.time_remaining,
            eta_to_green_sec=max(0.0, item.time_remaining),
            timing_trusted=rate_confirmed,
            transition_mode="unverified_estimate",
            decrement_rate=decrement_rate,
            reason="non_strict_raw_remaining_estimate",
            **cycle_kwargs,
        )
