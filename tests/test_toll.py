"""RHODES-NAV • SPDX-License-Identifier: GPL-3.0-only. Plaza integration boundaries."""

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
from ets2_greenlight.toll_data import Zone, classify
from ets2_greenlight.toll_index import Approach, TollIndex, TollStore, continuation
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
