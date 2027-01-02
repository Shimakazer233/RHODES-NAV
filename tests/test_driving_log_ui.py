"""Tk entry, asynchronous work and recovery for local driving log export."""

import gc
from pathlib import Path
import tempfile
import threading
import time
import tkinter as tk
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from ets2_greenlight import driving_log_ui as ui
from ets2_greenlight.config import AppConfig


class DrivingLogDialogTests(unittest.TestCase):
    def setUp(self):
        # Collect destroyed Tk widgets on the Tcl owner thread before workers start.
        gc.collect()
        self.root = tk.Tk()
        self.root.withdraw()
        self.root.update_idletasks()
        self.addCleanup(self._destroy)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.destination = Path(directory.name) / "行车.zip"
        self.cfg = AppConfig(recording_dir=directory.name)
        self.recorder = object()
        self.current = SimpleNamespace(
            session_id="11111111", created_local="2027-01-02T10:30:00", size_bytes=5 * 1024 * 1024,
            coverage="10:30:00 – 10:33:00", rotated=False, incomplete=False, active=True,
        )
        self.older = SimpleNamespace(
            session_id="22222222", created_local="2027-01-01T10:30:00", size_bytes=80 * 1024 * 1024,
            coverage="11:20:00 – 11:40:00", rotated=True, incomplete=True, active=False,
        )

    def _destroy(self):
        self.root.destroy()
        del self.root
        gc.collect()

    def wait_for_result(self, dialog):
        timeout = time.monotonic() + 3
        while dialog.poll_id is not None:
            self.assertLess(time.monotonic(), timeout)
            self.root.update()
            time.sleep(0.005)

    def test_current_default_history_export_and_folder(self):
        workers = []

        def scan(cfg, recorder):
            workers.append(threading.get_ident())
            return [self.current, self.older]

        def export(session, destination, recorder):
            workers.append(threading.get_ident())
            return destination

        with patch.object(ui, "list_sessions", side_effect=scan) as listing:
            dlg = ui.DrivingLogDialog(self.root, self.cfg, self.recorder)
            ui.open_driving_log(self.root, self.cfg, self.recorder)
            self.assertTrue(dlg.save.instate(["disabled"]))
            self.wait_for_result(dlg)
            listing.assert_called_once_with(self.cfg, self.recorder)
        self.assertEqual(dlg.picker.current(), 0)
        self.assertIn("当前", dlg.picker.get())
        self.assertIn("5.00 MiB", dlg.picker.get())
        self.assertIn(self.current.coverage, dlg.details["text"])
        dlg.picker.current(1)
        dlg.picker.event_generate("<<ComboboxSelected>>")
        self.root.update()
        self.assertIn("2027-01-01 10:30:00", dlg.picker.get())
        for text in (self.older.coverage, "已轮转", "缺失"):
            self.assertIn(text, dlg.details["text"])
        with (
            patch.object(ui, "export_session", side_effect=export) as exporting,
            patch.object(ui.filedialog, "asksaveasfilename", side_effect=["", str(self.destination)]),
        ):
            dlg.save.invoke()
            exporting.assert_not_called()
            dlg.save.invoke()
            self.assertTrue(dlg.picker.instate(["disabled"]))
            self.wait_for_result(dlg)
            exporting.assert_called_once_with(self.older, self.destination, self.recorder)
        self.assertNotIn(threading.get_ident(), workers)
        self.assertIn(self.destination.name, dlg.status["text"])
        with patch.object(ui.os, "startfile", create=True) as open_folder:
            dlg.folder.invoke()
            open_folder.assert_called_once_with(str(self.destination.parent))

    def test_no_sessions_refresh_and_export_failure(self):
        with patch.object(ui, "list_sessions", side_effect=[[], [self.older]]):
            dlg = ui.DrivingLogDialog(self.root, self.cfg, self.recorder)
            self.wait_for_result(dlg)
            self.assertIn("暂无有效", dlg.status["text"])
            self.assertTrue(dlg.save.instate(["disabled"]))
            dlg.refresh.invoke()
            self.wait_for_result(dlg)
        self.assertEqual(dlg.picker.current(), 0)
        with (
            patch.object(ui, "export_session", side_effect=OSError("磁盘空间不足")),
            patch.object(ui.filedialog, "asksaveasfilename", return_value=str(self.destination)),
        ):
            dlg.save.invoke()
            self.wait_for_result(dlg)
        self.assertIn("磁盘空间不足", dlg.status["text"])
        self.assertTrue(dlg.save.instate(["!disabled"]))
        self.assertFalse(dlg.folder.winfo_manager())

    def test_close_during_scan_cancels_tk_callback(self):
        release = threading.Event()
        finished = threading.Event()

        def scan(cfg, recorder):
            release.wait(2)
            finished.set()
            return []

        with patch.object(ui, "list_sessions", side_effect=scan):
            dlg = ui.DrivingLogDialog(self.root, self.cfg, self.recorder)
            dlg.win.destroy()
            release.set()
            self.assertTrue(finished.wait(1))
            self.assertIsNone(dlg.poll_id)
