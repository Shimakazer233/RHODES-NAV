"""Synthetic edge cases plus verification of the two archived table sets."""
import csv
import json
import sqlite3
import tempfile
import threading
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace

from resources import base, bind, signed, unsigned
from routing import resolve
from passages import Zone, classify, entry_fraction
from replay import Encounter
from ets2_greenlight.audio import VoiceAnnouncer


class EvidenceTests(unittest.TestCase):
    def test_signed_roundtrip(self):
        for value in (0,1,2**63-1,2**63,2**64-1):
            self.assertEqual(unsigned(signed(value)),value)

    def test_stale_identity(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE identity(a,b,c)")
        db.execute("INSERT INTO identity VALUES('map','parser','2.3')")
        idx = SimpleNamespace(map_fingerprint="map",parser_version="parser",schema_version="2.3")
        bind(db,idx)
        for key in vars(idx):
            changed = SimpleNamespace(**vars(idx))
            setattr(changed,key,"wrong")
            with self.assertRaises(ValueError):
                bind(db,changed)

    def test_unique_pair(self):
        a = (0,32,{"0->1":{}},True)
        b = (1,32,{"0->1":{}},True)
        self.assertEqual(resolve({2:a,3:b},{2:b},False),((2,0,1,True),""))
        self.assertEqual(resolve({2:b},{2:a},False)[1],"direction")
        self.assertEqual(resolve({2:a},{2:b},True)[1],"ambiguous")
        self.assertEqual(resolve({2:a,3:a},{2:b,3:b},False)[1],"ambiguous")
        self.assertEqual(resolve({2:(0,8,{},True)},{2:b},False)[1],"topology")
        self.assertEqual(resolve({2:a},{},False)[1],"road_or_binding")

    def test_geometry(self):
        circle = Zone(1,"toll_start","x","circle_model",((0,0),),1)
        square = Zone(2,"toll_end","y","polygon_model",((-1,-1),(1,-1),(1,1),(-1,1)),0)
        crossing = [(-2,0),(2,0)]
        bypass = [(-2,3),(2,3)]
        for shape in (circle,square):
            self.assertAlmostEqual(entry_fraction(*crossing,shape),.25)
            self.assertIsNone(entry_fraction(*bypass,shape))
            self.assertEqual(classify([crossing,bypass],[shape]).kind,"partial")
            self.assertEqual(classify([bypass],[shape]).kind,"bypass")
            self.assertFalse(classify([crossing],[shape],True).eligible)
        result = classify([crossing],[circle,square])
        self.assertTrue(result.eligible)
        self.assertEqual(result.touched,1)
        self.assertEqual(len(result.zones),2)

    def test_payment_only(self):
        pay = Zone(7,"_pay_toll","x","circle_model",((0,0),),5)
        line = [[(-10,0),(10,0)]]
        self.assertFalse(classify(line,[pay]).eligible)
        self.assertFalse(classify(line,[]).eligible)
        self.assertFalse(classify(line,[Zone(8,"toll_end","x","unknown",((0,0),),0)]).eligible)

    def test_preserved_transitions(self):
        base.transitions()

    def test_two_stations_and_revisit(self):
        # Separate IDs even at short gaps. Re-arm only at an externally established new occurrence.
        locks = {}
        starts = []
        for station, occurrence in [(1,0),(1,0),(2,0),(1,1)]:
            encounter = locks.setdefault((station,occurrence),Encounter())
            for distance in (520,500,490,480,470,0,-2):
                if encounter.step(True,distance,20,False):
                    starts.append((station,occurrence))
        self.assertEqual(starts,[(1,0),(2,0),(1,1)])

    def test_cancel_while_busy(self):
        encounter = Encounter()
        for d in (500,490,480):
            self.assertFalse(encounter.step(True,d,20,True))
        self.assertTrue(encounter.pending)
        self.assertFalse(encounter.step(False,470,20,False))
        self.assertFalse(encounter.pending)
        self.assertFalse(encounter.step(True,0,20,False))
        self.assertFalse(encounter.step(True,500,20,False))

    def test_independent_queue_and_stop(self):
        with tempfile.TemporaryDirectory() as tmp:
            silent = Path(tmp)/"quiet.wav"
            with wave.open(str(silent),"wb") as stream:
                stream.setparams((1,2,8000,0,"NONE","NONE"))
                stream.writeframes(bytes(16000))
            player = VoiceAnnouncer(silent,dry_run=True,simulate_dry_run_duration=True)
            self.assertTrue(player.trigger_async(priority=7,tag="exit"))
            self.assertFalse(player.trigger_async(priority=4,tag="toll"))
            self.assertEqual(player.cancel_by_tag("toll"),0)
            self.assertEqual(player.cancel_by_tag("exit"),1)
            self.assertTrue(player.trigger_async(priority=4,tag="toll"))
            self.assertEqual(player.cancel_by_tag("toll"),1)
            started = threading.Event()
            stop = threading.Event()
            results = []
            player.start()
            try:
                self.assertTrue(player.trigger_async(priority=4,tag="toll",on_done=results.append,
                                                     on_start=lambda *_: started.set()))
                self.assertTrue(started.wait(2))
                self.assertTrue(player.trigger_async(priority=10,tag="stop",on_start=lambda *_: stop.set()))
                self.assertTrue(stop.wait(2))
                self.assertTrue(results[0].preempted)
            finally:
                player.stop()


class OutputTests(unittest.TestCase):
    def rows(self, table, mode):
        path = Path(__file__).parent/"results"/(table+".tsv")
        with path.open(encoding="utf8") as file:
            return [r for r in csv.DictReader(file,delimiter="\t") if r["map"] == mode]

    def test_audit_and_ablation(self):
        for mode,count in [("active",651),("official",656)]:
            bindings = self.rows("bindings",mode)
            self.assertEqual(len(bindings),136)
            self.assertTrue(all(row["outcome"]=="restored" for row in bindings))
            connections = self.rows("connections",mode)
            self.assertEqual(len(connections),count)
            passes = self.rows("passes",mode)
            for method,expected in zip(("A2","A32","B","B1","B2","B3"),(2,6,3,6,6,6)):
                group = [r for r in passes if r["method"]==method][:6]
                self.assertEqual(sum(int(r["confirmed500"]) for r in group),expected)
            self.assertEqual(sum(row["category"]=="weigh_candidate" for row in self.rows("exceptions",mode)),4)

    def test_counterexamples_retained(self):
        summary = json.loads((Path(__file__).parent/"results"/"summary.json").read_text(encoding="utf8"))
        for mode in ("official","active"):
            pairs = {(r["case"],r["positive"]):r for r in self.rows("pairs",mode) if r["method"]=="B3"}
            for case in ("parallel8","parallel25","bridge","reverse","branch","offroute"):
                self.assertEqual(pairs[case,"1"]["alert"],"1")
                self.assertEqual(pairs[case,"0"]["alert"],"0")
            self.assertEqual(pairs["identical","1"]["lost_positive"],"1")
            self.assertEqual(pairs["unmapped8","0"]["wrong_alert"],"1")
            self.assertEqual(summary[mode]["deviations"]["delayed_branch_starts"]["5"],[4])
            for r in self.rows("timing",mode):
                starts = r["starts_before_entry_s"]
                if r["scenario"] == "blocked":
                    self.assertFalse(starts)
                else:
                    self.assertGreater(float(starts),0)

    def test_continuous_and_holdout(self):
        summary = json.loads((Path(__file__).parent/"results"/"summary.json").read_text(encoding="utf8"))
        for mode in ("official","active"):
            pair = summary[mode]["french_pair"]
            self.assertEqual(pair["net_gap"],536)
            self.assertEqual([uid for uid,_ in pair["starts"]],[381877441177059329,381781013964521473])
            rows = [r for r in self.rows("passes",mode) if r["method"]=="B3"]
            holdout = [r for r in rows if r["case"].startswith("GR-")]
            self.assertEqual(len(holdout),6)
            self.assertTrue(all(r["confirmed500"]=="1" for r in holdout))
            self.assertTrue(all(r["wrong_alert"]=="0" for r in rows))
            self.assertTrue(all(r["after_entry"]=="0" for r in rows[:6]))


if __name__ == "__main__":
    unittest.main()
