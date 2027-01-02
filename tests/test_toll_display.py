"""Toll HUD continuity and hard rejection during a directed approach."""

import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ets2_greenlight.config import AppConfig
from ets2_greenlight.driving_hud import TollHudOverlay
from ets2_greenlight.models import ChannelStatus, RouteNode, RouteSnapshot, TelemetrySnapshot, TollAdvice
from ets2_greenlight.toll import TollController
from ets2_greenlight.toll_index import Approach, Road, TollIndex


class TollDisplayTests(unittest.TestCase):
    def setUp(self):
        self.audio = Mock(busy=False)
        self.recorder = Mock()
        self.controller = TollController(threading.RLock(), Mock(), self.audio, Mock(), self.recorder)
        self.config = AppConfig(toll_enabled=True, toll_voice_enabled=True)
        self.route = RouteSnapshot(
            0, ChannelStatus.ONLINE, [RouteNode(uid, 0, 0) for uid in (1, 2, 3)], "route"
        )
        self.arbiter = Mock(global_block_reason="")
        self.arbiter.toll_corridor_blocked.return_value = False
        self.index = TollIndex()
        self.index.reset_pose()
        self.index.get_node_xyz = Mock(return_value=(0, 0, 0))
        self.index.get_directional_road_attrs = Mock(return_value=(4, 2, 0, 500, 0))
        self.index.line = Mock(return_value=[object()])
        self.index.nearby = Mock(return_value=[])
        self.index.scan = Mock()
        self.index._project_truck_route_window = Mock()
        self.controller.store.ensure = Mock(return_value=self.index)
        self.station = ((9,), 10, 0, 1)
        self.tick = 0
        self.speed = 20

    def frame(self, lat=11.9, angle=6, *, height=0, branch="", blocked="", isolated=False):
        self.tick += 1
        now = self.tick / 10
        distance = 400 - self.speed * now
        tel = TelemetrySnapshot(
            now, ChannelStatus.ONLINE, sdk_active=True, heartbeat_alive=True, speed_mps=self.speed,
            world_x=lat, world_y=height, world_z=distance,
        )
        self.index._project_truck_route_window.return_value = SimpleNamespace(
            best_abs_idx=0, best_local_i=0, best_lat=lat, best_ang=angle, error_reason="",
            proj_t=1 - distance / 500, coords=[(0, 1), (1, 2)], in_untrusted_sector=isolated,
        )
        self.index.scan.return_value = (Approach(self.station, 1, distance, True, blocked, branch), blocked)
        advice = self.controller.step(now, tel, self.route, self.config, None, None, self.arbiter)
        if advice.show:
            self.assertTrue(self.controller.presented(advice.token, True))
        return advice

    def start_voice(self, frames=6):
        for _ in range(frames):
            advice = self.frame()
        callbacks = self.audio.trigger_async.call_args.kwargs
        callbacks["on_start"](self.tick / 10, "test")
        return advice, callbacks

    def approach(self):
        advice, callbacks = self.start_voice(15)
        self.assertTrue(advice.show)
        callbacks["on_done"](SimpleNamespace(preempted=False, reason="ok"))
        return advice.token

    def events(self):
        return [call.args[1]["event"] for call in self.recorder.write_event.call_args_list]

    def assert_aborted(self, reason):
        self.assertFalse(self.controller.playing)
        self.assertIsNone(self.controller.audio_gap)
        self.audio.cancel_by_tag.assert_called_once_with("toll", abort_active=True)
        events = [call.args[1] for call in self.recorder.write_event.call_args_list]
        self.assertEqual([e["reason"] for e in events if e["event"] == "cancel_active"], [reason])

    @patch("ets2_greenlight.driving_hud.apply_win32_overlay_styles")
    @patch("ets2_greenlight.driving_hud.show_win32_no_activate")
    def test_negative_speed_anchor_keeps_toll_icon_on_screen(self, show_window, apply_styles):
        speed = Mock(cfg=AppConfig(toll_enabled=True, speed_hud_x=1490, speed_hud_y=-1, hud_scale=1.2))
        speed.root.winfo_screenwidth.return_value = 1920
        speed.root.winfo_screenheight.return_value = 1080
        speed.win.winfo_rootx.return_value = 1490
        speed._s.side_effect = lambda size: round(1.2 * size)
        with patch("ets2_greenlight.driving_hud.tk"):
            hud = TollHudOverlay(speed, Mock(return_value=True))
        hud.scale = 1.2
        hud.win.reset_mock()
        hud.win.winfo_reqwidth.return_value = 150
        hud.win.winfo_reqheight.return_value = 70
        advice = TollAdvice(show=True, token=7, distance_m=560)
        for mapped, top, geometry in (
            (False, -1, "+1436+0"), (True, -1, "+1328+0"),
            (True, 40, "+1328+40"), (True, 1040, "+1328+1010"),
        ):
            speed._window_mapped = mapped
            speed.win.winfo_rooty.return_value = top
            hud.update(advice)
            hud.win.geometry.assert_called_with(geometry)
        self.assertEqual(speed.cfg.speed_hud_y, -1)
        hud.win.withdraw.assert_not_called()
        hud.presented.assert_called_once_with(7, True)
        show_window.assert_called_once()
        apply_styles.assert_called_once()

    def test_inflight_voice_recovers_without_hud_or_resubmission(self):
        for drift in (dict(height=2.05), dict(lat=12.05)):
            with self.subTest(drift=drift):
                self.setUp()
                advice, callbacks = self.start_voice()
                self.assertFalse(advice.show)
                self.assertFalse(self.frame(**drift).show)
                for reason in ("reacquiring", "reacquiring", "ready"):
                    advice = self.frame()
                    self.assertEqual(advice.reason, reason)
                    self.assertFalse(advice.show)
                self.audio.cancel_by_tag.assert_not_called()
                callbacks["on_done"](SimpleNamespace(preempted=False, reason="ok"))
                self.assertEqual(self.events(), ["queue", "start", "audio_hold", "audio_recovered", "done"])
                self.audio.trigger_async.assert_called_once()

    def test_suspended_icon_uses_three_new_fixes_and_keeps_spoken_lock(self):
        for height, expected in ((None, "cold"), (2.05, "reacquiring")):
            with self.subTest(height=height):
                self.setUp()
                old_token = self.approach()
                self.assertFalse(self.frame(height=height).show)
                self.assertFalse(self.controller.presented(old_token, True))
                for _ in range(2):
                    advice = self.frame()
                    self.assertEqual(advice.reason, expected)
                    self.assertFalse(advice.show)
                self.assertTrue(self.frame().show)
                self.assertEqual(self.events().count("resume"), 1)
                self.audio.trigger_async.assert_called_once()

    def test_height_suspension_and_hud_callbacks_are_independent_of_active_audio(self):
        advice, callbacks = self.start_voice(15)
        self.assertFalse(self.frame(height=2.05).show)
        for _ in range(3):
            resumed = self.frame()
        self.assertTrue(resumed.show)
        self.assertFalse(self.controller.presented(advice.token, False))
        self.assertTrue(self.controller.visible)
        self.assertFalse(self.controller.presented(resumed.token, False))
        self.assertTrue(self.frame().show)
        self.audio.cancel_by_tag.assert_not_called()
        callbacks["on_done"](SimpleNamespace(preempted=False, reason="ok"))
        self.assertEqual(self.events().count("resume"), 2)
        self.assertEqual(self.events().count("done"), 1)
        self.audio.trigger_async.assert_called_once()

    def test_hud_reconfirmation_failure_cannot_cancel_valid_audio(self):
        advice, callbacks = self.start_voice(15)
        self.controller.presented(advice.token, False)
        self.controller.progress += 3  # Inconsistent travel revokes the icon.
        self.assertFalse(self.frame().show)
        self.assertIsNone(self.controller.display_gap)
        self.audio.cancel_by_tag.assert_not_called()
        callbacks["on_done"](SimpleNamespace(preempted=False, reason="ok"))
        self.assertEqual(self.events().count("done"), 1)

    def test_missing_fixes_do_not_renew_deadline_or_override_vetoes(self):
        for failure in ("timeout", "competing", "untrusted", "branch", "jump"):
            with self.subTest(failure=failure):
                self.setUp()
                self.approach()
                self.frame(height=None)
                if failure == "timeout":
                    for _ in range(29):
                        self.frame(height=None)
                elif failure == "competing":
                    self.index.nearby.return_value = [Road((8, 9), (13, 0, 500), (13, 0, 0))]
                    self.assertEqual(self.frame().reason, "competing")
                    self.index.nearby.return_value = []
                elif failure == "untrusted":
                    self.frame(isolated=True)
                elif failure == "branch":
                    for _ in range(3):
                        self.frame(blocked="branch_conflict")
                else:
                    self.frame(lat=1, height=None)
                self.assertFalse(any(self.frame().show for _ in range(20)))
                self.assertNotIn("resume", self.events())

    def test_changed_intermediate_uid_invalidates_gap_even_with_same_route_hash(self):
        self.route.nodes.extend(RouteNode(uid, 0, 0) for uid in (4, 5, 6, 7))
        self.start_voice(15)
        self.frame(height=2.05)
        self.route.nodes[4] = RouteNode(99, 0, 0)
        self.assertFalse(any(self.frame().show for _ in range(20)))
        self.assert_aborted("rerouted")
        self.audio.trigger_async.assert_called_once()

    def test_falling_grade_requires_smooth_residual_and_a_bounded_existing_lock(self):
        self.approach()
        self.index.get_node_xyz.side_effect = {1: (0, 5, 500), 2: (0, 0, 0)}.__getitem__

        def descent(residual):
            distance = 400 - self.speed * (self.tick + 1) / 10
            return self.frame(height=distance / 100 + residual)

        self.assertTrue(descent(-1.95).show)
        held = descent(-2.05)
        self.assertEqual(held.reason, "grade_drift")
        self.assertTrue(held.show)
        for _ in range(3):
            self.assertTrue(descent(-1.95).show)
        self.assertEqual(self.events().count("confirmed"), 1)
        for _ in range(16):
            held = descent(-2.05)
        self.assertFalse(held.show)
        self.assertEqual(descent(-2.51).reason, "height")
        self.assertFalse(any(descent(0).show for _ in range(20)))
        self.audio.trigger_async.assert_called_once()

    def test_display_hold_ends_by_distance_at_high_speed(self):
        self.speed = 40
        self.approach()
        for _ in range(10):
            self.assertTrue(self.frame(12.1, 2).show)
        self.assertFalse(self.frame(12.1, 2).show)
        self.assertEqual(self.events().count("hide"), 1)

    def test_display_hold_keeps_playing_and_preemption_is_final(self):
        _, callbacks = self.start_voice(15)
        self.assertTrue(self.frame(12.05, 3).show)
        self.audio.cancel_by_tag.assert_not_called()
        callbacks["on_done"](SimpleNamespace(preempted=True, reason="preempted"))
        self.assertIsNone(self.controller.audio_gap)
        for _ in range(5):
            self.frame()
        self.assertEqual(self.events().count("preempt"), 1)
        self.assertNotIn("cancel_active", self.events())
        self.audio.trigger_async.assert_called_once()

    def test_height_drift_never_authorizes_a_new_clip_or_icon(self):
        for _ in range(20):
            self.assertFalse(self.frame(height=2.05).show)
        self.audio.trigger_async.assert_not_called()
        self.index.scan.assert_not_called()

    def test_queued_audio_still_requires_strict_position(self):
        for _ in range(6):
            self.frame()
        callbacks = self.audio.trigger_async.call_args.kwargs
        self.assertIsNotNone(self.controller.request)
        self.assertEqual(self.frame(height=2.05).reason, "height")
        self.assertFalse(callbacks["recheck_fn"]())
        callbacks["on_start"](0.8, "stale")
        self.assertFalse(self.controller.current.spoken)
        self.assertNotIn("audio_hold", self.events())

    def test_high_speed_drift_expires_by_distance_before_one_second(self):
        self.speed = 40
        self.start_voice()
        for _ in range(7):
            self.frame(height=2.05)
        self.assertTrue(self.controller.playing)
        self.frame(height=2.05)
        self.assert_aborted("audio_hold_expired")

    def test_height_drift_still_hides_hud_and_has_a_time_limit(self):
        self.start_voice(15)
        for _ in range(9):
            self.assertFalse(self.frame(height=2.05).show)
        self.assertTrue(self.controller.playing)
        for _ in range(2):
            self.frame(height=2.05)
        self.assert_aborted("audio_hold_expired")

    def test_drift_does_not_mask_hard_rejections(self):
        for kwargs, reason in (
            (dict(height=2.51), "height"),
            (dict(height=2.05, lat=12.1), "height"),
            (dict(height=2.05, blocked="boundary"), "boundary"),
            (dict(height=2.05, branch="fork"), "branch_wait"),
            (dict(isolated=True), "untrusted_sector"),
            (dict(angle=46), "pose"),
        ):
            with self.subTest(reason=reason):
                self.setUp()
                self.start_voice()
                self.frame(height=2.05)
                self.frame(**kwargs)
                self.assert_aborted(reason)

    def test_continued_divergence_or_competing_road_aborts_playback(self):
        self.start_voice()
        self.frame(12.05, 6)
        self.frame(12.2, 7)
        self.assert_aborted("lateral_diverging")
        self.setUp()
        self.start_voice()
        self.frame(12.05, 3)
        self.index.nearby.return_value = [Road((8, 9), (13, 0, 500), (13, 0, 0))]
        self.frame(12.1, 3)
        self.assert_aborted("competing")

    def test_playback_hold_ends_on_reroute_mute_or_different_station(self):
        self.start_voice()
        self.frame(height=2.05)
        self.route.rerouted = True
        self.frame()
        self.assert_aborted("rerouted")
        self.setUp()
        self.start_voice()
        self.frame(height=2.05)
        self.controller.mute()
        self.assert_aborted("muted")
        self.setUp()
        self.start_voice()
        self.station = ((19,), 20, 0, 1)
        self.frame(height=2.05)
        self.assert_aborted("continuity_lost")

    def test_montpellier_two_dips_keep_one_icon_and_one_voice(self):
        token = self.approach()
        for peak in (12.16, 12.95):
            for i in range(1, 6):
                advice = self.frame(11.9 + (peak - 11.9) * i / 5, 6 - i)
                self.assertTrue(advice.show)
                self.assertEqual(advice.token, token)
            for expected in ("reacquiring", "reacquiring", "ready"):
                advice = self.frame()
                self.assertEqual(advice.reason, expected)
                self.assertTrue(advice.show)
        self.assertEqual(self.events().count("hold"), 2)
        self.assertEqual(self.events().count("confirmed"), 2)
        self.assertEqual(self.events().count("show"), 1)
        self.assertNotIn("hide", self.events())
        self.audio.trigger_async.assert_called_once()

    def test_diverging_hides_then_requires_three_strict_frames_without_replaying(self):
        token = self.approach()
        self.assertFalse(self.frame(12.1, 7).show)
        self.assertFalse(self.controller.presented(token, True))
        self.assertFalse(self.frame(12.2, 3).show)
        self.assertFalse(self.frame().show)
        self.assertFalse(self.frame().show)
        resumed = self.frame()
        self.assertTrue(resumed.show)
        self.assertNotEqual(resumed.token, token)
        self.assertEqual(self.events().count("resume"), 1)
        self.audio.trigger_async.assert_called_once()

    def test_timeout_hides_then_recovers_only_inside_short_window(self):
        self.approach()
        for _ in range(14):
            self.assertTrue(self.frame(12.1, 2).show)
        for _ in range(3):
            last = self.frame(12.1, 2)
        self.assertFalse(last.show)
        for _ in range(3):
            last = self.frame()
        self.assertTrue(last.show)
        for _ in range(32):
            self.frame(12.1, 2)
        self.assertFalse(any(self.frame().show for _ in range(20)))
        self.audio.trigger_async.assert_called_once()

    def test_no_initial_admission_beyond_twelve_metres(self):
        for _ in range(24):
            self.assertFalse(self.frame(12.01, 0).show)
        self.index.scan.assert_not_called()
        self.audio.trigger_async.assert_not_called()

    def test_parallel_road_cancels_mid_hold(self):
        self.approach()
        self.assertTrue(self.frame(12.1, 4).show)
        self.index.nearby.return_value = [Road((8, 9), (13, 0, 500), (13, 0, 0))]
        self.assertEqual(self.frame(12.2, 3).reason, "competing")
        self.index.nearby.return_value = []
        self.assertFalse(any(self.frame().show for _ in range(20)))

    def test_real_departure_cannot_reopen_display(self):
        self.approach()
        self.assertTrue(self.frame(12.1, 4).show)
        self.assertFalse(self.frame(12.35, 7).show)
        self.assertEqual(self.frame(13.6, 8).reason, "pose")
        self.assertFalse(any(self.frame().show for _ in range(20)))

    def test_hard_rejections_end_hold_and_cancel_recovery(self):
        for error in (
            dict(height=2.1), dict(angle=46), dict(isolated=True),
            dict(blocked="branch_conflict"), dict(blocked="branch_wait"),
            dict(branch="fork"), dict(blocked="boundary"),
        ):
            with self.subTest(error=error):
                self.setUp()
                self.approach()
                self.assertTrue(self.frame(12.1, 4).show)
                self.assertFalse(self.frame(12.2, **{"angle": 3, **error}).show)
                self.assertFalse(any(self.frame().show for _ in range(20)))

    def test_reroute_and_corridor_recovery_do_not_reuse_old_evidence(self):
        self.approach()
        self.frame(12.1, 4)
        self.route.rerouted = True
        self.assertFalse(self.frame(12.2, 3).show)
        self.route.rerouted = False
        self.assertFalse(any(self.frame().show for _ in range(20)))
        self.setUp()
        self.approach()
        self.arbiter.toll_corridor_blocked.return_value = True
        self.assertFalse(self.frame(12.1, 4).show)
        self.arbiter.toll_corridor_blocked.return_value = False
        self.assertFalse(any(self.frame().show for _ in range(20)))

    def test_second_station_has_its_own_stability_and_voice(self):
        self.approach()
        self.frame(12.1, 4)
        self.station = ((19,), 20, 0, 1)
        self.assertFalse(self.frame(12.2, 3).show)
        for _ in range(12):
            self.assertFalse(self.frame().show)
        for _ in range(6):
            advice = self.frame()
        self.assertTrue(advice.show)
        self.assertEqual(self.events().count("show"), 2)
        self.assertEqual(self.audio.trigger_async.call_count, 2)
