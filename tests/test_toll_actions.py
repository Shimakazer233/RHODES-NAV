"""Effective trigger definitions, side publication and diagnostic boundaries."""

from contextlib import closing
from itertools import permutations
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

from ets2_greenlight.map_builder import DetectedEts2Env, MapIndexBuilder
from ets2_greenlight.scs_archive import LayeredScsFs
from ets2_greenlight.toll_data import build_side
from ets2_greenlight.toll_index import TollIndex, TollStore
from test_partial_index_phase3a import _make_base_two_sector_world


def action(token, command, image=""):
    return (
        f'trigger_action : trig_action.{token} {{\n'
        f'    command: "{command}"\n'
        f'    str_params[]: "{image}"\n'
        '}\n'
    )


class TollActionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.main = self.root / "map.sqlite"
        self.world = self.root / "layer" / "def" / "world"
        self.world.mkdir(parents=True)
        self.env = DetectedEts2Env(
            game_dir=self.root,
            game_version="1.62.4.2s",
            archives=[*_make_base_two_sector_world(self.root), self.root / "layer"],
            map_fingerprint="actions",
        )
        self.builder = MapIndexBuilder(self.main, diag_log_dir=self.root / "logs")
        self.sequence = 0

    def write(self, suffix, text):
        path = self.world / f"trigger_action.{suffix}.sii"
        path.write_text(text, encoding="utf8")

    def build(self):
        self.sequence += 1
        dest = self.root / f"side-{self.sequence}.sqlite"
        self.assertEqual(self.builder.build_sync(env=self.env, allow_partial=True).state, "ready")
        with closing(TollIndex.load_runtime(self.main, self.env)) as index:
            self.assertTrue(index.is_loaded, index.load_error)
            build_side(index, self.env.archives, dest, threading.Event(), allow_partial=True)
            index.validate(dest, allow_partial=True)
        with closing(sqlite3.connect(dest.as_uri() + "?mode=ro", uri=True)) as db:
            return db.execute(
                "SELECT token,command,path,defaults FROM action_def JOIN source ON source=id ORDER BY token"
            ).fetchall()

    def test_all_hud_summary_and_order_independent_source(self):
        first = action("banner", "hud_message", "/z.mat")
        second = action("banner", "hud_message", "/a.mat")
        extra = action("greeting", "hud_message", "road // # {example}")
        self.write("b", action("banner", "hud_message", "/c.mat") + extra)
        self.write("a", first + second + extra + action("gate", "toll_start"))
        with self.assertLogs("ets2_greenlight.toll_data", "INFO") as messages:
            rows = self.build()
        self.assertEqual(len(messages.output), 1)
        for expected in ("合并 2 组", "banner", "greeting", "hud_message", "layer/def/world/trigger_action.b.sii"):
            self.assertIn(expected, messages.output[0])
        self.assertEqual([r[:2] for r in rows], [
            ("banner", "hud_message"), ("gate", "toll_start"), ("greeting", "hud_message")
        ])
        self.assertIn("/a.mat", rows[0][3])
        self.write("a", second + first + extra + action("gate", "toll_start"))
        original = LayeredScsFs.list_dir_merged

        def reversed_files(fs, *args, **kwargs):
            directories, files = original(fs, *args, **kwargs)
            return directories, list(reversed(files))

        with patch.object(LayeredScsFs, "list_dir_merged", reversed_files):
            self.assertEqual(rows, self.build())

    def assert_conflict(self, *commands):
        for i, command in enumerate(commands):
            self.write(i, action("shared", command))
        with self.assertRaisesRegex(ValueError, "duplicate effective trigger action") as caught:
            self.build()
        message = str(caught.exception)
        self.assertIn("shared", message)
        for i, command in enumerate(commands):
            self.assertIn(f"trigger_action.{i}.sii ({command})", message)

    def test_toll_conflict(self):
        self.assert_conflict("toll_start", "toll_start")
        self.assert_conflict("_pay_toll", "toll_onetime")

    def test_weigh_conflict(self):
        self.assert_conflict("weigh_req", "weigh_check")

    def test_mixed_conflict_in_every_order(self):
        for commands in set(permutations(("hud_message", "hud_message", "toll_end"))):
            with self.subTest(commands=commands):
                self.assert_conflict(*commands)

    def test_unknown_and_non_message_commands(self):
        self.assert_conflict("custom_action", "custom_action")
        self.assert_conflict("hud_message", "hud_activate")

    def test_ambiguous_or_missing_command_cannot_pass_as_hud(self):
        self.write("a", action("notice", "hud_message"))
        for body in (
            'name: "unknown" // command: "hud_message"\n',
            'command: "hud_message" command: "weigh_req"',
            'command: "hud_message" @include "unknown.sui"',
            'command: "hud_message" command: invalid',
        ):
            with self.subTest(body=body):
                self.write("b", "trigger_action : trig_action.notice {" + body + "}")
                with self.assertRaisesRegex(ValueError, "notice.*unknown"):
                    self.build()

    def test_truncated_declaration_still_counts_as_an_unknown_definition(self):
        self.write("a", action("notice", "hud_message"))
        self.write("b", 'trigger_action : trig_action.notice { command: "hud_message"')
        with self.assertRaisesRegex(ValueError, "notice.*unknown"):
            self.build()

    def test_only_the_effective_layer_contributes_each_path(self):
        lower = self.root / "lower"
        world = lower / "def" / "world"
        world.mkdir(parents=True)
        (world / "trigger_action.a.sii").write_text(action("banner", "toll_start"), encoding="utf8")
        self.env.archives.insert(-1, lower)
        self.write("a", action("banner", "hud_message"))
        self.write("b", action("banner", "hud_message"))
        self.assertEqual(self.build()[0][:2], ("banner", "hud_message"))
        self.env.archives[-2:] = reversed(self.env.archives[-2:])
        with self.assertRaisesRegex(ValueError, "lower/def/world/trigger_action.a.sii"):
            self.build()

    def test_worker_replaces_old_side_with_grade_index(self):
        self.build()
        dest = self.main.with_suffix(".toll.sqlite")
        (self.root / "side-1.sqlite").rename(dest)
        with closing(sqlite3.connect(dest)) as db:
            db.execute("UPDATE identity SET version=4")
            db.execute("DROP TABLE node_tangent")
            db.commit()
        store = TollStore(threading.RLock(), lambda: self.env)
        self.addCleanup(store.reset)
        store._prepare(self.main, self.env, threading.Event(), True)
        self.assertEqual(store.state, "ready")
        side = store.index.side
        self.assertEqual(side.execute("SELECT version FROM identity").fetchone(), (5,))
        side.execute("SELECT node, tx, ty, tz FROM node_tangent")
        self.assertEqual(list(self.root.glob("*.tmp")), [])

    def test_worker_logs_rejection_and_does_not_publish(self):
        self.write("a", action("mixed", "hud_message"))
        self.write("b", action("mixed", "toll_start"))
        self.assertEqual(self.builder.build_sync(env=self.env).state, "ready")
        store = TollStore(threading.RLock(), lambda: self.env)
        self.addCleanup(store.reset)
        with self.assertLogs("ets2_greenlight.toll_index", "WARNING") as messages:
            store._prepare(self.main, self.env, threading.Event(), True)
        self.assertEqual(store.state, "failed")
        self.assertFalse(self.main.with_suffix(".toll.sqlite").exists())
        self.assertEqual(list(self.root.glob("*.tmp")), [])
        for expected in ("构建临时库", "ValueError", "mixed", "hud_message", "toll_start", "拒绝"):
            self.assertIn(expected, messages.output[0])
