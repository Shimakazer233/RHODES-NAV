"""RHODES-NAV • SPDX-License-Identifier: GPL-3.0-only. Plaza integration boundaries."""

import math
import sqlite3
import threading
import time
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from ets2_greenlight.audio import VoiceAnnouncer, PRIORITY_GREENWAVE
from ets2_greenlight.config import AppConfig
from ets2_greenlight.degradation import DynamicDegradationArbiter
from ets2_greenlight.driving_hud import DrivingHudOverlay
from ets2_greenlight.map_index import MapIndex
from ets2_greenlight.models import ChannelStatus, RouteSnapshot, TelemetrySnapshot, TollAdvice
from ets2_greenlight.toll import TollController
from ets2_greenlight.toll_data import Zone, classify, road_bounds
from ets2_greenlight.toll_index import Approach, Road, TollIndex, TollStore, continuation, road_height
from ets2_greenlight.voice_pack import VoicePackManager, PcmClip


class PlazaTests(unittest.TestCase):
    def setUp(self):
        self.player = Mock(busy=False)
        self.record = Mock()
        self.control = TollController(threading.RLock(), Mock(), self.player, Mock(), self.record)
        self.origin = time.monotonic()
        self.station = ((9,), 1, 0, 1)

    def step(self, tick, d=240.0, speed=20.0, revision=0, occurrence=10, reason="", voice=True):
        hit = Approach(self.station, occurrence, d, True, reason)
        return self.control.update(self.origin + tick / 10, hit, speed, revision, voice)

    def test_partial_and_weight_are_not_positive_evidence(self):
        toll = Zone(1, "toll_start", "token", "circle_model", ((0, 0),), 2)
        weigh = Zone(2, "weigh_req", "other", "circle_model", ((0, 0),), 2)
        through = [(-5, 0), (5, 0)]
        bypass = [(-5, 8), (5, 8)]
        self.assertFalse(classify([through, bypass], [toll]).eligible)
        self.assertFalse(classify([through], [weigh]).eligible)
        self.assertFalse(classify([through], [toll], True).eligible)
        self.assertTrue(classify([through], [toll]).eligible)

    def test_external_branch_three_samples_and_revoke(self):
        index = TollIndex()
        index.reset_pose()
        index.arms = lambda *_: {1: [(0, 0), (10, 0)], 2: [(0, 6), (10, 6)]}

        def observe(t, y):
            return index.branch(t, (8, 0, 1, False), {1, 2}, (2, y), 0)

        self.assertTrue(observe(0, 0))
        self.assertTrue(observe(0.1, 0))
        self.assertTrue(observe(0.4, 0))
        self.assertTrue(observe(0.5, 0))
        self.assertFalse(observe(0.6, 0))
        self.assertEqual(observe(0.7, 5), "branch_conflict")
        self.assertTrue(observe(0.8, 3))

    def test_404_flash_is_suppressed_and_stability_restarts(self):
        for i in range(11):
            self.assertFalse(self.step(i, 403.775).show)
        self.step(11, reason="competing")
        for i in range(12, 24):
            self.assertFalse(self.step(i).show)
        self.assertTrue(self.step(24).show)

    def test_ordinary_seam_requires_unique_trusted_continuation(self):
        index = Mock()
        index.get_node_xy.side_effect = {1: (-100, 0), 2: (0, 0), 3: (100, 5)}.__getitem__
        index.line.return_value = None
        index.movement.return_value = (None, "")
        index.first_untrusted_fraction.return_value = None
        index.owners.return_value = {}
        roads = [(2, 1), (3, 2)]
        index._conn.execute.return_value.fetchall.return_value = roads

        def seam(i=0, other=(2, 3), x=0, route=(1, 2, 3)):
            return continuation(index, route, i, Mock(key=other), (0, -3, 9), x, 9)

        self.assertTrue(seam())
        self.assertTrue(seam(1, (1, 2)))
        self.assertFalse(seam(x=15))
        self.assertFalse(seam(other=(2, 4)))
        self.assertFalse(seam(route=(1, 2, 3, 2)))
        roads.append((2, 4))
        self.assertFalse(seam())
        roads.pop()
        index.first_untrusted_fraction.return_value = 0.5
        self.assertFalse(seam())
        index.first_untrusted_fraction.return_value = None
        index.movement.side_effect = lambda a, b: (None, "road_trust" if a == 1 else "")
        self.assertFalse(seam())

    def test_entering_connector_only_discounts_the_last_road_at_a_single_exit(self):
        index = Mock()
        index.get_node_xy.side_effect = {1: (-60, 30), 2: (0, 0), 3: (45, 4)}.__getitem__
        index.first_untrusted_fraction.return_value = None
        exits = {"2->0": {}, "0->2": {}, "0->3": {}}
        index.owners.return_value = {9: (2, 0, exits, False)}
        roads = [(2, 1)]
        index._conn.execute.return_value.fetchall.return_value = roads
        movements = {(1, 2): (None, ""), (2, 3): ((9, 2, 0, False), "")}
        index.movement.side_effect = lambda a, b: movements[a, b]

        def overlaps(last=0):
            return continuation(index, (1, 2, 3), 1, Mock(key=(1, 2)), (last, -1, 3), 1, 3)

        self.assertTrue(overlaps())
        self.assertFalse(overlaps(last=1))
        exits["2->3"] = {}
        self.assertFalse(overlaps())
        del exits["2->3"]
        roads.append((4, 2))
        self.assertFalse(overlaps())
        roads.pop()
        movements[1, 2] = (None, "road_trust")
        self.assertFalse(overlaps())
        movements[1, 2] = (None, "")
        movements[2, 3] = ((9, 2, 0, True), "")
        self.assertFalse(overlaps())

    def test_curved_ramp_uses_local_heading_only_at_a_trusted_seam(self):
        # Chords turn by 53 degrees, but the two local directions differ by less than 10.
        def point(x):
            return (x, x * x / 120)

        def pieces(start):
            return [
                ((point(start + i), point(start + i + 1)), i / 60, (i + 1) / 60)
                for i in range(60)
            ]

        index = Mock()
        index.get_node_xy.side_effect = {1: point(-60), 2: point(0), 3: point(60)}.__getitem__
        index.movement.return_value = (None, "")
        index.first_untrusted_fraction.return_value = None
        index.owners.return_value = {}
        roads = [(1, 2), (2, 3)]
        index._conn.execute.return_value.fetchall.return_value = roads
        lines = {1: pieces(-60), 2: pieces(0)}
        index.line.side_effect = lambda a, b, length: lines[a]

        def seam(i):
            other = Mock(key=(2, 3) if i == 0 else (1, 2))
            return continuation(index, (1, 2, 3), i, other, (0, -2, 2), 0, 2)

        self.assertTrue(seam(0))
        self.assertTrue(seam(1))
        roads.append((2, 4))
        self.assertFalse(seam(1))
        roads.pop()
        lines[2] = [(((0, 0), (0, 10)), 0, 1)]
        self.assertFalse(seam(1))
        lines[2] = None
        self.assertFalse(seam(1))
        lines[2] = ()
        self.assertFalse(seam(1))

    def french_approach(self):
        # Anonymized local node numbers for ee1c0f00, route positions 3–6.
        index = TollIndex()
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        index._conn = index.side = db
        db.executescript("""
            CREATE TABLE nodes(uid INTEGER PRIMARY KEY, qw REAL, qy REAL);
            INSERT INTO nodes VALUES (4,-0.78557,0.61871),(5,-0.50565,0.86126),(6,-0.18627,0.98250);
            CREATE TABLE node_tangent(node INTEGER PRIMARY KEY, tx REAL, ty REAL, tz REAL);
            INSERT INTO node_tangent VALUES
                (4,-0.97214437,0.00291902,0.23436469),
                (5,-0.87316627,-0.05093290,-0.48475407),
                (6,-0.36601370,-0.00000015,-0.93060946);
            CREATE TABLE roads(start_uid INTEGER, end_uid INTEGER);
            INSERT INTO roads VALUES (4,5),(5,6);
        """)
        xyz = {
            3: (-13075.773, 76.090, 7924.797), 4: (-13088.773, 76.016, 7934.875),
            5: (-13326.273, 62.312, 7930.109), 6: (-13526.148, 50.422, 7623.602),
        }
        index.get_node_xy = lambda n: xyz[n][::2]
        index.get_node_xyz = xyz.__getitem__
        index.first_untrusted_fraction = Mock(return_value=None)
        index.movement = lambda a, b: ((9, 1, 0, False) if a == 3 else None, "")
        index.owners = Mock(return_value={9: (0, 0, {"1->0": {}, "0->2": {}}, False)})
        index.get_directional_road_attrs = lambda a, b: (4, 2, 0, 243.723 if min(a, b) == 4 else 374.084, 0)
        index.line = index._line
        index.grade = index._grade
        return index

    def test_french_connector_needs_one_exit_local_curve_and_matching_motion(self):
        index = self.french_approach()
        other = Road((4, 5), index.get_node_xyz(4), index.get_node_xyz(5))
        last = (3, -13088.159, 7928.535)
        forward = (-0.97113, 0.23856)

        def seam(previous=last, direction=forward):
            return continuation(index, (0, 1, 2, 3, 4, 5, 6), 3, other, previous,
                                -13090.220, 7929.033, forward=direction)

        self.assertTrue(seam())
        self.assertFalse(seam(direction=(1, 0)))
        self.assertFalse(seam(previous=(3, -13092, 7929)))
        self.assertFalse(seam(previous=(2, *last[1:])))
        owners = index.owners.return_value
        owners[9][2]["1->2"] = {}
        self.assertFalse(seam())
        del owners[9][2]["1->2"]
        owners[10] = owners[9]
        self.assertFalse(seam())
        del owners[10]
        index.line = Mock(return_value=())
        self.assertFalse(seam())
        index.line.return_value = [((index.get_node_xy(4), index.get_node_xy(5)), 0, 1)]
        self.assertFalse(seam())

    def test_french_descent_uses_arc_fraction_and_reverses_both_tangents(self):
        index = self.french_approach()
        # Recorded projections, truck Y and corrected centre Y at frames 482, 570 and 816.
        for a, fraction, y, expected in (
            (4, 0.238409041, 74.75472, 74.72676),
            (5, 0.159078372, 58.40696, 59.30935),
            (5, 0.526694809, 54.02847, 53.53810),
        ):
            p, q = index.get_node_xyz(a), index.get_node_xyz(a + 1)
            self.assertGreater(abs(y - p[1] - fraction * (q[1] - p[1])), 2)
            height = road_height(index, a, a + 1, p, q, fraction)
            self.assertAlmostEqual(height, expected, places=4)
            self.assertAlmostEqual(road_height(index, a + 1, a, q, p, 1 - fraction), height)
            self.assertLess(abs(y - height), 1)

    def test_invalid_grade_falls_back_to_linear(self):
        index = self.french_approach()
        p, q = index.get_node_xyz(4), index.get_node_xyz(5)
        for axis in ((None, None, None), (0, 0.99, 0.14), (0, 0, 0)):
            index.side.execute("UPDATE node_tangent SET tx=?,ty=?,tz=? WHERE node=5", axis)
            self.assertAlmostEqual(road_height(index, 4, 5, p, q, 0.25), 72.59)
        index.side.execute("DELETE FROM node_tangent")
        self.assertIsNone(index.grade(4, 5))

    def test_bowed_competitor_outside_endpoint_box_respects_direction_and_level(self):
        # Both endpoints lie at Z=0. The curve approaches Z=20 at its midpoint.
        start, end = math.pi / 8, 3 * math.pi / 8
        bounds = road_bounds(9, 0, 0, 100, 0, 112, math.cos(start), math.sin(start),
                             math.cos(end), math.sin(end))
        self.assertGreater(bounds[4], 20)
        road = Road((1, 2), (0, 0, 0), (100, 0, 0))
        index = Mock()
        index.grade.return_value = None
        index.line.return_value = [(((49, 20), (51, 20)), 0.49, 0.51)]
        self.assertEqual(road.error(50, 0, 21, 1, 0, index=index), 1)
        self.assertEqual(road.error(50, 0, 1, 1, 0, index=index), 1)
        self.assertEqual(road.error(50, 0, 21, -1, 0, index=index), math.inf)
        self.assertEqual(road.error(50, 3, 21, 1, 0, index=index), math.inf)

    def test_hide_event_preserves_rejection_and_last_visible_distance(self):
        for i in range(13):
            advice = self.step(i, 453.06)
        self.assertTrue(self.control.presented(advice.token, True))
        hidden = self.control.update(self.origin + 1.3, None, 20, 0, True, "competing")
        self.assertFalse(hidden.show)
        event = self.record.write_event.call_args.args[1]
        self.assertEqual(event["event"], "hide")
        self.assertEqual(event["reason"], "competing")
        self.assertEqual(event["distance_m"], 453.06)

    def test_extended_window_and_dynamic_voice(self):
        for i in range(14):
            self.assertFalse(self.step(i, 801, speed=25).show)
        for i in range(14, 26):
            self.assertFalse(self.step(i, 800, speed=25).show)
        self.assertTrue(self.step(26, 770, speed=25).show)
        self.assertFalse(self.control.pending)
        self.step(27, 600, speed=25)
        self.assertTrue(self.control.pending)
        self.step(28, 597, speed=25)
        self.player.trigger_async.assert_called_once()
        self.assertEqual(self.control.threshold(self.origin + 3, 25, False), 500)
        self.assertEqual(self.control.threshold(self.origin + 4, 40, True), 800)

    def test_loading_notice_while_paused_and_map_notice_priority(self):
        hud = DrivingHudOverlay.__new__(DrivingHudOverlay)
        hud.cfg = AppConfig(toll_enabled=True)
        hud._active = False
        hud._last_frame = None
        hud.win = Mock()
        hud._notice_lbl = Mock()
        hud.set_system_notice("主地图重建中")

        def notice(t, state):
            hud.update_frame(Mock(toll=TollAdvice(reason="paused", index_state=state)), t)
            return hud._notice_text

        self.assertEqual(notice(1, "checking"), "主地图重建中")
        hud.set_system_notice("")
        self.assertIn("校验中", notice(2, "checking"))
        self.assertIn("构建中", notice(3, "building"))
        self.assertIn("暂不可用", notice(60, "building"))
        self.assertIn("已就绪", notice(61, "ready"))
        self.assertFalse(notice(64, "ready"))
        self.assertIn("异常", notice(65, "failed"))
        hud.cfg.toll_enabled = False
        self.assertFalse(notice(66, "building"))

    def test_unpresented_and_dropped_frames(self):
        a = [self.step(i) for i in range(13)][-1]
        self.assertTrue(a.show)
        self.assertFalse(self.control.current.shown)
        self.assertFalse(self.step(20).show)
        self.assertFalse(self.control.presented(a.token, True))
        self.assertFalse(self.control.current.shown)

    def test_actual_presentation_and_prefix_truncation(self):
        a = [self.step(i) for i in range(13)][-1]
        self.assertTrue(self.control.presented(a.token, True))
        self.assertTrue(self.step(13, revision=1, occurrence=2).show)
        self.step(14, reason="branch_conflict")
        self.assertFalse(any(self.step(i).show for i in range(15, 35)))

    def test_private_wait_and_expiry(self):
        self.player.busy = True
        for i in range(5):
            self.step(i)
        self.assertTrue(self.control.pending)
        self.step(5, d=99.0)
        self.assertFalse(self.control.pending)
        self.player.busy = False
        self.step(6, d=0.0)
        self.step(7)
        self.player.trigger_async.assert_not_called()

    def test_old_callback_after_reroute_and_close(self):
        for i in range(3):
            self.step(i)
        req = self.player.trigger_async.call_args.kwargs
        self.assertTrue(req["recheck_fn"]())
        self.step(3, revision=1, occurrence=1)
        self.assertFalse(req["recheck_fn"]())
        self.control.disable()
        req["on_start"](self.origin, "old")
        self.assertFalse(self.control.current.spoken)
        self.assertFalse(self.step(4).show)

    def test_started_audio_does_not_repeat_after_interruption(self):
        for i in range(3):
            self.step(i)
        req = self.player.trigger_async.call_args.kwargs
        req["on_start"](self.origin, "clip")
        req["on_done"](Mock(preempted=True, reason="preempted"))
        self.step(3, reason="paused")
        for i in range(4, 21):
            self.step(i, revision=2, occurrence=3)
        self.player.trigger_async.assert_called_once()

    def test_independent_second_plaza_and_return(self):
        self.control.position = (0, 0)
        for i in range(3):
            self.step(i)
        old = self.control.current
        self.step(3, d=0.0)
        station = self.station
        self.station = ((11,), 1, 0, 1)
        for i in range(4, 7):
            self.step(i)
        self.assertIsNot(self.control.current, old)
        self.station = station
        self.step(7, d=13000)
        self.assertIs(self.control.current, old)
        self.control.position = (180, 90)
        self.control.progress = 750.0
        self.step(8)
        self.assertIsNot(self.control.current, old)

    def test_missing_voice_low_speed_and_late_icon(self):
        self.control.voices.resolve_event.return_value = None
        for i in range(13):
            a = self.step(i, speed=1.0)
        self.assertTrue(a.show)
        self.assertFalse(self.step(13, d=30).show)
        for i in range(14, 19):
            self.step(i)
        self.player.trigger_async.assert_not_called()

    def test_old_config_and_child_selection(self):
        cfg = AppConfig.from_dict({"speed_assist_enabled": True})
        self.assertFalse(cfg.toll_enabled or cfg.toll_voice_enabled)
        cfg.toll_voice_enabled = True
        with tempfile.TemporaryDirectory() as tmp:
            restored = AppConfig.load(cfg.save(Path(tmp) / "local.json"))
            self.assertTrue(restored.speed_assist_enabled and restored.toll_voice_enabled)
            self.assertFalse(restored.toll_enabled)

    def test_custom_pack_no_fallback(self):
        manager = VoicePackManager.__new__(VoicePackManager)
        manager.active_pack_id = "legacy"
        manager.missing_fallback = "default_voice"
        manager.speech_mode = "auto"
        manager._load_clip_from_pack = Mock(return_value=None)
        self.assertIsNone(manager.resolve_event("toll_ahead"))
        manager._load_clip_from_pack.assert_called_once_with("legacy", "toll_ahead")

    def test_actual_priority_queue(self):
        path = Path("data/voice_packs/builtin_default/processed/toll_ahead.wav")
        player = VoiceAnnouncer(path, dry_run=True, simulate_dry_run_duration=True)
        player.load_pcm_clip_as_default(PcmClip("test", "test", 22050, 1, 2, bytes(44100), 1000))
        began = threading.Event()
        done = threading.Event()
        results = []
        player.start()
        try:
            self.assertTrue(
                player.trigger_async(
                    priority=4,
                    tag="toll",
                    on_start=lambda *_: began.set(),
                    on_done=lambda res: (results.append(res), done.set()),
                )
            )
            self.assertTrue(began.wait(1))
            self.assertTrue(player.trigger_async(priority=PRIORITY_GREENWAVE, tag="green_wave"))
            self.assertTrue(done.wait(1))
            self.assertTrue(results[0].preempted)
        finally:
            player.stop()

    def test_policies_and_dynamic_recovery(self):
        idx = MapIndex(
            nodes={1: (0.0, 0.0)},
            intersections=[Mock(node_uids=[])],
            meta={"index_mode": "partial_isolated", "unknown_override_risk": "cross_file_possible"},
        )
        idx._untrusted_sectors[(2, 0)] = "opaque"
        tel = TelemetrySnapshot(
            0, ChannelStatus.ONLINE, sdk_active=True, heartbeat_alive=True, speed_mps=20.0
        )
        route = RouteSnapshot(0, ChannelStatus.ONLINE)
        for mode, expected in [
            ("pure_sdk", "compat_mode_pure_sdk"),
            ("standard", "cross_file_override_risk_conservative_degrade"),
            ("smart_compat", ""),
        ]:
            cfg = AppConfig(map_runtime_mode=mode, toll_enabled=True)
            ar = DynamicDegradationArbiter(cfg, map_index=idx, cross_file_policy=cfg.cross_file_policy)
            ar.begin_frame(0, tel, route, is_stopped=False)
            self.assertEqual(ar.global_block_reason, expected)
            if expected:
                self.assertEqual(self.control.step(0, tel, route, cfg, idx, None, ar).reason, expected)
        self.assertTrue(ar.is_cross_file_cautious)
        tel.world_x = 8500
        ar.begin_frame(0.1, tel, route, is_stopped=False)
        self.assertEqual(ar.global_block_reason, "in_untrusted_sector")
        tel.world_x = 100
        for i in range(2, 26):
            ar.begin_frame(i / 10, tel, route, is_stopped=False)
            self.assertEqual(ar.global_block_reason, "sector_recovery")
        ar.begin_frame(2.8, tel, route, is_stopped=False)
        self.assertFalse(ar.is_globally_degraded)
        self.assertTrue(ar.toll_corridor_blocked("crossed_untrusted_sector"))
        for i in range(29, 56):
            ar.begin_frame(i / 10, tel, route, is_stopped=False)
            blocked = ar.toll_corridor_blocked("")
        self.assertFalse(blocked)
        self.assertTrue(ar.is_cross_file_cautious)

    def test_worker_cancel_rejects_stale_publication(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TollStore(threading.RLock(), Mock())
            path = Path(tmp) / "map.sqlite"
            source = Mock(is_loaded=True, _sqlite_path=path)
            worker_index = Mock(is_loaded=True)
            worker_index.validate.side_effect = ValueError()
            opened = threading.Event()

            def build(index, archives, temp, cancel, **kwargs):
                temp.write_bytes(b"test")
                opened.set()
                cancel.wait(2)

            with patch.object(TollIndex, "load_runtime", return_value=worker_index), patch(
                "ets2_greenlight.toll_index.build_side", side_effect=build
            ) as builder:
                for _ in range(3):
                    store.ensure(source, Mock(), True)
                self.assertTrue(opened.wait(1))
                self.assertEqual(store.state, "building")
                workers = list(store.workers)
                with store.lock:
                    store.reset()
                for worker in workers:
                    worker.join(2)
                builder.assert_called_once()
                self.assertEqual(list(Path(tmp).iterdir()), [])
                self.assertIsNone(store.index)


if __name__ == "__main__":
    unittest.main()
