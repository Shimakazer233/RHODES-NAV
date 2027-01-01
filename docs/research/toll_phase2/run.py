"""Rebuild both independent samples. Persist only de-identified, aggregate and case tables."""
import argparse
import csv
import json
import tempfile
import time
from collections import Counter
from pathlib import Path

from resources import base, build_side, read_side, members_from, TOLL, WEIGHT, unsigned, signed
from routing import DirectedIndex, audit, first_break, scan
from passages import analyse, read_zones
from experiments import Comparison, inputs, bench, filtered
from position import RoadGrid
from replay import historic, drive, deviations
from diagnostic import Observer, selfcheck
from continuous import extra

HEADERS = {
    "bindings": "prefab kind slot node outcome",
    "connections": "prefab entry exit raw_paths raw_hits ordinary_paths ordinary_hits category triggers first_m last_m eligible chord_category",
    "passes": "case prefab entry exit method first_s confirm_s confirmed500 confirmed300 first_reject action_class first_m last_m play_s late wrong_candidate wrong_alert unbound_frames at_entry after_entry",
    "pairs": "case positive method candidate alert wrong_alert lost_positive first_reject first_tick confirm_tick",
    "exceptions": "type uid evidence category",
    "timing": "case scenario crossing_s starts_before_entry_s",
    "performance": "method cold_sql warm_sql median_us p95_us",
}


def exceptions(index, zones, details):
    actions = [(z.uid,z.token) for z in zones.values() if z.command in TOLL]
    # Reconstruct stage-one spatial screening labels solely to enumerate its exceptions.
    points = {z.uid:z.points for z in zones.values()}
    matched = set()
    for uid, token in actions:
        if not points[uid]:
            yield "trigger",uid,token,"unknown"
            continue
        x,z = [sum(axis)/len(axis) for axis in zip(*points[uid])]
        near = index._conn.execute("""SELECT uid,(x-?)*(x-?)+(z-?)*(z-?) AS d
            FROM prefabs WHERE x BETWEEN ? AND ? AND z BETWEEN ? AND ? ORDER BY d,uid LIMIT 1""",
            (x,x,z,z,x-200,x+200,z-200,z+200)).fetchone()
        if near and near[1] < 40000 and unsigned(near[0]) in details:
            matched.add(unsigned(near[0]))
            continue
        label = "unknown"
        if token == "toll_tunn_is":
            label = "tunnel_candidate"
        elif zones[uid].command == "_pay_toll":
            label = "preset_payment_unknown_structure"
        yield "trigger",uid,token,label
    for k in details:
        if k in matched:
            continue
        internal,_ = details[k]
        name = Path(index.get_prefab_attrs(k)[3]).stem
        label = "unknown"
        if "weigh_station" in name:
            label = "weigh_candidate"
        elif internal:
            label = "internal_" + "+".join(sorted(internal))
        yield "prefab",k,name,label


def investigate(mode, index, archives, side, tables):
    members = members_from(side)
    index.attach(side)
    summary = {"fingerprint":index.map_fingerprint, "mode":index.index_mode,
               "game":index.game_version, "parser":index.parser_version}
    summary["audit"], tables["bindings"] = audit(index,members)
    cases, edges = inputs(index,members)
    summary["breaks"] = {name:first_break(index,base.frame(index,path,500))
                         for name,_,path in cases[:7]}
    for name,key,path in cases[:7]:
        index.reset_tracking()
        hits,_ = scan(index,base.frame(index,path,500))
        assert any(r[:3] == key for r in hits), name
    zones = read_zones(side)
    summary["toll_zones"] = dict(Counter(z.shape for z in zones.values() if z.command in TOLL))
    summary["action_counts"] = dict(side.execute(
        "SELECT command,count(*) FROM action JOIN action_def USING(token) GROUP BY command"))
    start = time.perf_counter()
    results, details, raw = analyse(index,side,archives,zones)
    summary["geometry_s"] = round(time.perf_counter()-start,3)
    chord,_,_ = analyse(index,side,archives,zones,linear=True)
    summary["chord_changed"] = sum(chord[k].kind != v.kind for k,v in results.items())
    summary["raw"] = dict(Counter(r.kind for r in raw.values()))
    summary["ordinary"] = dict(Counter(r.kind for r in results.values()))
    summary["eligible"] = sum(r.eligible for r in results.values())
    tables["connections"] = [(*key,raw[key].paths,raw[key].touched,r.paths,r.touched,r.kind,
                              "|".join(map(str,r.zones)),r.minimum,r.maximum,int(r.eligible),chord[key].kind)
                             for key,r in sorted(results.items())]
    tables["exceptions"] = list(exceptions(index,zones,details))
    summary["exceptions"] = dict(Counter(row[-1] for row in tables["exceptions"]))
    start = time.perf_counter()
    grid = RoadGrid(index)
    summary["grid_s"] = round(time.perf_counter()-start,3)
    comp = Comparison(index,results,grid)
    try:
        tables["passes"] = [row for case in cases for row in comp.passes(*case)]
        tables["pairs"] = list(comp.paired(cases[0][2],edges))
    finally:
        comp.close()
    summary["french_pair"], additional = extra(index,grid,results,members,cases,edges)
    tables["passes"].extend(additional)
    tables["performance"] = list(bench(index,results,grid,[p for _,_,p in cases[:6]]))
    tables["timing"] = []
    for name,_,path in cases[:6]:
        for scenario in ("normal","ramp","queue","reroute","exit_limit","blocked"):
            crossing, starts = drive(index,results,grid,path,scenario)
            tables["timing"].append((name,scenario,crossing,"|".join(map(str,starts))))
    summary["deviations"] = deviations(index,results,grid,cases[0][2],edges)
    summary["weigh"] = {}
    for k in details:
        if "weigh_station" in index.get_prefab_attrs(k)[3]:
            movement = index.movement(members[k][1],members[k][0])
            assert movement[0] and not filtered([(k,1,0,20)],results)
            x,z = index._conn.execute("SELECT x,z FROM prefabs WHERE uid=?",(signed(k),)).fetchone()
            near = [zone.token for zone in zones.values() if zone.command in WEIGHT and
                    any((a-x)**2+(b-z)**2 < 200**2 for a,b in zone.points)]
            summary["weigh"][str(k)] = results[k,1,0].kind, near
    if mode == "active":
        history_index = base.MapIndex.load_sqlite(index._sqlite_path)
        try:
            summary["historic"] = historic(history_index,grid)
        finally:
            history_index.close()
        selfcheck(Observer(index,grid,results))
    return summary


def export(out, reports, data):
    out.mkdir(parents=True,exist_ok=False)
    for table,header in HEADERS.items():
        with (out/(table+".tsv")).open("x",encoding="utf8",newline="") as stream:
            writer = csv.writer(stream,delimiter="\t",lineterminator="\n")
            writer.writerow(["map",*header.split()])
            for mode,tables in data.items():
                for row in tables[table]:
                    assert len(row)==len(header.split())
                    writer.writerow([mode,*[round(x,3) if isinstance(x,float) else x for x in row]])
    (out/"summary.json").write_text(json.dumps(reports,ensure_ascii=False,indent=2)+"\n",encoding="utf8")


def main():
    cli = argparse.ArgumentParser()
    cli.add_argument("--out",type=Path,required=True,help="Fresh directory for sanitized output")
    opts = cli.parse_args()
    if opts.out.exists():
        raise FileExistsError("choose a new directory")
    env = base.builder.detect_ets2_environment()
    active = base.ROOT/"data/map_index_v2.sqlite"
    if env.game_version != "1.62.4.2s":
        raise ValueError("fixed cases require ETS2 1.62.4.2s")
    base.transitions()
    reports, data = {}, {}
    with tempfile.TemporaryDirectory(prefix="toll_phase2_") as folder:
        root = Path(folder)
        start = time.perf_counter()
        db, official = base.build_reference(env.game_dir,root,env.game_version)
        reports["reference_build_s"] = round(time.perf_counter()-start,3)
        for mode,path,archives in (("official",db,official),("active",active,env.archives)):
            index = (DirectedIndex.load_runtime(path,env) if mode=="active"
                     else DirectedIndex.load_sqlite(path,runtime=True))
            if not index.is_loaded:
                raise ValueError(index.load_error)
            side_path = root/(mode+".db")
            start = time.perf_counter()
            counts = build_side(index,archives,side_path)
            counts["side_s"] = round(time.perf_counter()-start,3)
            counts["bytes"] = side_path.stat().st_size
            side = read_side(side_path,index)
            try:
                data[mode] = {}
                reports[mode] = investigate(mode,index,archives,side,data[mode])
                reports[mode]["build"] = counts
                if index.file_changed():
                    raise ValueError("map changed during test")
                print(mode,counts,flush=True)
            finally:
                side.close()
                index.close()
        if base.builder.detect_ets2_environment().map_fingerprint != env.map_fingerprint:
            raise ValueError("environment changed during test")
    export(opts.out,reports,data)


if __name__ == "__main__":
    main()
