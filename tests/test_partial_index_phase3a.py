"""Comprehensive Phase 3A regression tests for Schema v2.3, partial index isolation,
same-path shadowing protection, @include auditing, geometric back-projection verification,
and unpacked/spaced mod discovery fixes.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
import sqlite3
import struct
import sys
import tempfile
import unittest
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ets2_greenlight.map_builder import (
    INDEX_SCHEMA_VERSION,
    PARSER_VERSION,
    DetectedEts2Env,
    MapIndexBuilder,
    _parse_game_log_active_mods,
    _resolve_workshop_mod_packages,
    detect_ets2_environment,
    u64_to_i64,
)
from ets2_greenlight.map_index import MapIndex
from ets2_greenlight.scs_archive import (
    LayeredScsFs,
    MapTopologyCompatibilityError,
    ScsArchive,
)
from ets2_greenlight.scs_map_parser import (
    PREFAB_TOPO_UNTRUSTED_MASK,
    PrefabTrustFlags,
    RoadTrustFlags,
    encode_token64,
    extract_sii_includes,
    parse_sector_coords,
)


def _create_zip_with_encrypted_entries(
    zip_path: Path,
    entries: dict[str, bytes],
    encrypted_names: set[str] | None = None,
) -> Path:
    """Create a standard ZIP archive and set PKWARE encryption flag (0x1) on selected entries."""
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)

    if not encrypted_names:
        return zip_path

    raw = bytearray(zip_path.read_bytes())
    target_bytes = {n.replace("\\", "/").encode("utf-8") for n in encrypted_names}

    pos = 0
    while True:
        idx = raw.find(b"PK\x03\x04", pos)
        if idx < 0 or idx + 30 > len(raw):
            break
        fname_len, extra_len = struct.unpack_from("<HH", raw, idx + 26)
        fname = bytes(raw[idx + 30 : idx + 30 + fname_len])
        if fname in target_bytes:
            flags = struct.unpack_from("<H", raw, idx + 6)[0]
            struct.pack_into("<H", raw, idx + 6, flags | 0x0001)
        pos = idx + 30 + fname_len + extra_len

    pos = 0
    while True:
        idx = raw.find(b"PK\x01\x02", pos)
        if idx < 0 or idx + 46 > len(raw):
            break
        fname_len, extra_len, comment_len = struct.unpack_from("<HHH", raw, idx + 28)
        fname = bytes(raw[idx + 46 : idx + 46 + fname_len])
        if fname in target_bytes:
            flags = struct.unpack_from("<H", raw, idx + 8)[0]
            struct.pack_into("<H", raw, idx + 8, flags | 0x0001)
        pos = idx + 46 + fname_len + extra_len + comment_len

    zip_path.write_bytes(bytes(raw))
    return zip_path


def _build_v25_ppd(
    *,
    control_nodes: list[tuple[tuple[float, float, float], tuple[float, float, float], list[int], list[int]]],
    nav_curves: list[tuple[tuple[float, float, float], tuple[float, float, float], float, list[int], list[int], int]],
    semaphores: list[tuple[tuple[float, float, float], int, int, tuple[float, float, float, float], str]] | None = None,
) -> bytes:
    """Build a valid ETS2 v25 `.ppd` binary fixture."""
    sems = semaphores or []
    header_size = 96
    off_nodes = header_size
    off_curves = off_nodes + len(control_nodes) * 104
    off_sems = off_curves + len(nav_curves) * 132

    header = struct.pack(
        "<12I",
        25,                  # version
        len(control_nodes),  # num_nodes
        len(nav_curves),     # num_nav_curves
        0,                   # num_signs
        len(sems),           # num_semaphores
        0, 0, 0, 0, 0, 0, 0,
    )
    ptrs = struct.pack(
        "<12I",
        off_nodes,
        off_curves,
        0,
        off_sems,
        0, 0, 0, 0, 0, 0, 0, 0,
    )

    buf = bytearray(header + ptrs)
    for pos, rot, in_lanes, out_lanes in control_nodes:
        in_pad = (in_lanes + [-1] * 8)[:8]
        out_pad = (out_lanes + [-1] * 8)[:8]
        buf += struct.pack("<4I6f16i", 0, 0, 0, 0, pos[0], pos[1], pos[2], rot[0], rot[1], rot[2], *in_pad, *out_pad)

    for sp, ep, length_m, next_l, prev_l, sem_id in nav_curves:
        n_pad = (next_l + [-1] * 4)[:4]
        p_pad = (prev_l + [-1] * 4)[:4]
        buf += struct.pack("<QII", 0, 0, 0)
        buf += struct.pack("<6f", sp[0], sp[1], sp[2], ep[0], ep[1], ep[2])
        buf += struct.pack("<8f", 1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0)
        buf += struct.pack("<f", float(length_m))
        buf += struct.pack("<4i4i", *n_pad, *p_pad)
        buf += struct.pack("<IIi", len(next_l), len(prev_l), int(sem_id))
        buf += struct.pack("<QI", 0, 0)

    for spos, stype, sid, iv, prof in sems:
        prof_tok = encode_token64(prof) if prof else 0
        buf += struct.pack(
            "<7fII4ffQ",
            spos[0], spos[1], spos[2],
            1.0, 0.0, 0.0, 0.0,
            int(stype), int(sid),
            float(iv[0]), float(iv[1]), float(iv[2]), float(iv[3]),
            0.0,
            prof_tok,
        )
        buf += b"\x00" * 20  # unk1(4) + unk2(16)
    return bytes(buf)


def _build_v907_sector(
    *,
    nodes: list[tuple[int, float, float, float, float, float, int, int, int]],
    roads: list[tuple[int, int, int, float, str]] | None = None,
    prefabs: list[tuple[int, str, int, list[int], bool, str, float, float]] | None = None,
) -> bytes:
    """Build a valid ETS2 v907 `.base` sector binary with roads, prefabs, and nodes."""
    roads = roads or []
    prefabs = prefabs or []
    buf = bytearray()
    buf += struct.pack("<IQI", 907, 0, 0)
    buf += struct.pack("<I", len(roads) + len(prefabs))

    for uid, start_uid, end_uid, length_m, road_look in roads:
        buf += struct.pack("<I", 3)  # itype = Road
        buf += struct.pack("<Qfff", uid, 0.0, 0.0, 0.0)
        buf += b"\x00" * 28  # posR(12) + rot(12) + pad(4)
        buf += struct.pack("<IB", 0, 0)  # flags + viewDistance
        # 192 bytes before start/end/length
        road_body = bytearray(192)
        struct.pack_into("<Q", road_body, 4, encode_token64(road_look))
        buf += road_body
        buf += struct.pack("<QQf", start_uid, end_uid, float(length_m))

    for uid, model_tok, origin_idx, node_uids, show_sem, sem_prof, px, pz in prefabs:
        buf += struct.pack("<I", 4)  # itype = Prefab
        buf += struct.pack("<Qfff", uid, px, 0.0, pz)
        buf += b"\x00" * 28
        pflags = 0x00080000 if show_sem else 0
        buf += struct.pack("<IB", pflags, 0)
        buf += struct.pack("<QQ", encode_token64(model_tok), 0)
        buf += struct.pack("<I", 0)  # parts
        buf += struct.pack("<I", len(node_uids))
        for nu in node_uids:
            buf += struct.pack("<Q", nu)
        buf += struct.pack("<I", 0)  # connectedItemUids
        buf += struct.pack("<Q", 0)  # ferryLink
        buf += struct.pack("<H", origin_idx)
        buf += b"\x00" * (len(node_uids) * 12)  # terrainInfos
        buf += struct.pack("<Q", encode_token64(sem_prof) if sem_prof else 0)

    buf += struct.pack("<I", len(nodes))
    for uid, x, y, z, qw, qy, bwd, fwd, flags in nodes:
        buf += struct.pack(
            "<QiiiffffQQI",
            uid,
            int(round(x * 256.0)),
            int(round(y * 256.0)),
            int(round(z * 256.0)),
            qw, 0.0, qy, 0.0,
            bwd, fwd, flags,
        )
    buf += struct.pack("<I", 0)  # visibleAreaChildUids
    return bytes(buf)


def _standard_cross_ppd(*, profile: str = "cr_test", node1_z: float = -40.0) -> bytes:
    """Build a 2-node straight traffic-light prefab PPD anchored at (0,0,0) facing -Z with node[1]=(0,0,node1_z).

    With node[0] world quat (qw=1, qy=0), node_rot = -pi/2; setting ppd node[0] rot = (0, 0, -1) gives
    ppd_rot = -pi/2 -> delta = 0, so PPD local (x, z) maps 1:1 to world (origin_x + x, origin_z + z).
    """
    return _build_v25_ppd(
        control_nodes=[
            ((0.0, 0.0, 0.0), (0.0, 0.0, -1.0), [0], []),
            ((0.0, 0.0, node1_z), (0.0, 0.0, 1.0), [], [0]),
        ],
        nav_curves=[
            ((0.0, 0.0, 0.0), (0.0, 0.0, node1_z), abs(node1_z), [], [], 0),
        ],
        semaphores=[
            ((2.0, 0.0, -5.0), 0, 0, (15.0, 3.0, 20.0, 2.0), profile),
        ],
    )


def _make_base_two_sector_world(game_dir: Path) -> tuple[Path, Path]:
    """Create a 2-sector ETS2 test world (sec+0000+0000 and sec+0001+0000) with roads, TL prefabs, and profiles."""
    # Sector 0 (x around 0..100): road 2001 (hw2), TL prefab 3001 (model=cross_a, origin=1 -> node[0]->ppd[1], node[1]->ppd[0]!)
    # Use origin_index=0 for cross_a at (0,-100)->(0,-140), and origin_index=1 for cross_b at (0,-200)->(0,-240)
    # Wait: for origin_index=1 on 2-node PPD: node_uids[0] anchors ppd[1]=(0,0,-40), rot=(0,0,1) -> ppd_rot=+pi/2.
    # For delta=0 with node_rot=+pi/2, use qw=0, qy=-1 (atan2(1,0)*2 - pi/2 = +pi/2), then ppd[0]=(0,0,0) -> (ox, oz + 40).
    sec0 = _build_v907_sector(
        nodes=[
            (1001, 0.0, 0.0, 0.0, 1.0, 0.0, 0, 2001, 1 << 8),
            (1002, 0.0, 0.0, -100.0, 1.0, 0.0, 2001, 3001, 1 << 8),
            (1003, 0.0, 0.0, -140.0, 1.0, 0.0, 3001, 2002, 1 << 8),
            (1004, 0.0, 0.0, -240.0, 1.0, 0.0, 2002, 3002, 1 << 8),
            (1005, 0.0, 0.0, -280.0, 1.0, 0.0, 3002, 0, 1 << 8),
        ],
        roads=[
            (2001, 1001, 1002, 100.0, "hw2"),
            (2002, 1003, 1004, 100.0, "hw_dlc"),
        ],
        prefabs=[
            (3001, "cross_a", 0, [1002, 1003], True, "", 0.0, -120.0),
            (3002, "cross_b", 0, [1004, 1005], True, "", 0.0, -260.0),
        ],
    )
    # Sector 1 (x around 4200): road 2010 (hw2), TL prefab 3010 (cross_a)
    sec1 = _build_v907_sector(
        nodes=[
            (1101, 4200.0, 0.0, 0.0, 1.0, 0.0, 0, 2010, 1 << 8),
            (1102, 4200.0, 0.0, -100.0, 1.0, 0.0, 2010, 3010, 1 << 8),
            (1103, 4200.0, 0.0, -140.0, 1.0, 0.0, 3010, 0, 1 << 8),
        ],
        roads=[
            (2010, 1101, 1102, 100.0, "hw2"),
        ],
        prefabs=[
            (3010, "cross_a", 0, [1102, 1103], True, "", 4200.0, -120.0),
        ],
    )

    base_map = _create_zip_with_encrypted_entries(
        game_dir / "base_map.scs",
        {
            "map/europe/sec+0000+0000.base": sec0,
            "map/europe/sec+0001+0000.base": sec1,
            "prefab/cross/cross_a.ppd": _standard_cross_ppd(profile="cr_base"),
            "prefab/cross/cross_b.ppd": _standard_cross_ppd(profile="cr_dlc"),
        },
    )
    def_scs = _create_zip_with_encrypted_entries(
        game_dir / "def.scs",
        {
            "def/world/prefab.sii": (
                b'SiiNunit {\n'
                b'prefab_model : prefab.cross_a {\n  prefab_desc: "/prefab/cross/cross_a.ppd"\n}\n'
                b'}\n'
            ),
            "def/world/prefab.dlc_x.sii": (
                b'SiiNunit {\n'
                b'prefab_model : prefab.cross_b {\n  prefab_desc: "/prefab/cross/cross_b.ppd"\n}\n'
                b'}\n'
            ),
            "def/world/road_look.sii": (
                b'SiiNunit {\n'
                b'road_look : road.hw2 {\n  name: "hw2"\n  lanes_right[]: traffic_lane.road.motorway\n  lanes_right[]: traffic_lane.road.motorway\n}\n'
                b'}\n'
            ),
            "def/world/road_look.dlc_x.sii": (
                b'SiiNunit {\n'
                b'road_look : road.hw_dlc {\n  name: "hw_dlc"\n  lanes_right[]: traffic_lane.road.motorway\n  lanes_right[]: traffic_lane.road.motorway\n}\n'
                b'}\n'
            ),
            "def/world/semaphore_profile.sii": (
                b'SiiNunit {\n'
                b'tr_semaphore_profile : tr_sem_prof.cr_base {\n  interval[]: (20.0, 3.0, 25.0, 2.0)\n}\n'
                b'}\n'
            ),
            "def/world/semaphore_profile.dlc_x.sii": (
                b'SiiNunit {\n'
                b'tr_semaphore_profile : tr_sem_prof.cr_dlc {\n  interval[]: (18.0, 3.0, 22.0, 2.0)\n}\n'
                b'}\n'
            ),
            "def/world/sign.sii": (
                b'SiiNunit {\n'
                b'sign_model : sign.spd50 {\n  sign_name: "speed50"\n  traffic_rule: traffic_rule.limit_50\n}\n'
                b'}\n'
            ),
            "def/world/traffic_rules.sii": (
                b'SiiNunit {\n'
                b'traffic_rule_data : traffic_rule.limit_50 {\n  rule: "speed_limit"\n  num_params[]: 50\n}\n'
                b'}\n'
            ),
            "def/country/germany.sui": b"country_data : country.data.germany {\n  country_id: 1\n}\n",
            "def/country/germany/speed_limits.sii": (
                b"SiiNunit {\n"
                b"country_speed_limit : .speed_limit.truck {\n"
                b"  vehicle_speed_class: truck\n"
                b"  lane_speed_class[]: local_road\n  limit[]: 60\n  urban_limit[]: 50\n"
                b"  lane_speed_class[]: motorway\n  limit[]: 80\n"
                b"}\n}\n"
            ),
        },
    )
    return (base_map, def_scs)


class TestPhase3APartialIndexAndModDiscovery(unittest.TestCase):
    def test_parsers_sector_coords_and_sii_includes(self) -> None:
        self.assertEqual(parse_sector_coords("sec+0009+0014.base"), (9, 14))
        self.assertEqual(parse_sector_coords("sec-0001+0002.base"), (-1, 2))
        self.assertIsNone(parse_sector_coords("invalid.base"))

        sii_text = (
            'SiiNunit {\n'
            '# @include "/commented/ignored.sii"\n'
            '// @include "/commented2/ignored.sii"\n'
            '@include "/custom/prefab_extra.sii"\n'
            '@include "sub/part.sui"\n'
            '}\n'
        )
        self.assertEqual(
            extract_sii_includes(sii_text, base_dir="def/world"),
            ["custom/prefab_extra.sii", "def/world/sub/part.sui"],
        )

    def test_unpacked_directory_archive_and_traversal_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            secret = root / "outside_secret.txt"
            secret.write_text("TOP_SECRET", encoding="utf-8")

            mod_root = root / "mod_unpacked"
            (mod_root / "def" / "world").mkdir(parents=True)
            (mod_root / "def" / "world" / "semaphore_profile.sii").write_bytes(b"SiiNunit {}\n")

            with ScsArchive(mod_root) as arc:
                self.assertEqual(arc.kind, "dir")
                self.assertFalse(arc.has_encrypted_entries)
                self.assertTrue(arc.exists("def/world/semaphore_profile.sii"))
                self.assertEqual(arc.read_bytes("def/world/semaphore_profile.sii"), b"SiiNunit {}\n")
                self.assertEqual(arc.list_dir("def"), (["world"], []))
                self.assertEqual(arc.list_dir("def/world"), ([], ["semaphore_profile.sii"]))
                # Path traversal MUST be rejected
                self.assertFalse(arc.exists("../outside_secret.txt"))
                self.assertIsNone(arc.read_bytes("../outside_secret.txt"))

    def test_mod_discovery_spaces_interleaved_order_and_workshop_unpacked_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            steamapps = root / "steamapps"
            game_dir = steamapps / "common" / "Euro Truck Simulator 2"
            ws_root = steamapps / "workshop" / "content" / "227300"
            docs_dir = root / "docs"
            mod_dir = docs_dir / "mod"
            game_dir.mkdir(parents=True)
            mod_dir.mkdir(parents=True)

            _make_base_two_sector_world(game_dir)

            # Local mod WITH SPACES in filename
            spaced_mod = _create_zip_with_encrypted_entries(
                mod_dir / "ETS2 Global Background Map.scs",
                {"def/world/custom_bg.txt": b"ok"},
            )
            # Local unpacked folder mod
            local_dir_mod = mod_dir / "my_unpacked_local"
            (local_dir_mod / "def" / "world").mkdir(parents=True)
            (local_dir_mod / "def" / "world" / "extra.txt").write_text("local_dir", encoding="utf-8")

            # Workshop unpacked directory mod with versions.sii (like 3862526039)
            ws_timing = ws_root / "3862526039"
            (ws_timing / "universal" / "def" / "world").mkdir(parents=True)
            (ws_timing / "versions.sii").write_text(
                'SiiNunit {\npackage_version_info : .universal {\n  package_name: "universal"\n}\n}\n',
                encoding="utf-8",
            )
            sem_file = ws_timing / "universal" / "def" / "world" / "semaphore_profile.sii"
            sem_file.write_text(
                "SiiNunit {\ntr_semaphore_profile : tr_sem_prof.cr_base {\n  interval[]: (33.0, 3.0, 33.0, 2.0)\n}\n}\n",
                encoding="utf-8",
            )

            # Workshop multi-version mod selecting 1.62.* package over legacy
            ws_multi = ws_root / "1254665283"
            (ws_multi / "legacy").mkdir(parents=True)
            (ws_multi / "v162").mkdir(parents=True)
            (ws_multi / "versions.sii").write_text(
                'SiiNunit {\n'
                'package_version_info : .legacy {\n  package_name: "legacy"\n  compatible_versions[]: "1.48.*"\n}\n'
                'package_version_info : .v162 {\n  package_name: "v162"\n  compatible_versions[]: "1.62.*"\n}\n'
                '}\n',
                encoding="utf-8",
            )

            (docs_dir / "game.log.txt").write_text(
                "00:00:01.000 : Euro Truck Simulator 2 init ver.1.62.4.2s\n"
                "00:00:02.000 : Set profile finished: 'TestDriver'\n"
                "00:00:03.000 : [mods] Active workshop mod ID 1254665283 (name: MultiVer, version: 1.0, author: A)\n"
                "00:00:03.001 : [mods] Active local mod ETS2 Global Background Map (name: ETS2 Global Background Map, version: 2.7, author: B)\n"
                "00:00:03.002 : [mods] Active workshop mod ID 3862526039 (name: Realistic Traffic Lights Timing 1.62+, version: 1.0, author: C)\n"
                "00:00:03.003 : [mods] Active local mod my_unpacked_local (name: Unpacked, version: 1.0, author: D)\n",
                encoding="utf-8",
            )

            ver, prof, ordered = _parse_game_log_active_mods(docs_dir / "game.log.txt")
            self.assertEqual(ver, "1.62.4.2s")
            self.assertEqual(prof, "TestDriver")
            self.assertEqual(
                ordered,
                [
                    ("workshop", "1254665283"),
                    ("local", "ETS2 Global Background Map"),
                    ("workshop", "3862526039"),
                    ("local", "my_unpacked_local"),
                ],
            )
            self.assertEqual(_resolve_workshop_mod_packages(ws_multi, "1.62.4.2s"), [ws_multi / "v162"])

            env1 = detect_ets2_environment(
                game_dir_override=str(game_dir),
                docs_dir_override=str(docs_dir),
                dlc_cache_path=root / "dlc_cache.json",
            )
            self.assertEqual(
                env1.active_mods,
                [
                    "workshop:1254665283/v162",
                    f"local:{spaced_mod.name}",
                    "workshop:3862526039/universal",
                    "local:my_unpacked_local",
                ],
            )

            # Verify unpacked workshop timing mod actually overrides vanilla semaphore_profile.sii during build!
            db_path = root / "map_v23.sqlite"
            st = MapIndexBuilder(db_path, diag_log_dir=root / "logs").build_sync(env=env1)
            self.assertEqual(st.state, "ready")
            self.assertEqual(st.index_mode, "complete")

            conn = sqlite3.connect(str(db_path))
            try:
                sjson = conn.execute(
                    "SELECT semaphores_json FROM prefabs WHERE uid=?", (u64_to_i64(3001),)
                ).fetchone()[0]
                sems = json.loads(sjson)
                self.assertEqual(sems[0]["iv"], [33.0, 3.0, 33.0, 2.0])
            finally:
                conn.close()

            # Modifying a file inside unpacked workshop mod MUST change map_fingerprint
            sem_file.write_text(
                "SiiNunit {\ntr_semaphore_profile : tr_sem_prof.cr_base {\n  interval[]: (40.5, 3.0, 40.5, 2.0) # updated\n}\n}\n",
                encoding="utf-8",
            )
            env2 = detect_ets2_environment(
                game_dir_override=str(game_dir),
                docs_dir_override=str(docs_dir),
                dlc_cache_path=root / "dlc_cache.json",
            )
            self.assertNotEqual(env1.map_fingerprint, env2.map_fingerprint)

    def test_schema_v23_complete_baseline_and_backward_compat_v22_load(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            gdir = root / "game"
            gdir.mkdir()
            base_map, def_scs = _make_base_two_sector_world(gdir)
            env = DetectedEts2Env(
                game_dir=gdir,
                game_version="1.62.4.2s",
                archives=[base_map, def_scs],
                map_fingerprint="fp_clean_v23",
            )
            db_path = root / "clean.sqlite"
            st = MapIndexBuilder(db_path, diag_log_dir=root / "logs").build_sync(env=env)
            self.assertEqual(st.state, "ready")
            self.assertEqual(st.index_mode, "complete")
            self.assertEqual(st.untrusted_sector_count, 0)
            self.assertEqual(st.untrusted_prefab_count, 0)
            self.assertEqual(st.untrusted_road_count, 0)
            self.assertEqual(st.unknown_override_risk, "none")
            self.assertEqual(st.speed_sign_integrity, "complete")

            idx = MapIndex.load_sqlite(db_path, expected_version="1.62.4.2s", expected_fingerprint="fp_clean_v23")
            try:
                self.assertTrue(idx.is_loaded)
                self.assertEqual(idx.schema_version, INDEX_SCHEMA_VERSION)
                self.assertEqual(idx.parser_version, PARSER_VERSION)
                self.assertFalse(idx.is_partial_index)
                self.assertEqual(idx.untrusted_sectors, {})
                hit = idx.get_intersection_for_node(1002)
                self.assertIsNotNone(hit)
                assert hit is not None
                ix, n_idx = hit
                self.assertTrue(ix.has_traffic_light)
                self.assertTrue(ix.is_topology_trusted)
                self.assertTrue(ix.is_timing_trusted)
                self.assertEqual(n_idx, 0)
            finally:
                idx.close()

            # Legacy v2.2 DB (without trust_flags or untrusted_sectors) still loads cleanly
            legacy_db = root / "legacy_v22.sqlite"
            conn = sqlite3.connect(str(legacy_db))
            conn.executescript(
                """
                CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE nodes (uid INTEGER PRIMARY KEY, x REAL, y REAL, z REAL, qw REAL, qy REAL, bwd_item INTEGER, fwd_item INTEGER);
                CREATE TABLE roads (uid INTEGER PRIMARY KEY, start_uid INTEGER, end_uid INTEGER, length_m REAL, road_look TEXT);
                CREATE TABLE prefabs (uid INTEGER PRIMARY KEY, x REAL, z REAL, radius_m REAL, has_traffic_light INTEGER, show_semaphores INTEGER, model_token TEXT, semaphores_json TEXT, entry_exit_json TEXT);
                CREATE TABLE prefab_nodes (node_uid INTEGER PRIMARY KEY, prefab_uid INTEGER, node_idx INTEGER);
                """
            )
            conn.execute("INSERT INTO nodes VALUES (1, 0, 0, 0, 1, 0, 0, 0)")
            conn.execute("INSERT INTO prefabs VALUES (9, 0, 0, 30, 1, 1, 'm', '[]', '{}')")
            conn.execute("INSERT INTO prefab_nodes VALUES (1, 9, 0)")
            conn.executemany(
                "INSERT INTO meta VALUES (?,?)",
                [
                    ("schema_version", "2.2"),
                    ("parser_version", "ets2_v907_ppd25_v5"),
                    ("game_version", "1.62.4.2s"),
                    ("map_fingerprint", "fp_old"),
                    ("node_count", "1"),
                ],
            )
            conn.commit()
            conn.close()

            leg_idx = MapIndex.load_sqlite(legacy_db, expected_version="1.62.4.2s")
            try:
                self.assertTrue(leg_idx.is_loaded)
                self.assertEqual(leg_idx.schema_version, "2.2")
                lhit = leg_idx.get_intersection_for_node(1)
                self.assertIsNotNone(lhit)
                assert lhit is not None
                self.assertTrue(lhit[0].has_traffic_light)
                self.assertTrue(lhit[0].is_topology_trusted)
            finally:
                leg_idx.close()

    def test_partial_mode_same_path_shadowing_never_falls_back_and_taints_explicitly(self) -> None:
        """Group E & H: Higher-priority encrypted files shadowing prefab/road_look/semaphore_profile/sector."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            gdir = root / "game"
            mod_dir = root / "docs" / "mod"
            gdir.mkdir(parents=True)
            mod_dir.mkdir(parents=True)
            base_map, def_scs = _make_base_two_sector_world(gdir)

            # Encrypted mod shadowing:
            # - def/world/prefab.dlc_x.sii (affects cross_b -> PF 3002)
            # - def/world/road_look.dlc_x.sii (affects hw_dlc -> road 2002)
            # - def/world/semaphore_profile.sii (affects cr_base -> PF 3001 & 3010 timing ONLY!)
            # - map/europe/sec+0001+0000.base (shadows sector 1, while sector 0 remains readable!)
            enc_mod = _create_zip_with_encrypted_entries(
                mod_dir / "beyond_sim.scs",
                {
                    "def/world/prefab.dlc_x.sii": b"LOCKED_PREFAB",
                    "def/world/road_look.dlc_x.sii": b"LOCKED_ROAD_LOOK",
                    "def/world/semaphore_profile.sii": b"LOCKED_SEM_PROF",
                    "map/europe/sec+0001+0000.base": b"LOCKED_SEC1",
                    "def/world/sign.extra_beyond.sii": b"LOCKED_NEW_SIGN",
                },
                {
                    "def/world/prefab.dlc_x.sii",
                    "def/world/road_look.dlc_x.sii",
                    "def/world/semaphore_profile.sii",
                    "map/europe/sec+0001+0000.base",
                    "def/world/sign.extra_beyond.sii",
                },
            )
            env = DetectedEts2Env(
                game_dir=gdir,
                docs_dir=root / "docs",
                game_version="1.62.4.2s",
                archives=[base_map, def_scs, enc_mod],
                active_mods=["local:beyond_sim.scs"],
                map_fingerprint="fp_shadow_test",
            )

            # 1. Strict mode (default) MUST still abort with MapTopologyCompatibilityError
            db_strict = root / "strict.sqlite"
            st_strict = MapIndexBuilder(db_strict, diag_log_dir=root / "logs").build_sync(env=env)
            self.assertEqual(st_strict.state, "failed")
            self.assertFalse(db_strict.exists())

            # 2. Partial mode MUST isolate without silent fallback and write exact Schema v2.3 trust flags
            db_part = root / "partial.sqlite"
            st = MapIndexBuilder(db_part, diag_log_dir=root / "logs").build_sync(env=env, allow_partial=True)
            self.assertEqual(st.state, "ready")
            self.assertEqual(st.index_mode, "partial_isolated")
            self.assertEqual(st.untrusted_sector_count, 1)
            self.assertEqual(st.untrusted_prefab_count, 1)  # PF 3002 (cross_b)
            self.assertEqual(st.untrusted_road_count, 1)    # road 2002 (hw_dlc)
            self.assertEqual(st.unknown_override_risk, "same_file_shadowed")
            self.assertEqual(st.speed_sign_integrity, "partial")

            conn = sqlite3.connect(str(db_part))
            try:
                # PF 3002 (shadowed prefab def): has_traffic_light MUST be -1 (NEVER 0!), trust_flags=4, node_idx=-1!
                pf_3002 = conn.execute(
                    "SELECT has_traffic_light, trust_flags, semaphores_json, entry_exit_json FROM prefabs WHERE uid=?",
                    (u64_to_i64(3002),),
                ).fetchone()
                self.assertEqual(pf_3002[0], -1)
                self.assertEqual(pf_3002[1], int(PrefabTrustFlags.SHADOWED_BY_ENCRYPTED_DEF))
                self.assertEqual(pf_3002[2], "[]")
                self.assertEqual(pf_3002[3], "{}")
                pn_3002 = conn.execute(
                    "SELECT node_idx FROM prefab_nodes WHERE prefab_uid=?", (u64_to_i64(3002),)
                ).fetchall()
                self.assertEqual([r[0] for r in pn_3002], [-1, -1])

                # PF 3001 (geometry valid, ONLY semaphore_profile shadowed):
                # has_traffic_light=1, trust_flags=TIMING_UNTRUSTED(32), node_idx=[0,1], NO static "iv" in semaphores_json!
                pf_3001 = conn.execute(
                    "SELECT has_traffic_light, trust_flags, semaphores_json FROM prefabs WHERE uid=?",
                    (u64_to_i64(3001),),
                ).fetchone()
                self.assertEqual(pf_3001[0], 1)
                self.assertEqual(pf_3001[1], int(PrefabTrustFlags.TIMING_UNTRUSTED))
                sems_3001 = json.loads(pf_3001[2])
                self.assertEqual(len(sems_3001), 1)
                self.assertNotIn("iv", sems_3001[0])  # NEVER fell back to lower profile OR ppd_raw!
                pn_3001 = sorted(
                    r[0]
                    for r in conn.execute(
                        "SELECT node_idx FROM prefab_nodes WHERE prefab_uid=?", (u64_to_i64(3001),)
                    ).fetchall()
                )
                self.assertEqual(pn_3001, [0, 1])

                # Road 2002 (shadowed road_look): trust_flags=SHADOWED_ROAD_LOOK(2), class=0, lanes=0 (NEVER fake LOCAL/1!)
                ra_2002 = conn.execute(
                    "SELECT right_class, left_class, right_lanes, left_lanes, trust_flags FROM road_attrs WHERE road_uid=?",
                    (u64_to_i64(2002),),
                ).fetchone()
                self.assertEqual(ra_2002, (0, 0, 0, 0, int(RoadTrustFlags.SHADOWED_ROAD_LOOK)))

                # Road 2001 (unaffected hw2): TRUSTED(0), MOTORWAY(4), 2 lanes
                ra_2001 = conn.execute(
                    "SELECT right_class, right_lanes, trust_flags FROM road_attrs WHERE road_uid=?",
                    (u64_to_i64(2001),),
                ).fetchone()
                self.assertEqual(ra_2001, (4, 2, 0))

                # Sector 1 (shadowed): in untrusted_sectors, and its nodes (1101..1103) MUST NOT be loaded from base_map!
                usec = conn.execute("SELECT sec_x, sec_z, fname, reason FROM untrusted_sectors").fetchall()
                self.assertEqual(usec, [(1, 0, "sec+0001+0000.base", "encrypted_shadowed")])
                n1101 = conn.execute("SELECT COUNT(*) FROM nodes WHERE uid=?", (u64_to_i64(1101),)).fetchone()[0]
                self.assertEqual(n1101, 0)

                # tainted_resources captures all 5 tainted items with accurate affected_count
                trows = {
                    (r[0], r[1]): (r[2], r[3], r[4])
                    for r in conn.execute(
                        "SELECT inner_path, resource_kind, fault_kind, lower_priority_exists, affected_count FROM tainted_resources"
                    ).fetchall()
                }
                self.assertEqual(trows[("def/world/prefab.dlc_x.sii", "prefab_def")], ("encrypted_shadowed", 1, 1))
                self.assertEqual(trows[("def/world/road_look.dlc_x.sii", "road_look")], ("encrypted_shadowed", 1, 1))
                self.assertEqual(trows[("def/world/semaphore_profile.sii", "semaphore_profile")], ("encrypted_shadowed", 1, 1))
                self.assertEqual(trows[("map/europe/sec+0001+0000.base", "sector")], ("encrypted_shadowed", 1, 1))
                self.assertEqual(trows[("def/world/sign.extra_beyond.sii", "sign_def")], ("encrypted_isolated", 0, 0))
            finally:
                conn.close()

            # Verify MapIndex safely interprets -1 and trust_flags!
            idx = MapIndex.load_sqlite(db_part, expected_version="1.62.4.2s", expected_fingerprint="fp_shadow_test")
            try:
                self.assertTrue(idx.is_partial_index)
                self.assertTrue(idx.is_world_point_in_untrusted_sector(4200.0, 100.0))
                self.assertFalse(idx.is_world_point_in_untrusted_sector(100.0, 100.0))

                # PF 3002: has_traffic_light MUST be False (NOT bool(-1)==True!), is_topology_trusted=False
                hit_3002 = idx.get_intersection_for_node(1004)
                self.assertIsNotNone(hit_3002)
                assert hit_3002 is not None
                self.assertFalse(hit_3002[0].has_traffic_light)
                self.assertFalse(hit_3002[0].is_topology_trusted)
                self.assertEqual(hit_3002[1], -1)
                self.assertEqual(idx.get_prefab_members(3002), {})

                # PF 3001: geometry trusted, timing untrusted -> lookup_semaphore_timing_near returns None!
                hit_3001 = idx.get_intersection_for_node(1002)
                self.assertIsNotNone(hit_3001)
                assert hit_3001 is not None
                self.assertTrue(hit_3001[0].has_traffic_light)
                self.assertTrue(hit_3001[0].is_topology_trusted)
                self.assertFalse(hit_3001[0].is_timing_trusted)
                self.assertIsNone(idx.lookup_semaphore_timing_near(2.0, -105.0, 0))

                # Untrusted road 2002 (1003->1004) MUST return None instead of fake LOCAL/1-lane!
                self.assertIsNone(idx.get_directional_road_attrs(1003, 1004))
                self.assertIsNotNone(idx.get_directional_road_attrs(1001, 1002))
            finally:
                idx.close()

    def test_missing_refs_geom_mismatch_missing_member_node_and_includes(self) -> None:
        """Covers MISSING_PREFAB_DEF, MISSING_PPD, MISSING_ROAD_LOOK, PPD_NODE_COUNT_OR_GEOM_MISMATCH,
        MISSING_MEMBER_NODE, TIMING_UNTRUSTED (missing profile), and @include expansion/encryption.
        """
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            gdir = root / "game"
            mod_dir = root / "docs" / "mod"
            gdir.mkdir(parents=True)
            mod_dir.mkdir(parents=True)

            # Build sector with 6 test prefabs & 1 missing-look road
            sec0 = _build_v907_sector(
                nodes=[
                    (1, 0.0, 0.0, 0.0, 1.0, 0.0, 0, 100, 1 << 8),
                    (2, 0.0, 0.0, -50.0, 1.0, 0.0, 100, 0, 1 << 8),
                    # PF 501 (missing def)
                    (10, 100.0, 0.0, 0.0, 1.0, 0.0, 0, 501, 1 << 8),
                    (11, 100.0, 0.0, -40.0, 1.0, 0.0, 501, 0, 1 << 8),
                    # PF 502 (missing ppd)
                    (20, 200.0, 0.0, 0.0, 1.0, 0.0, 0, 502, 1 << 8),
                    (21, 200.0, 0.0, -40.0, 1.0, 0.0, 502, 0, 1 << 8),
                    # PF 503 (geom mismatch: world node at -65 instead of PPD -40 -> 25m error!)
                    (30, 300.0, 0.0, 0.0, 1.0, 0.0, 0, 503, 1 << 8),
                    (31, 300.0, 0.0, -65.0, 1.0, 0.0, 503, 0, 1 << 8),
                    # PF 504 (missing member node 41 absent from nodes!)
                    (40, 400.0, 0.0, 0.0, 1.0, 0.0, 0, 504, 1 << 8),
                    # PF 505 (defined via @include "/custom/inc_prefabs.sii", valid geometry, missing semaphore profile!)
                    (50, 500.0, 0.0, 0.0, 1.0, 0.0, 0, 505, 1 << 8),
                    (51, 500.0, 0.0, -40.0, 1.0, 0.0, 505, 0, 1 << 8),
                ],
                roads=[
                    (100, 1, 2, 50.0, "unknown_look"),
                ],
                prefabs=[
                    (501, "no_such_def", 0, [10, 11], True, "", 100.0, -20.0),
                    (502, "no_such_ppd", 0, [20, 21], True, "", 200.0, -20.0),
                    (503, "geom_bad", 0, [30, 31], True, "", 300.0, -32.0),
                    (504, "geom_bad", 0, [40, 41], True, "", 400.0, -20.0),
                    (505, "inc_ok", 0, [50, 51], True, "missing_prof", 500.0, -20.0),
                ],
            )
            base_map = _create_zip_with_encrypted_entries(
                gdir / "base_map.scs",
                {
                    "map/europe/sec+0000+0000.base": sec0,
                    "prefab/cross/good.ppd": _standard_cross_ppd(profile="cr_base", node1_z=-40.0),
                },
            )
            def_scs = _create_zip_with_encrypted_entries(
                gdir / "def.scs",
                {
                    "def/world/prefab.sii": (
                        b'SiiNunit {\n'
                        b'@include "/custom/inc_prefabs.sii"\n'
                        b'@include "/custom/missing_optional.sii"\n'
                        b'@include "/custom/locked_inc.sii"\n'
                        b'prefab_model : prefab.no_such_ppd {\n  prefab_desc: "/prefab/cross/absent.ppd"\n}\n'
                        b'prefab_model : prefab.geom_bad {\n  prefab_desc: "/prefab/cross/good.ppd"\n}\n'
                        b'}\n'
                    ),
                    "custom/inc_prefabs.sii": (
                        b'prefab_model : prefab.inc_ok {\n  prefab_desc: "/prefab/cross/good.ppd"\n}\n'
                    ),
                    "def/world/road_look.sii": b"SiiNunit {}\n",
                    "def/world/semaphore_profile.sii": b"SiiNunit {}\n",
                },
            )
            enc_inc_mod = _create_zip_with_encrypted_entries(
                mod_dir / "locked_inc.scs",
                {
                    "custom/locked_inc.sii": b"LOCKED_INCLUDE",
                    "def/world/sign.sii": b"LOCKED_SIGN",
                },
                {"custom/locked_inc.sii", "def/world/sign.sii"},
            )
            # Also add a lower-priority sign.sii in def.scs? Wait: let's keep sign.sii only in enc_inc_mod -> partial
            env = DetectedEts2Env(
                game_dir=gdir,
                docs_dir=root / "docs",
                game_version="1.62.4.2s",
                archives=[base_map, def_scs, enc_inc_mod],
                active_mods=["local:locked_inc.scs"],
                map_fingerprint="fp_edge_cases",
            )
            db = root / "edge.sqlite"
            st = MapIndexBuilder(db, diag_log_dir=root / "logs").build_sync(env=env, allow_partial=True)
            self.assertEqual(st.state, "ready")
            self.assertEqual(st.index_mode, "partial_isolated")
            self.assertEqual(st.unknown_override_risk, "cross_file_possible")

            conn = sqlite3.connect(str(db))
            try:
                rows = {
                    r[0]: (r[1], r[2], r[3])
                    for r in conn.execute(
                        "SELECT uid, has_traffic_light, trust_flags, semaphores_json FROM prefabs"
                    ).fetchall()
                }
                # 501: MISSING_PREFAB_DEF
                self.assertEqual(rows[501][0], -1)
                self.assertEqual(rows[501][1], int(PrefabTrustFlags.MISSING_PREFAB_DEF))
                # 502: MISSING_PPD
                self.assertEqual(rows[502][0], -1)
                self.assertEqual(rows[502][1], int(PrefabTrustFlags.MISSING_PPD))
                # 503: PPD_NODE_COUNT_OR_GEOM_MISMATCH (25m > 5m)
                self.assertEqual(rows[503][0], -1)
                self.assertEqual(rows[503][1], int(PrefabTrustFlags.PPD_NODE_COUNT_OR_GEOM_MISMATCH))
                # 504: MISSING_MEMBER_NODE
                self.assertEqual(rows[504][0], -1)
                self.assertEqual(rows[504][1], int(PrefabTrustFlags.MISSING_MEMBER_NODE))
                # 505: Loaded via @include! Geometry TRUSTED, but missing_prof -> TIMING_UNTRUSTED, NO iv!
                self.assertEqual(rows[505][0], 1)
                self.assertEqual(rows[505][1], int(PrefabTrustFlags.TIMING_UNTRUSTED))
                self.assertNotIn("iv", json.loads(rows[505][2])[0])

                # Road 100: MISSING_ROAD_LOOK
                ra = conn.execute(
                    "SELECT right_class, right_lanes, trust_flags FROM road_attrs WHERE road_uid=100"
                ).fetchone()
                self.assertEqual(ra, (0, 0, int(RoadTrustFlags.MISSING_ROAD_LOOK)))

                summary = json.loads(
                    conn.execute("SELECT value FROM meta WHERE key='integrity_summary_json'").fetchone()[0]
                )
                self.assertEqual(summary["sii_includes_expanded"], 1)
                self.assertEqual(summary["sii_includes_missing"], 1)
                self.assertEqual(summary["sii_includes_encrypted"], 1)
                self.assertEqual(summary["geom_mismatch_count"], 1)
            finally:
                conn.close()

    def test_partial_mode_all_sectors_encrypted_refuses_empty_index(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            gdir = root / "game"
            mod_dir = root / "docs" / "mod"
            gdir.mkdir(parents=True)
            mod_dir.mkdir(parents=True)
            base_map, def_scs = _make_base_two_sector_world(gdir)
            # Encrypt BOTH sectors -> 0 readable sectors remain!
            lock_all = _create_zip_with_encrypted_entries(
                mod_dir / "lock_all.scs",
                {
                    "map/europe/sec+0000+0000.base": b"LOCK0",
                    "map/europe/sec+0001+0000.base": b"LOCK1",
                },
                {"map/europe/sec+0000+0000.base", "map/europe/sec+0001+0000.base"},
            )
            env = DetectedEts2Env(
                game_dir=gdir,
                docs_dir=root / "docs",
                game_version="1.62.4.2s",
                archives=[base_map, def_scs, lock_all],
                active_mods=["local:lock_all.scs"],
                map_fingerprint="fp_all_locked",
            )
            db = root / "empty.sqlite"
            st = MapIndexBuilder(db, diag_log_dir=root / "logs").build_sync(env=env, allow_partial=True)
            self.assertEqual(st.state, "failed")
            self.assertFalse(db.exists())
            self.assertIn("兼容性风险", st.stage)

    def test_partial_mode_shadowed_speed_sign_marks_untrusted_and_refuses_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            gdir = root / "game"
            mod_dir = root / "docs" / "mod"
            gdir.mkdir(parents=True)
            mod_dir.mkdir(parents=True)
            base_map, def_scs = _make_base_two_sector_world(gdir)
            enc_sign = _create_zip_with_encrypted_entries(
                mod_dir / "locked_signs.scs",
                {"def/world/sign.sii": b"LOCKED_SIGN_OVERRIDE"},
                {"def/world/sign.sii"},
            )
            env = DetectedEts2Env(
                game_dir=gdir,
                docs_dir=root / "docs",
                game_version="1.62.4.2s",
                archives=[base_map, def_scs, enc_sign],
                active_mods=["local:locked_signs.scs"],
                map_fingerprint="fp_sign_shadow",
            )
            db = root / "sign_shadow.sqlite"
            st = MapIndexBuilder(db, diag_log_dir=root / "logs").build_sync(env=env, allow_partial=True)
            self.assertEqual(st.state, "ready")
            self.assertEqual(st.speed_sign_integrity, "untrusted")
            self.assertEqual(st.index_mode, "partial_isolated")


if __name__ == "__main__":
    unittest.main()
