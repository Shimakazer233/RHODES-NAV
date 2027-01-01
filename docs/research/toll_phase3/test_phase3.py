"""Verify freshly generated tables and adversarial state boundaries."""

import csv
import json
import sqlite3
import tempfile
import wave
from pathlib import Path
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "toll_phase2"))
from location import continuation
from main import verify
from resources import SCHEMA
from ets2_greenlight.audio import VoiceAnnouncer
from policy import Arms, Frame, Shadow
from trials import TARGET, unavoidable

OUT = Path(sys.argv.pop(1)) if __name__ == "__main__" else Path(__file__).parent / "results"


def read(name):
    with (OUT / (name + ".tsv")).open(encoding="utf8") as f:
        return list(csv.DictReader(f, delimiter="\t"))


def subset(table, **fields):
    return [r for r in read(table) if all(r[k] == str(v) for k, v in fields.items())]


def total(rows, column):
    return sum(int(r[column]) for r in rows)


class DecisionTests(unittest.TestCase):
    def test_no_backfill(self):
        arms = Arms()
        for t in (0, 0.1, 0.5, 0.6):
            self.assertEqual(arms.observe(t, {"A": 1, "B": 3}), ("A", None))
        self.assertEqual(arms.observe(0.7, {"A": 1, "B": 3}), ("A", "A"))

    def test_unknown_and_rejoin(self):
        graph = {1: [2, 3], 2: [4], 3: [4]}
        self.assertTrue(unavoidable(graph, 1, 4))
        for branch in ([], [1], [2, 5]):
            graph[3] = branch
            self.assertFalse(unavoidable(graph, 1, 4))

    def test_repeated_node_and_real_fork_never_merge(self):
        other = SimpleNamespace(key=(2, 3))
        last = (0, 0, 0)
        self.assertFalse(continuation(None, (1, 2, 3, 2), 0, other, last, 0, 0))
        idx = SimpleNamespace(
            movement=lambda a, b: ((9, 0, 1, False), ""),
            owners=lambda a: {9: (0, 0, {"0->1": {}, "0->2": {}})},
        )
        self.assertFalse(continuation(idx, (1, 2, 3), 0, other, last, 0, 0))

    def test_gap_and_missing_data_cancel(self):
        for change in (
            {"valid": False},
            {"trusted": False},
            {"conflict": True},
            {"unresolved": True},
            {"speed": 0},
            {"speed": float("nan")},
            {"event": "pause"},
            {"revision": 1},
        ):
            c = Shadow()
            for i in range(2):
                c.step(Frame(i / 10, 150, 20, TARGET))
            self.assertTrue(c.pending)
            c.step(
                Frame(
                    0.2,
                    150,
                    change.get("speed", 20),
                    TARGET,
                    **{k: v for k, v in change.items() if k != "speed"}
                )
            )
            self.assertFalse(c.pending)
            self.assertFalse(c.spoken)
        c = Shadow()
        for t in (0.0, 0.1, 1.0):
            c.step(Frame(t, 150, 20, TARGET))
        self.assertFalse(c.spoken)

    def test_revalidation_boundary(self):
        for d, expected in ((100.0, 1), (99.99, 0)):
            c = Shadow()
            for i in range(3):
                c.step(Frame(i / 10, d + 4 - i * 2, 20, TARGET))
            self.assertEqual(len(c.spoken), expected)

    def test_matrix_complete(self):
        baseline = subset("matrix", mode="D0", busy="idle")
        grid = {(int(r["distance"]), r["route"], r["lag"]) for r in baseline}
        self.assertEqual(len(grid), 84)
        for r in baseline:
            if r["lag"] == "never":
                self.assertFalse(r["refresh"])
            else:
                lag = float(r["refresh"].split("@")[0]) - float(r["confirm"].split("@")[0])
                self.assertTrue(-0.0001 <= lag - float(r["lag"]) < 0.1)

    def test_conflict_and_unobservable_prefix(self):
        for busy in ("exit", "idle"):
            for mode in ("D1", "D2", "D3"):
                rows = subset("matrix", mode=mode, busy=busy, route="bypass")
                self.assertEqual(len(rows), 42)
                self.assertEqual(total(rows, "post_confirm") + total(rows, "stale_pending"), 0)
                if mode != "D1":
                    self.assertEqual(total(rows, "starts") + total(rows, "icons"), 0)
        self.assertEqual(
            total(subset("matrix", route="bypass", mode="D1", busy="idle"), "pre_split"), 35
        )
        self.assertGreater(
            total(subset("matrix", route="bypass", mode="D0", busy="exit"), "post_confirm"), 0
        )

    def test_wait_cost(self):
        rows = subset("matrix", route="through", mode="D3", busy="idle")
        self.assertEqual(total(rows, "starts"), 35)
        self.assertEqual(total(rows, "after") + total(rows, "late"), 0)
        self.assertTrue(
            all(r["miss"] == "1" if r["distance"] == "100" else r["starts"] == "1" for r in rows)
        )

    def test_icon_refresh_and_revoke(self):
        controller = Shadow()
        for i in range(10):
            controller.step(
                Frame(i / 10, 200 - i * 2, 20, TARGET, revision=int(i >= 2), valid=i != 6)
            )
        self.assertEqual(len(controller.log.events["show"]), 1)
        self.assertEqual(controller.log.events["hide"], [(0.6, 188)])
        self.assertEqual(len(controller.log.events["start"]), 1)
        for table in ("matrix", "queue", "timing"):
            rows = subset(table, mode="D3") if table != "timing" else read(table)
            self.assertEqual(total(rows, "repeated_icons") + total(rows, "duplicates"), 0)

    def test_side_incomplete(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript(SCHEMA)
        with self.assertRaisesRegex(ValueError, "count"):
            verify(db, {"members": 1})
        db.execute("INSERT INTO member VALUES(9,2,1)")
        with self.assertRaisesRegex(ValueError, "unbound"):
            verify(db, {"members": 1})
        db.execute("DELETE FROM member")
        db.execute("INSERT INTO action VALUES(3,1,'sample','{}')")
        with self.assertRaisesRegex(ValueError, "orphan"):
            verify(db, {"members": 0})

    def test_toll_never_displaces_existing_announcements(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "silence.wav"
            with wave.open(str(path), "wb") as stream:
                stream.setparams((1, 2, 8000, 0, "NONE", "NONE"))
                stream.writeframes(bytes(1600))
            player = VoiceAnnouncer(path, dry_run=True)
            for priority, tag in ((7, "exit"), (6, "limit"), (5, "green_wave"), (10, "stop")):
                self.assertTrue(player.trigger_async(priority=priority, tag=tag))
                self.assertFalse(player.trigger_async(priority=4, tag="toll"))
                self.assertEqual(player.cancel_by_tag("toll"), 0)
                self.assertEqual(player.cancel_by_tag(tag), 1)

    def test_private_slot(self):
        rows = {r["case"]: r for r in subset("queue", timing="dynamic")}
        for case in (
            "blocked",
            "untrusted",
            "off",
            "far_same",
            "load",
            "jump",
            "swap",
            "queue_divert",
            "no_nav",
            "inside",
        ):
            self.assertEqual(rows[case]["starts"], "0", case)
        for case in ("limit", "exit"):
            self.assertTrue(rows[case]["start"].startswith("3.500@"))
        for case in ("continuous", "loop"):
            self.assertEqual(rows[case]["starts"], "2")
        for case in ("return", "pause", "reverse", "jitter", "stop", "reroute"):
            self.assertEqual(rows[case]["starts"], "1")
        self.assertTrue(rows["stop"]["preempt"])
        self.assertTrue(rows["speed_jump"]["cancel"])

    def test_speed_distribution(self):
        rows = subset("timing", timing="dynamic")
        self.assertEqual(len(rows), 5)
        self.assertTrue(all(10 < float(r["lead_s"]) < 25 for r in rows))
        self.assertGreater(float(subset("timing", case="queue", timing="500m")[0]["lead_s"]), 45)


@unittest.skipUnless((OUT / "topology.tsv").exists(), "synthetic run")
class MapChecks(unittest.TestCase):
    def test_directions_and_exclusions(self):
        summary = json.loads((OUT / "summary.json").read_text())
        for mode in ("official", "active"):
            rows = subset("topology", map=mode)
            self.assertEqual(len(rows), 14)
            self.assertEqual(total(rows, "confirmed500"), 12)
            self.assertTrue(
                all((r["confirmed500"] == "0") == r["case"].startswith("PL") for r in rows)
            )
            weigh = summary[mode]["weigh"]
            self.assertEqual(len(weigh), 4)
            self.assertTrue(all(item[0] == "no_action" for item in weigh.values()))
            fr = subset("france", map=mode, net_gap=536)
            self.assertEqual(
                [r["station"] for r in fr], ["381877441177059329", "381781013964521473"]
            )

    def test_real_branches(self):
        rows = subset("map_forks", route="bypass", mode="D3")
        self.assertEqual(len(rows), 5)
        self.assertEqual(total(rows, "starts"), 0)
        self.assertTrue(all(r["choice"] == "ramp" for r in rows))
        through = subset("map_forks", route="through", mode="D3")
        self.assertEqual(total(through,"starts"),3)
        self.assertEqual(total(through,"icons"),4)
        self.assertEqual(total(through,"duplicates")+total(through,"repeated_icons"),0)

    def test_legacy_no_new_false_positives(self):
        rows = subset("legacy_pairs", positive=0)
        self.assertEqual([r["case"] for r in rows if int(r["wrong_alert"])], ["unmapped8"] * 2)
        self.assertTrue(all(int(r["matched"]) > 0 for r in read("performance")))


@unittest.skipUnless((OUT / "ablation.tsv").exists(), "no captures")
class FieldChecks(unittest.TestCase):
    def test_exact_ablations(self):
        self.assertEqual([int(r["lost"]) for r in subset("ablation", version="combined")], [43, 29])
        for version in ("road", "local", "anchor", "merge", "simple", "joint"):
            rows = subset("ablation", version=version)
            self.assertEqual(total(rows, "target_restored"), 262)
            self.assertEqual(total(rows, "lost"), 0)
        for version, counts in (("road", [332, 342, 311]), ("simple", [369, 346, 336])):
            rows = subset("windows", version=version, window="fixed")
            self.assertEqual([int(r["valid"]) for r in rows], counts)
            self.assertEqual(total(rows, "after_entry") + total(rows, "wrong_direction"), 0)

    def test_fork_real_time(self):
        (row,) = subset("fork", trip=2, margin=1.5)
        self.assertEqual(
            [int(row[k]) for k in ("first", "confirmed", "last_frame", "reroute_frame")],
            [1068, 1070, 1080, 1084],
        )
        self.assertEqual(
            subset("seams", trip=2, version="baseline", frame=1081)[0]["reason"], "pose"
        )
        (r,) = subset("drives", mode="D3", version="simple", trip=2, station="M")
        self.assertEqual((r["old_frames"], r["closest_m"], r["starts"]), ("11", "768.9", "0"))
        self.assertAlmostEqual(
            float(r["refresh"].split("@")[0]) - float(r["confirm"].split("@")[0]), 1.422
        )
        self.assertEqual(total(subset("drives", mode="D3", version="simple"), "starts"), 3)
        guarded = subset("drives", mode="guarded")
        self.assertEqual(len(guarded),16)
        self.assertEqual(total(guarded, "starts") + total(guarded, "icons"), 0)

    def test_missing_parallel_counterexample(self):
        for version in ("road", "simple", "joint"):
            rows = subset("controls", version=version, trip=1, trial="missing8")
            self.assertEqual(
                (total(rows, "total"), total(rows, "candidates"), total(rows, "starts")),
                (157, 139, 3),
            )
            for trial in ("high", "reverse", "known8", "right25", "missing_y"):
                self.assertEqual(
                    total(subset("controls", trial=trial, version=version), "candidates"), 0
                )
        self.assertEqual(
            total(read("controls"), "restricted_icons")
            + total(read("controls"), "restricted_starts"),
            0,
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
