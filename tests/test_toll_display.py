"""Toll HUD continuity and hard rejection during a directed approach."""

import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from ets2_greenlight.config import AppConfig
from ets2_greenlight.models import ChannelStatus, RouteNode, RouteSnapshot, TelemetrySnapshot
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

    def frame(self, lat=11.9, angle=6, *, height=0, branch="", blocked="", isolated=False):
        self.tick += 1
        now = self.tick / 10
        distance = 400 - 2 * self.tick
        tel = TelemetrySnapshot(
            now, ChannelStatus.ONLINE, sdk_active=True, heartbeat_alive=True, speed_mps=20,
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

    def approach(self):
        for _ in range(15):
            advice = self.frame()
        self.assertTrue(advice.show)
        callbacks = self.audio.trigger_async.call_args.kwargs
        callbacks["on_start"](1.5, "test")
        callbacks["on_done"](SimpleNamespace(preempted=False, reason="ok"))
        return advice.token

    def events(self):
        return [call.args[1]["event"] for call in self.recorder.write_event.call_args_list]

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
