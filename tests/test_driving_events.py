"""Driving log signals must track changes independently of the rotating frames."""

import json
from pathlib import Path
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock
import zipfile

from ets2_greenlight.audio import AudioPlaybackResult
from ets2_greenlight.config import AppConfig
from ets2_greenlight.driving_events import DrivingEvents
from ets2_greenlight.driving_log import export_session, list_sessions
from ets2_greenlight.engine import CoreEngine
from ets2_greenlight.map_index import MapIndex
from ets2_greenlight.models import (
    AnnounceDecision, ChannelStatus, EngineFrame, PreviewState, RouteNode, RouteSnapshot,
    SemaphoreSnapshot, TargetMatchResult, TelemetrySnapshot, TollAdvice,
)
from ets2_greenlight.toll import TollController
from ets2_greenlight.toll_index import Approach, Road, TollIndex


class DrivingEventTests(unittest.TestCase):
    def setUp(self):
        self.recorder = Mock(enabled=True)
        self.events = DrivingEvents(self.recorder)
        self.frame = EngineFrame(
            timestamp_mono=1.0, frame_seq=1, session_id="fixture",
            telemetry=TelemetrySnapshot(1.0, ChannelStatus.ONLINE),
            semaphores=SemaphoreSnapshot(1.0, ChannelStatus.ONLINE),
            route=RouteSnapshot(1.0, ChannelStatus.ONLINE, [RouteNode(i, 0, 0) for i in range(5)], "route"),
            match=TargetMatchResult(), timing=None, preview=PreviewState(),
            decision=AnnounceDecision("OBSERVING"),
            toll=TollAdvice(reason="ready", station="station", occurrence=4, show=True, token=3),
        )

    def observed(self, name):
        return [call.args[1] for call in self.recorder.write_event.call_args_list if call.args[0] == name]

    def test_continuous_metrics_do_not_duplicate_state_or_show_request(self):
        for i in range(100):
            self.frame.timestamp_mono = 1 + i / 10
            self.frame.frame_seq = i + 1
            self.frame.toll.distance_m = 500 - i
            self.frame.telemetry.speed_kmh = 70 + i / 10
            self.events.observe(self.frame, {"lateral_m": i / 10})
        self.assertEqual(len(self.observed("toll_state")), 1)
        self.assertEqual(len(self.observed("toll")), 1)
        self.assertEqual(self.observed("toll")[0]["event"], "show_request")
        self.frame.toll.visible = True
        self.events.observe(self.frame, {})
        self.assertEqual(len(self.observed("toll_state")), 2)
        self.frame.toll = TollAdvice(reason="competing")
        self.events.observe(self.frame, {"competing_road": (12, 13)})
        rejection = self.observed("toll_state")[-1]
        self.assertEqual(rejection["competing_road"], (12, 13))
        self.assertEqual(rejection["frame_seq"], 100)
        self.assertAlmostEqual(rejection["mono"], 10.9)
        self.frame.toll = TollAdvice(reason="ready", station="station", occurrence=4, show=True, token=4)
        self.events.observe(self.frame, {})
        self.assertEqual([e["token"] for e in self.observed("toll")], [3, 4])

    def test_route_changes_modes_and_driving_assist_transitions(self):
        self.events.observe(self.frame, {})
        self.frame.route.nodes[1] = RouteNode(33, 0, 0)
        self.frame.degradation.configured_mode = "smart_compat"
        self.frame.degradation.in_untrusted_sector = True
        self.frame.decision.state_name = "STOPPED_WAITING"
        self.frame.speed_assist.overspeed_state = "alerting"
        self.frame.green_wave.active = True
        self.frame.highway_exit.hud_visible = True
        self.frame.audio_event = {"event_kind": "highway_exit_right", "queued": True}
        self.events.observe(self.frame, {})
        self.frame.audio_event = None
        self.events.observe(self.frame, {})
        for name in ("navigation", "degradation", "traffic_light", "speed_assist", "green_wave", "highway_exit"):
            self.assertEqual(len(self.observed(name)), 2, name)
        self.assertTrue(self.observed("navigation")[-1]["nodes_changed"])
        self.assertEqual(len(self.observed("audio_queue")), 1)
        self.frame.route.rerouted = True
        self.events.observe(self.frame, {})
        self.assertTrue(self.observed("navigation")[-1]["rerouted"])

    def test_position_rejection_preserves_projection_and_clears_stale_values(self):
        index = TollIndex()
        index.reset_pose()
        index._project_truck_route_window = Mock(return_value=SimpleNamespace(
            best_abs_idx=0, best_local_i=0, best_lat=6.5, best_ang=9.25, error_reason="",
            proj_t=0.5, coords=[(0, 0), (1, 1)], in_untrusted_sector=False,
        ))
        index.get_node_xyz = Mock(return_value=(0, 3.0, 0))
        index.get_directional_road_attrs = Mock(return_value=(4, 2, 0, 100, 0))
        index.nearby = Mock(return_value=[Road((12, 13), (7, 3, 100), (7, 3, 0))])
        args = self.frame.route.nodes, 6.5, 25, 0, -1
        gate = index.gate
        self.assertEqual(gate.check(index, args, 3.5, 1.0), "competing")
        self.assertIsNone(gate.window)
        self.assertEqual(gate.projection["competing_road"], (12, 13))
        self.assertEqual(gate.projection["road"], (0, 1))
        self.assertEqual(gate.check(index, args, 0.5, 1.1), "height")
        self.assertEqual(gate.projection["height_error_m"], -2.5)
        self.assertEqual(gate.projection["lateral_m"], 6.5)
        self.assertEqual(gate.projection["heading_error_deg"], 9.25)
        self.assertNotIn("competing_road", gate.projection)
        self.assertEqual(gate.check(index, args, None, 1.2), "missing_pose")
        self.assertFalse(gate.projection)

    def test_pending_voice_cancellation_has_reason_and_trigger_frame(self):
        ctrl = TollController(threading.RLock(), Mock(), Mock(busy=True), Mock(), self.recorder)
        hit = Approach(((9,), 10, 0, 1), 4, 410, True)
        for i in (1, 2):
            ctrl.frame_seq = i
            ctrl.update(i / 10, hit, 20, "route", True)
        ctrl.frame_seq = 3
        ctrl.projection = {"lateral_m": 12.4}
        ctrl.update(0.3, None, 20, "route", True, "competing")
        queued, cancelled = self.observed("toll")
        self.assertEqual(queued["event"], "queue")
        self.assertEqual(cancelled["event"], "cancel")
        self.assertEqual(cancelled["reason"], "competing")
        self.assertEqual(cancelled["frame_seq"], 3)
        self.assertEqual(cancelled["lateral_m"], 12.4)

    def test_failed_event_sink_cannot_interrupt_hud_or_active_speech_cleanup(self):
        self.recorder.write_event.side_effect = OSError("disk full")
        self.events.observe(self.frame, {})
        audio = Mock(busy=False)
        ctrl = TollController(threading.RLock(), Mock(), audio, Mock(), self.recorder)
        hit = Approach(((9,), 10, 0, 1), 4, 410, True)
        for i in range(13):
            advice = ctrl.update(i / 10, hit, 20, "route", True)
        self.assertTrue(ctrl.presented(advice.token, True))
        callbacks = audio.trigger_async.call_args.kwargs
        callbacks["on_start"](1.2, "fixture")
        self.assertTrue(ctrl.playing)
        ctrl.clear(reason="competing")
        self.assertFalse(ctrl.playing)
        self.assertFalse(ctrl.visible)
        audio.cancel_by_tag.assert_called_once_with("toll", abort_active=True)

    def test_engine_exports_live_audio_lifecycle_and_changed_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = AppConfig(
                recording_dir=str(root / "records"),
                timing_cache_path=str(root / "timing.json"),
                highway_exit_diag_log_enabled=False,
            )
            audio = Mock()
            audio.trigger_async.return_value = True
            engine = CoreEngine(
                cfg, auto_detect_env=False, map_index=MapIndex(map_fingerprint="fp", game_version="1.62"),
                announcer=audio, voice_manager=Mock(),
                telemetry_reader=Mock(read=Mock(return_value=self.frame.telemetry)),
                route_reader=Mock(read=Mock(return_value=self.frame.route)),
                semaphore_reader=Mock(read=Mock(return_value=self.frame.semaphores)),
            )
            try:
                engine.state_machine.step = Mock(return_value=AnnounceDecision("ANNOUNCED", should_speak=True))
                frame = engine.step_once()
                callbacks = audio.trigger_async.call_args.kwargs
                callbacks["on_start"](frame.timestamp_mono + 0.1, "clip")
                callbacks["on_done"](AudioPlaybackResult(
                    played=False, reason="preempted", preempted=True, request_mono=frame.timestamp_mono,
                    audio_start_mono=frame.timestamp_mono + 0.1,
                ))
                engine.update_settings(toll_enabled=True)
                session, = list_sessions(cfg, engine.recorder)
                archive = export_session(session, root / "recording.zip", engine.recorder)
                with zipfile.ZipFile(archive) as bundle:
                    rows = [json.loads(line) for line in bundle.read("events.jsonl").splitlines()]
                    log = [r for r in rows if r.get("event_type", "").startswith("audio_")]
                    self.assertEqual([e["event_type"] for e in log], ["audio_queue", "audio_start", "audio_playback"])
                    self.assertTrue(all(e["frame_seq"] == 1 and e["event_kind"] == "stop_ready" for e in log))
                    self.assertTrue(log[-1]["preempted"])
                    self.assertEqual(log[-1]["reason"], "preempted")
                    self.assertTrue(json.loads(bundle.read("config.json"))["toll_enabled"])
                    self.assertEqual(json.loads(bundle.read("manifest.json"))["map_fingerprint"], "fp")
            finally:
                engine.stop()
