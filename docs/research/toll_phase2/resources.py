"""Read effective v907 resources into a throwaway, environment-bound SQLite file."""
import json
import re
import sqlite3
import struct
import sys
from collections import Counter
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import toll_probe as base
from ets2_greenlight.map_builder import i64_to_u64 as unsigned, u64_to_i64 as signed
from ets2_greenlight.scs_archive import LayeredScsFs

parser = base.parser
TOLL = {"toll_start", "toll_end", "toll_onetime", "_pay_toll"}
WEIGHT = {"weigh_req", "weigh_check"}
SCHEMA = """
CREATE TABLE identity(fingerprint TEXT, parser TEXT, schema_version TEXT);
CREATE TABLE source(id INTEGER PRIMARY KEY, layer INTEGER, path TEXT);
CREATE TABLE unavailable(path TEXT PRIMARY KEY);
CREATE TABLE prefab(uid INTEGER PRIMARY KEY, sector INTEGER, ppd INTEGER, origin INTEGER,
                    trust INTEGER, error REAL);
CREATE TABLE member(node INTEGER, prefab INTEGER, idx INTEGER,
                    PRIMARY KEY(node,prefab), UNIQUE(prefab,idx));
CREATE TABLE action_def(token TEXT PRIMARY KEY, command TEXT, source INTEGER, defaults TEXT);
CREATE TABLE zone(uid INTEGER PRIMARY KEY, source INTEGER, flags INTEGER, nodes TEXT,
                  xyz TEXT, radius REAL, shape TEXT);
CREATE TABLE action(uid INTEGER, ordinal INTEGER, token TEXT, overrides TEXT,
                    PRIMARY KEY(uid,ordinal));
"""


def decode_trigger(reader):
    cursor = parser._BinReader(reader.buf)
    cursor.pos = reader.pos + 4
    uid = cursor.u64()
    cursor.skip(40)
    flags = cursor.u32()
    cursor.skip(1)
    cursor.skip_u64_array()
    nodes = cursor.read_u64_array()
    actions = []
    for ordinal in range(cursor.u32()):
        token = parser.decode_token64(cursor.u64())
        count = cursor.i32()
        params = None
        if count >= 0:
            params = {
                "numbers": [cursor.f32() for _ in range(count)],
                "strings": [cursor.u64_str() for _ in range(cursor.u32())],
                "links": cursor.read_u64_array(),
                "range": cursor.f32(),
                "type": cursor.u32(),
            }
        actions.append((signed(uid), ordinal, token, json.dumps(params)))
    radius = cursor.f32() if len(nodes) == 1 else None
    return signed(uid), flags, nodes, radius, actions, cursor.pos


def parse_actions(raw):
    text = raw.decode("utf8", errors="replace")
    text = re.sub(r"(?m)^\s*(?:#|//).*", "", text)
    for token, body in re.findall(r"trigger_action\s*:\s*trig_action\.(\w+)\s*\{([^}]*)}", text):
        command = re.search(r'command\s*:\s*"(\w+)"', body)
        if command:
            defaults = re.findall(r'(?m)^\s*((?:num|str)_params)\[\]\s*:\s*([^\r\n]+)', body)
            yield token, command[1], json.dumps(defaults)


def bind(conn, index):
    expected = (index.map_fingerprint, index.parser_version, index.schema_version)
    if conn.execute("SELECT * FROM identity").fetchall() != [expected]:
        raise ValueError("sidecar identity mismatch")


def read_side(path, index):
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        bind(conn, index)
        return conn
    except Exception:
        conn.close()
        raise


def build_side(index, archives, dest):
    if dest.exists() or json.loads(index.meta["archives_json"]) != [p.name for p in archives]:
        raise ValueError("new output and exact mount order required")
    with LayeredScsFs(archives, partial_policy="partial_isolate") as fs:
        if fs.failed_archives or len(fs.archives) != len(archives):
            raise ValueError("incomplete mount")
        db = sqlite3.connect(dest)
        try:
            with db:
                db.executescript(SCHEMA)
                db.execute("INSERT INTO identity VALUES(?,?,?)",
                           (index.map_fingerprint, index.parser_version, index.schema_version))
                return populate(db, index, fs)
        finally:
            db.close()


def populate(db, index, fs):
    stats = Counter()

    def effective(path):
        # Stop at the winning layer. Never substitute a lower readable archive.
        for layer in reversed(range(len(fs.archives))):
            arc = fs.archives[layer]
            if arc.exists(path):
                if arc.is_encrypted(path):
                    stats["isolated"] += 1
                    db.execute("INSERT INTO unavailable VALUES(?)", (path,))
                    return None, None
                data = arc.read_bytes(path)
                if not data:
                    raise ValueError("empty effective resource")
                source = db.execute("INSERT INTO source(layer,path) VALUES(?,?)",
                                    (layer, path)).lastrowid
                return source, data
        raise ValueError("missing effective resource " + path)

    definitions = {}
    for name in fs.list_dir_merged("def/world")[1]:
        if name.startswith("trigger_action") and name.endswith(".sii"):
            src, data = effective("def/world/" + name)
            if data is None:
                continue
            for token, command, defaults in parse_actions(data):
                if token in definitions:
                    raise ValueError("duplicate effective trigger action " + token)
                definitions[token] = command
                db.execute("INSERT INTO action_def VALUES(?,?,?,?)", (token, command, src, defaults))

    sql = index._conn.execute
    attrs = {unsigned(u): (path, trust, model) for u, path, trust, model in sql(
        "SELECT uid,ppd_path,trust_flags,model_token FROM prefabs JOIN prefab_attrs ON uid=prefab_uid")}
    blocked = {row[0] for row in sql("SELECT fname FROM untrusted_sectors")}
    ppds = {}
    seen = set()
    original = parser._parse_item

    def observe(reader, *args, **kwargs):
        if struct.unpack_from("<I", reader.buf, reader.pos)[0] != 34:
            return original(reader, *args, **kwargs)
        uid, flags, nodes, radius, actions, end = decode_trigger(reader)
        original(reader, *args, **kwargs)
        if end != reader.pos:
            raise ValueError("trigger layout mismatch")
        if not any(row[2] in definitions and definitions[row[2]] in TOLL | WEIGHT
                   for row in actions):
            if any(row[2].startswith("toll") for row in actions):
                raise ValueError("unknown toll action")
            return
        xyz = [index.get_node_xyz(n) for n in nodes]
        shape = "unknown"
        if xyz and all(xyz) and not any(index.is_world_point_in_untrusted_sector(x, z) for x, _, z in xyz):
            if len(nodes) == 1 and radius > 0:
                shape = "circle_model"
            elif len(nodes) >= 3:
                shape = "polygon_model"
        db.execute("INSERT INTO zone VALUES(?,?,?,?,?,?,?)",
                   (uid, sector_id, flags, json.dumps(nodes), json.dumps(xyz), radius, shape))
        db.executemany("INSERT INTO action VALUES(?,?,?,?)", actions)

    with patch.object(parser, "_parse_item", observe):
        for name in fs.list_dir_merged("map/europe")[1]:
            if not name.endswith(".base") or name in blocked:
                continue
            sector_id, data = effective("map/europe/" + name)
            if data is None:
                raise ValueError("unexpected unreadable sector")
            stats["sectors"] += 1
            sector = parser.parse_sector_base(data)
            for pf in sector.prefabs:
                if pf.uid in seen:
                    raise ValueError("duplicate prefab")
                seen.add(pf.uid)
                path, trust, model = attrs[pf.uid]
                if model != pf.model_token:
                    raise ValueError("prefab model mismatch")
                if trust & 31:
                    stats["blocked"] += 1
                    continue
                if path not in ppds:
                    src, raw = effective(path)
                    if raw is None:
                        raise ValueError("unverified PPD")
                    ppds[path] = src, parser.parse_ppd(raw)
                ppd_id, ppd = ppds[path]
                count = len(ppd.nodes)
                if len(pf.node_uids) != count or len(set(pf.node_uids)) != count:
                    raise ValueError("invalid member cardinality")
                coords = {}
                for n in pf.node_uids:
                    if unsigned(signed(n)) != n:
                        raise ValueError("uid conversion")
                    row = sql("SELECT x,z,qw,qy,0 FROM nodes WHERE uid=?", (signed(n),)).fetchone()
                    if row:
                        coords[n] = row
                ok, error, reason = parser.verify_prefab_control_nodes_geometry(pf, ppd, coords)
                if not ok:
                    raise ValueError(reason)
                db.execute("INSERT INTO prefab VALUES(?,?,?,?,?,?)",
                           (signed(pf.uid), sector_id, ppd_id, pf.origin_index, trust, error))
                db.executemany("INSERT INTO member VALUES(?,?,?)",
                               [(signed(n), signed(pf.uid), (i + pf.origin_index) % count)
                                for i, n in enumerate(pf.node_uids)])
    if seen != attrs.keys() or stats["sectors"] != int(index.meta["sectors_built_count"]):
        raise ValueError("index coverage mismatch")
    stats["prefabs"] = len(seen)
    stats["members"] = db.execute("SELECT COUNT(*) FROM member").fetchone()[0]
    stats["shared_nodes"] = db.execute(
        "SELECT COUNT(*) FROM (SELECT node FROM member GROUP BY node HAVING COUNT(*)>1)").fetchone()[0]
    return dict(stats)


def members_from(side):
    members = {}
    for uid, i, node in side.execute("SELECT prefab,idx,node FROM member ORDER BY prefab,idx"):
        row = members.setdefault(unsigned(uid), [])
        if i != len(row):
            raise ValueError("non-contiguous node index")
        row.append(unsigned(node))
    return members
