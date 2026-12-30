"""Tests for cross-session timing persistence, map signal profile timing, and minimalist Driving HUD."""

from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ets2_greenlight.config import AppConfig
from ets2_greenlight.driving_hud import (
    HUD_MUTED,
    evaluate_hud_visibility,
    format_minimal_countdown,
    format_minimal_greenwave,
    format_minimal_multiphase,
    is_gray_advance_preview_slot,
    is_multi_phase_preview_slot,
)
from ets2_greenlight.green_wave import build_green_windows_from_slot
from ets2_greenlight.models import (
    AnnounceDecision,
    ChannelStatus,
    DirectionHint,
    EngineFrame,
    GreenWaveAdvice,
    PreviewSlot,
    PreviewState,
    RouteSnapshot,
    SemaphoreItem,
    SemaphoreKind,
    SemaphoreSnapshot,
    TargetMatchResult,
    TelemetrySnapshot,
    TrafficLightState,
)
from ets2_greenlight.scs_map_parser import (
    is_sane_traffic_light_intervals,
    parse_semaphore_profiles_sii,
    resolve_semaphore_profile_timing,
)
from ets2_greenlight.timing import TimingEstimator


def _make_sem(state: int, rem: float, *, x: float = 0.0, z: float = -50.0, lamp_id: int = 0) -> SemaphoreItem:
    return SemaphoreItem(
        slot_index=0,
        lamp_id=lamp_id,
        kind=SemaphoreKind.TRAFFIC_LIGHT,
        state=state,
        time_remaining=rem,
        local_x=x,
        local_y=0.0,
        local_z=z,
        cx=0,
        cz=0,
        world_x=x,
        world_y=0.0,
        world_z=z,
        qw=1.0,
        qx=0.0,
        qy=0.0,
        qz=0.0,
    )


class TestTimingPersistenceAndMapProfiles(unittest.TestCase):
    def test_cross_session_phase_persistence_accumulates_full_cycles(self) -> None:
        cfg = AppConfig()
        with tempfile.TemporaryDirectory() as td:
            cache_file = Path(td) / "timings.json"

            # Session 1: arrive mid-GREEN, observe full ORANGE_TO_RED (2s) + full RED (23s) -> GREEN, then drive away
            t1 = TimingEstimator(cfg, cache_path=cache_file)
            t1.observe("PF_1001", _make_sem(TrafficLightState.GREEN, 0.5), 1.0)
            for s in range(2):
                t1.observe("PF_1001", _make_sem(TrafficLightState.ORANGE_TO_RED, 2.0 - s), 1.5 + s)
            for s in range(23):
                t1.observe("PF_1001", _make_sem(TrafficLightState.RED, 23.0 - s), 3.5 + s)
            t1.observe("PF_1001", _make_sem(TrafficLightState.GREEN, 15.0), 26.5)
            t1.save_cache()

            # Session 2: reload cache under corridor IX_* key, arrive mid-RED, observe full GREEN (15s) -> ORANGE_TO_RED
            t2 = TimingEstimator(cfg, cache_path=cache_file)
            t2.observe("IX_0_-50", _make_sem(TrafficLightState.RED, 0.5), 100.0)
            for s in range(15):
                t2.observe("IX_0_-50", _make_sem(TrafficLightState.GREEN, 15.0 - s), 100.5 + s)
            est = t2.observe("IX_0_-50", _make_sem(TrafficLightState.ORANGE_TO_RED, 2.0), 115.5)

            self.assertEqual(est.cycle_verified_count, 1)
            self.assertTrue(est.cycle_consistent)
            self.assertAlmostEqual(est.green_duration_sec or 0.0, 15.0, places=1)
            self.assertAlmostEqual(est.red_duration_sec or 0.0, 23.0, places=1)
            self.assertEqual(est.timing_source, "live_learned")

    def test_semaphore_profile_sii_parser_inheritance_and_barrier_rejection(self) -> None:
        sample_sii = """
        tr_semaphore_profile : tr_sem_prof.2ph {
            interval[]: (15.0, 2.0, 23.0, 2.0)
        }
        tr_semaphore_profile : tr_sem_prof.2ph.netherlands {
            inherited: tr_sem_prof.2ph
            interval[]: (15.0, 2.0, 23.0, 0.0)
        }
        tr_semaphore_profile : tr_sem_prof.2ph.luxembourg {
            inherited: tr_sem_prof.2ph
        }
        tr_semaphore_profile : tr_sem_prof.bridge_bad {
            interval[0]: (150.0, 150.0, 45.0, 45.0)
        }
        """
        profs = parse_semaphore_profiles_sii(sample_sii)
        nl = resolve_semaphore_profile_timing(profs, "2ph", "netherlands", 0)
        lux = resolve_semaphore_profile_timing(profs, "2ph", "luxembourg", 0)
        bad = resolve_semaphore_profile_timing(profs, "bridge_bad", "", 0)

        self.assertEqual(nl, ("2ph.netherlands", (15.0, 2.0, 23.0, 0.0)))
        self.assertEqual(lux, ("2ph", (15.0, 2.0, 23.0, 2.0)))
        self.assertIsNone(bad)
        self.assertFalse(is_sane_traffic_light_intervals((150.0, 150.0, 45.0, 45.0)))

    def test_map_timing_enables_first_visit_green_wave_and_rejects_live_mismatch(self) -> None:
        cfg = AppConfig(greenwave_use_map_timing=True, greenwave_min_verified_cycles=2)
        est_mgr = TimingEstimator(cfg)

        # First-ever visit to a RED light with rem=18s, countdown decrementing cleanly
        est_mgr.observe("PF_999", _make_sem(TrafficLightState.RED, 19.0), 10.0)
        est = est_mgr.observe("PF_999", _make_sem(TrafficLightState.RED, 18.0), 11.0)
        self.assertFalse(est.cycle_consistent)

        # Attach matching map timing (15, 2, 23, 0) -> should unlock first-visit Green Wave window!
        est = est_mgr.apply_map_timing_fallback(est, (15.0, 2.0, 23.0, 0.0), "2ph.netherlands")
        self.assertTrue(est.map_timing_available)
        self.assertEqual(est.timing_source, "map_profile")

        slot = PreviewSlot(
            role="current",
            intersection_id="PF_999",
            direction_label=DirectionHint.STRAIGHT.value,
            distance_m=240.0,
            distance_error_m=4.5,
            state=TrafficLightState.RED,
            raw_remaining_sec=18.0,
            available=True,
            timing_snapshot=est,
        )
        windows, reason = build_green_windows_from_slot(slot, cfg)
        self.assertEqual(reason, "ok")
        self.assertEqual(len(windows), 1)
        self.assertAlmostEqual(windows[0].start_sec, 19.0, places=2)  # 18 + 0 + 1.0 margin
        self.assertAlmostEqual(windows[0].end_sec, 31.0, places=2)    # 18 + 0 + 15 - 2.0 margin

        # Now test live mismatch: live says RED 41.0s while map says red=23.0s -> MUST reject!
        est_mgr2 = TimingEstimator(cfg)
        est_mgr2.observe("PF_BAD", _make_sem(TrafficLightState.RED, 42.0), 10.0)
        est_bad = est_mgr2.observe("PF_BAD", _make_sem(TrafficLightState.RED, 41.0), 11.0)
        est_bad = est_mgr2.apply_map_timing_fallback(est_bad, (15.0, 2.0, 23.0, 0.0), "2ph.netherlands")
        self.assertFalse(est_bad.map_timing_available)


class TestMinimalistDrivingHudLogic(unittest.TestCase):
    def _make_frame(
        self,
        *,
        online: bool = True,
        has_light: bool = True,
        state: int = TrafficLightState.RED,
        dist_m: float = 180.0,
        rem_sec: float = 14.0,
        gw_active: bool = True,
    ) -> EngineFrame:
        tel = TelemetrySnapshot(
            timestamp_mono=10.0,
            status=ChannelStatus.ONLINE if online else ChannelStatus.OFFLINE,
            sdk_active=online,
            heartbeat_alive=online,
            speed_kmh=42.0 if online else 0.0,
            speed_mps=42.0 / 3.6 if online else 0.0,
            speed_limit_mps=50.0 / 3.6,
        )
        slot_a = PreviewSlot(
            role="current",
            intersection_id="PF_1" if has_light else None,
            direction_label=DirectionHint.STRAIGHT.value,
            distance_m=dist_m if has_light else None,
            state=state if has_light else None,
            raw_remaining_sec=rem_sec if has_light else None,
            available=has_light,
        )
        gw = GreenWaveAdvice(
            active=gw_active,
            scope="ab" if gw_active else "none",
            action="decelerate_to" if gw_active else "none",
            recommended_kmh=40 if gw_active else None,
            display_min_kmh=38 if gw_active else None,
            display_max_kmh=44 if gw_active else None,
        )
        return EngineFrame(
            timestamp_mono=10.0,
            session_id="test",
            frame_seq=1,
            telemetry=tel,
            semaphores=SemaphoreSnapshot(timestamp_mono=10.0, status=ChannelStatus.ONLINE),
            route=RouteSnapshot(timestamp_mono=10.0, status=ChannelStatus.ONLINE),
            match=TargetMatchResult(),
            timing=None,
            preview=PreviewState(current=slot_a),
            decision=AnnounceDecision(state_name="OBSERVING"),
            green_wave=gw,
        )

    def test_visibility_distance_threshold_hysteresis_grace_and_edit_mode(self) -> None:
        cfg = AppConfig(hud_show_distance_m=300.0, hud_auto_hide=True)

        # Far light (360m > 300m) -> hidden
        fr_far = self._make_frame(dist_m=360.0)
        vis, last_t = evaluate_hud_visibility(
            fr_far, cfg, edit_mode=False, currently_visible=False, now_mono=10.0, last_relevant_mono=None
        )
        self.assertFalse(vis)

        # Enters threshold (280m <= 300m) -> visible
        fr_near = self._make_frame(dist_m=280.0)
        vis, last_t = evaluate_hud_visibility(
            fr_near, cfg, edit_mode=False, currently_visible=False, now_mono=11.0, last_relevant_mono=last_t
        )
        self.assertTrue(vis)

        # Slight fluctuation to 315m (within +25m hysteresis) -> stays visible
        fr_hyst = self._make_frame(dist_m=315.0)
        vis, last_t = evaluate_hud_visibility(
            fr_hyst, cfg, edit_mode=False, currently_visible=True, now_mono=11.5, last_relevant_mono=last_t
        )
        self.assertTrue(vis)

        # Light disappears -> grace holds for < 1.2s, then hides after >= 1.2s
        fr_none = self._make_frame(has_light=False)
        vis_grace, last_t = evaluate_hud_visibility(
            fr_none, cfg, edit_mode=False, currently_visible=True, now_mono=12.0, last_relevant_mono=last_t
        )
        self.assertTrue(vis_grace)

        vis_hide, last_t = evaluate_hud_visibility(
            fr_none, cfg, edit_mode=False, currently_visible=True, now_mono=13.5, last_relevant_mono=last_t
        )
        self.assertFalse(vis_hide)

        # Edit mode always stays visible even offline with no light
        fr_off = self._make_frame(online=False, has_light=False)
        vis_edit, _ = evaluate_hud_visibility(
            fr_off, cfg, edit_mode=True, currently_visible=False, now_mono=20.0, last_relevant_mono=None
        )
        self.assertTrue(vis_edit)

    def test_minimal_hud_formatting_and_config_validation(self) -> None:
        fr = self._make_frame(dist_m=150.0, rem_sec=12.4, gw_active=True)
        self.assertEqual(format_minimal_countdown(fr.preview.current), "12s")
        # V2 change reason: HUD now renders a continuous speed interval + direction arrow
        # instead of highlighting a single numeric target speed ("建议 40 km/h").
        self.assertEqual(format_minimal_greenwave(fr), "连续绿波 · ↓ 38–44 km/h")

        cfg = AppConfig(hud_x=120, hud_y=80, hud_scale=1.15, hud_opacity=0.80, hud_show_distance_m=350.0)
        cfg.validate()

    def test_driving_hud_tk_instantiation_and_render_smoke(self) -> None:
        from ets2_greenlight.engine import CoreEngine
        from ets2_greenlight.ui import GreenLightWindow

        with tempfile.TemporaryDirectory() as td:
            cfg = AppConfig(recording_enabled=False, timing_cache_path=str(Path(td) / "t.json"))
            orig_save = cfg.save
            cfg.save = lambda path=None: orig_save(Path(td) / "cfg.json")  # type: ignore[method-assign]
            eng = CoreEngine(cfg, dry_run_audio=True, enable_recording=False, auto_detect_env=False)
            win = GreenLightWindow(eng, cfg)
            try:
                win.root.update()
                win.driving_hud.activate(edit_mode=True)
                win.root.update()
                self.assertTrue(win.driving_hud.is_active)
                self.assertTrue(win.driving_hud.is_edit_mode)
                win.driving_hud.set_edit_mode(False)
                self.assertFalse(win.driving_hud.is_edit_mode)

                fr = self._make_frame(dist_m=165.0, rem_sec=14.0, gw_active=True)
                win.driving_hud.update_frame(fr, 10.0)
                win.root.update()
                self.assertEqual(win.driving_hud._time_lbl.cget("text"), "14s")
                self.assertIn("165m", win.driving_hud._dir_dist_lbl.cget("text"))
                # V2 change reason: HUD shows interval "38–44 km/h" with direction arrow instead of single target "40 km/h".
                self.assertIn("38–44 km/h", win.driving_hud._gw_lbl.cget("text"))
                # Compact footprint check (< 360px wide, < 180px tall at 1.0x scale)
                self.assertLess(win.driving_hud.win.winfo_reqwidth(), 360)
                self.assertLess(win.driving_hud.win.winfo_reqheight(), 180)
                win.driving_hud.deactivate()
            finally:
                win._on_close()

    def test_multiphase_neutral_and_far_gray_advance_preview_and_system_notice(self) -> None:
        from ets2_greenlight.engine import CoreEngine
        from ets2_greenlight.map_builder import DetectedEts2Env
        from ets2_greenlight.ui import GreenLightWindow

        cfg = AppConfig(hud_show_distance_m=700.0, hud_auto_hide=True)

        # 1. Multi-phase neutral slot: visible on HUD within 700m, neutral formatting, NO green wave
        fr_mp = self._make_frame(dist_m=215.0, gw_active=False)
        fr_mp.preview.current = PreviewSlot(
            role="current",
            intersection_id="PF_MP",
            direction_label=DirectionHint.UNKNOWN.value,
            distance_m=215.0,
            state=None,
            state_text="多方向分灯",
            icon="◈",
            phase_summary=["●红灯(14s)", "●绿灯(9s)"],
            available=True,
            lane_uncertain=True,
            reason="multiple_live_phases",
        )
        self.assertTrue(is_multi_phase_preview_slot(fr_mp.preview.current))
        vis_mp, _ = evaluate_hud_visibility(
            fr_mp, cfg, edit_mode=False, currently_visible=False, now_mono=10.0, last_relevant_mono=None
        )
        self.assertTrue(vis_mp)
        self.assertIn("多相位分灯", format_minimal_multiphase(fr_mp.preview.current))

        # 2. Far-distance gray advance preview (route_indexed signalized intersection awaiting live SHM)
        fr_gray_in = self._make_frame(dist_m=580.0, has_light=False, gw_active=False)
        fr_gray_in.preview = PreviewState(
            route_mode="route_indexed",
            current=PreviewSlot(
                role="current",
                intersection_id="PF_FAR",
                direction_label=DirectionHint.LEFT.value,
                distance_m=580.0,
                state=None,
                state_text="暂无实时灯色",
                icon="○",
                available=False,
                reason="no_live_semaphore_for_intersection",
            ),
        )
        self.assertTrue(is_gray_advance_preview_slot(fr_gray_in.preview.current, fr_gray_in.preview.route_mode))
        vis_gray_in, _ = evaluate_hud_visibility(
            fr_gray_in, cfg, edit_mode=False, currently_visible=False, now_mono=10.0, last_relevant_mono=None
        )
        self.assertTrue(vis_gray_in)

        # Beyond 700m -> hidden!
        fr_gray_far = self._make_frame(dist_m=760.0, has_light=False, gw_active=False)
        fr_gray_far.preview = PreviewState(
            route_mode="route_indexed",
            current=PreviewSlot(
                role="current",
                intersection_id="PF_FAR",
                direction_label=DirectionHint.LEFT.value,
                distance_m=760.0,
                state=None,
                available=False,
                reason="no_live_semaphore_for_intersection",
            ),
        )
        vis_gray_far, _ = evaluate_hud_visibility(
            fr_gray_far, cfg, edit_mode=False, currently_visible=False, now_mono=10.0, last_relevant_mono=None
        )
        self.assertFalse(vis_gray_far)

        # 3. System notice keeps HUD visible even when no light is present
        fr_empty = self._make_frame(has_light=False, gw_active=False)
        vis_notice, _ = evaluate_hud_visibility(
            fr_empty,
            cfg,
            edit_mode=False,
            currently_visible=False,
            now_mono=10.0,
            last_relevant_mono=None,
            status_notice="地图索引后台重建 45%",
        )
        self.assertTrue(vis_notice)

        # 4. Render smoke for multi-phase neutral + gray advance + auto-rebuild check
        with tempfile.TemporaryDirectory() as td:
            tcfg = AppConfig(
                recording_enabled=False,
                timing_cache_path=str(Path(td) / "t.json"),
                map_index_path=str(Path(td) / "missing.sqlite"),
                hud_show_distance_m=700.0,
                first_run_completed=True,
            )
            orig_save = tcfg.save
            tcfg.save = lambda path=None: orig_save(Path(td) / "cfg.json")  # type: ignore[method-assign]
            eng = CoreEngine(tcfg, dry_run_audio=True, enable_recording=False, auto_detect_env=False)
            # Simulate detected valid ETS2 dir with stale/missing map index -> needs_map_index_rebuild() must be True
            eng.detected_env = DetectedEts2Env(game_dir=Path(td))
            needed, reason = eng.needs_map_index_rebuild()
            self.assertTrue(needed)
            self.assertIn("missing", reason)
            # Prevent actual rebuild in smoke test
            eng.detected_env = None

            win = GreenLightWindow(eng, tcfg, allow_first_run_wizard=False)
            try:
                win.driving_hud.activate(edit_mode=False)
                win.driving_hud.update_frame(fr_gray_in, 10.0)
                win.root.update()
                self.assertEqual(win.driving_hud._time_lbl.cget("text"), "预告")
                self.assertIn("580m", win.driving_hud._dir_dist_lbl.cget("text"))
                self.assertEqual(win.driving_hud._accent_bar.cget("bg"), HUD_MUTED)

                win.driving_hud.update_frame(fr_mp, 11.0)
                win.root.update()
                self.assertEqual(win.driving_hud._time_lbl.cget("text"), "分灯")
                self.assertIn("多相位分灯", win.driving_hud._gw_lbl.cget("text"))
                self.assertEqual(win.driving_hud._accent_bar.cget("bg"), HUD_MUTED)
                win.driving_hud.deactivate()
            finally:
                win._on_close()


if __name__ == "__main__":
    unittest.main()
