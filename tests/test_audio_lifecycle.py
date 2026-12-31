"""Audio regressions through CoreEngine and Windows waveOut, using silent test PCM."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from queue import Queue
import sys
import tempfile
from threading import Event
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ets2_greenlight import audio
from ets2_greenlight.config import AppConfig
from ets2_greenlight.engine import CoreEngine
from ets2_greenlight.models import (
    ChannelStatus, RouteNode, RouteSnapshot, SemaphoreSnapshot, TrafficLightState,
)
from ets2_greenlight.voice_pack import VoicePackManager
from test_map_compat_mode import (
    _StubRouteReader, _StubSemaphoreReader, _StubTelemetryReader,
    _create_full_v22_fixture_db, _make_sem, _make_tel,
)
from test_map_index_and_routing import _create_fixture_sqlite
from test_voice_packs import _write_test_wav


class TestAudioLifecycle(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.db = root / "map.sqlite"
        wav = _write_test_wav(root / "silent.wav", freq=0, dur_sec=0.25)
        voices = VoicePackManager(root / "packs", auto_bootstrap_builtin=False)
        pack = voices.create_pack("Lifecycle")
        for key in ("ready", "greenwave_hold", "highway_exit_right", "parts/current_speed_limit",
                    "parts/3", "parts/10", "parts/5"):
            voices.import_single_clip(pack.pack_id, key, wav)
        voices.switch_pack(pack.pack_id)
        self.tel = _StubTelemetryReader(_make_tel(1.0))
        self.sem = _StubSemaphoreReader(SemaphoreSnapshot(1.0, ChannelStatus.ONLINE))
        self.route = _StubRouteReader(RouteSnapshot(1.0, ChannelStatus.ONLINE_EMPTY))
        cfg = AppConfig(
            map_compat_mode=True, speed_assist_enabled=True, recording_enabled=False,
            timing_cache_path=str(root / "timing.json"), map_index_path=str(self.db), audio_path=str(wav),
        )
        self.engine = CoreEngine(
            cfg, telemetry_reader=self.tel, semaphore_reader=self.sem, route_reader=self.route,
            voice_manager=voices, auto_detect_env=False,
        )
        self.done = Queue()
        self.engine.recorder.write_event = lambda kind, data: self.done.put(data)
        self.writes = Queue()
        self.open_device = audio._winmm.waveOutOpen
        write = audio._winmm.waveOutWrite

        def observe_write(handle, header, size):
            rc = write(handle, header, size)
            self.writes.put(rc)
            return rc

        # Reset can set WHDR_DONE before the polling thread notices cancellation.
        # Check the device calls as well as the final result.
        spy = patch.object(audio, "_winmm", wraps=audio._winmm)
        self.device = spy.start()
        self.addCleanup(spy.stop)
        self.device.waveOutWrite.side_effect = observe_write
        self.addCleanup(self.engine.stop)

    def green_frame(self, i, lamp_z=-105.0):
        t = 1.0 + i / 10
        self.tel.snap = _make_tel(t, z=-1.4 * i)
        self.sem.snap = SemaphoreSnapshot(t, ChannelStatus.ONLINE, items=[
            _make_sem(0, 0, lamp_z, 0, TrafficLightState.GREEN, 18 - i / 10),
        ])
        return self.engine.step_once(t)

    def start_green(self):
        for i in range(30):
            frame = self.green_frame(i)
            if frame.audio_event:
                self.assertEqual(frame.audio_event["event_kind"], "hold_speed")
                self.assertTrue(frame.audio_event["queued"])
                return i
        self.fail("No green wave cue")

    def assert_completed(self, event):
        result = self.done.get(timeout=3)
        self.assertEqual(result["event_kind"], event)
        self.assertEqual(result["reason"], "ok")
        self.device.waveOutReset.assert_not_called()
        self.device.waveOutWrite.assert_called_once()
        self.device.waveOutClose.assert_called_once()

    def test_sdk_no_route_green_survives_refresh(self):
        i = self.start_green()
        self.assertEqual(self.writes.get(timeout=2), 0)
        for j in range(i + 1, i + 31):
            frame = self.green_frame(j)
            self.assertTrue(frame.green_wave.active)
            self.assertEqual(frame.highway_exit.reject_reason, "no_active_route")
            self.assertFalse(frame.speed_assist.ahead_active)
        self.assert_completed("hold_speed")

    def test_normal_no_route_green_survives_refresh(self):
        _create_fixture_sqlite(self.db)
        self.assertTrue(self.engine.set_map_compat_mode(False)[0])
        i = self.start_green()
        self.assertEqual(self.writes.get(timeout=2), 0)
        self.green_frame(i + 1)
        self.assert_completed("hold_speed")

    def green_with_route(self):
        nodes = [RouteNode(uid, (1008 - uid) * 50, 10) for uid in range(1001, 1009)]
        self.route.snap = RouteSnapshot(1.0, ChannelStatus.ONLINE, nodes=nodes, route_hash="route")
        i = self.start_green()
        self.assertEqual(self.writes.get(timeout=2), 0)
        self.green_frame(i + 1)
        self.assert_completed("hold_speed")

    def test_sdk_green_with_route(self):
        self.green_with_route()

    def test_normal_green_with_route(self):
        _create_fixture_sqlite(self.db)
        self.assertTrue(self.engine.set_map_compat_mode(False)[0])
        self.green_with_route()

    def test_sdk_stitched_current_limit_survives_highway_switches(self):
        self.engine.step_once(1.0)
        self.tel.snap = _make_tel(2.0, limit_kmh=35)
        frame = self.engine.step_once(2.0)
        self.assertIn("stitch(35", frame.audio_event["clip_label"])
        self.assertEqual(self.writes.get(timeout=2), 0)
        self.engine.update_settings(highway_exit_voice_enabled=False, highway_exit_enabled=False)
        self.engine.step_once(2.1)
        self.assert_completed("speed_limit_current")

    def test_sdk_stop_reminder_without_route(self):
        for t, state, remaining in (
            (1.0, TrafficLightState.RED, 0.3), (1.4, TrafficLightState.GREEN, 15),
            (3.0, TrafficLightState.RED, 8), (4.8, TrafficLightState.RED, 6.2),
            (6.1, TrafficLightState.RED, 4.9),
        ):
            self.tel.snap = _make_tel(t, z=-105, speed_kmh=0, gear=1)
            self.sem.snap = SemaphoreSnapshot(t, ChannelStatus.ONLINE, items=[
                _make_sem(1, 0, -120, 0, state, remaining),
            ])
            self.engine.step_once(t)
        self.assertEqual(self.writes.get(timeout=2), 0)
        self.engine.step_once(6.2)
        self.assert_completed("stop_ready")

    def test_audition_during_offline_and_paused_frames(self):
        _create_fixture_sqlite(self.db)
        with ThreadPoolExecutor(1) as pool:
            for compat in (True, False):
                with self.subTest(compat=compat):
                    self.assertTrue(self.engine.set_map_compat_mode(compat)[0])
                    future = pool.submit(self.engine.test_voice, "speed_limit_current", kmh=35)
                    self.assertEqual(self.writes.get(timeout=2), 0)
                    self.tel.snap = _make_tel(1.0)
                    self.tel.snap.status = ChannelStatus.OFFLINE
                    self.engine.step_once(1.0)
                    self.tel.snap = _make_tel(1.1)
                    self.tel.snap.paused = True
                    self.engine.step_once(1.1)
                    self.engine.update_settings(voice_enabled=False)
                    self.assertEqual(future.result(timeout=3).reason, "ok")
                    self.device.waveOutReset.assert_not_called()

    def test_consecutive_auditions_close_before_next_write(self):
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(self.engine.test_voice, "ready")
            self.assertEqual(self.writes.get(timeout=2), 0)
            second = pool.submit(self.engine.test_voice, "hold_speed")
            self.assertEqual(self.writes.get(timeout=2), 0)
            self.assertEqual(self.device.waveOutClose.call_count, 1)
            self.assertEqual(first.result(timeout=2).reason, "ok")
            self.assertEqual(second.result(timeout=2).reason, "ok")
            self.device.waveOutReset.assert_not_called()

    def test_stop_can_preempt_audition(self):
        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(self.engine.test_voice, "ready")
            self.assertEqual(self.writes.get(timeout=2), 0)
            self.assertTrue(self.engine.announcer.trigger_async(
                priority=audio.PRIORITY_STOP, on_done=self.done.put,
            ))
            self.assertTrue(future.result(timeout=2).preempted)
            self.assertEqual(self.done.get(timeout=2).reason, "ok")
            self.assertTrue(self.device.waveOutReset.called)

    def test_stop_during_audition_device_open(self):
        opening = Event()
        resume = Event()

        def wait_for_stop(*args):
            opening.set()
            resume.wait(timeout=2)
            return self.open_device(*args)

        self.device.waveOutOpen.side_effect = wait_for_stop
        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(self.engine.test_voice, "ready")
            self.assertTrue(opening.wait(timeout=2))
            self.assertTrue(self.engine.announcer.trigger_async(
                priority=audio.PRIORITY_STOP, on_done=self.done.put,
            ))
            resume.set()
            self.assertTrue(future.result(timeout=2).preempted)
            self.assertEqual(self.done.get(timeout=2).reason, "ok")
            self.device.waveOutWrite.assert_called_once()

    def test_route_loss_still_cancels_highway(self):
        _create_full_v22_fixture_db(self.db)
        self.assertTrue(self.engine.set_map_compat_mode(False)[0])
        nodes = [RouteNode(uid, distance, 0) for uid, distance in
                 ((1001, 760), (1002, 560), (1003, 160), (1004, 100), (1006, 0))]
        self.route.snap = RouteSnapshot(1.0, ChannelStatus.ONLINE, nodes=nodes, route_hash="hw")
        for i in range(10):
            t = 1 + i / 10
            self.tel.snap = _make_tel(t, z=-250 - 2 * i, speed_kmh=80, limit_kmh=80)
            if self.engine.step_once(t).audio_event:
                break
        self.assertEqual(self.writes.get(timeout=2), 0)
        self.route.snap = RouteSnapshot(2.0, ChannelStatus.ONLINE_EMPTY)
        self.engine.step_once(2.0)
        self.assertEqual(self.done.get(timeout=2)["reason"], "preempted")
        self.assertTrue(self.device.waveOutReset.called)

    def test_queued_green_survives_empty_route(self):
        announcer = self.engine.announcer
        with patch.object(announcer, "start"):
            i = self.start_green()
            self.green_frame(i + 1)
        announcer.start()
        self.assert_completed("hold_speed")

    def test_queued_green_rechecked_after_intersection_change(self):
        announcer = self.engine.announcer
        with patch.object(announcer, "start"):
            i = self.start_green()
            self.green_frame(i + 1, lamp_z=-215)
        announcer.start()
        self.assertFalse(self.done.get(timeout=2)["played"])
        self.device.waveOutWrite.assert_not_called()

    def test_reroute_still_aborts_active_green(self):
        i = self.start_green()
        self.assertEqual(self.writes.get(timeout=2), 0)
        self.route.snap.rerouted = True
        self.green_frame(i + 1)
        self.assertEqual(self.done.get(timeout=2)["reason"], "preempted")
        self.assertTrue(self.device.waveOutReset.called)
