"""Pure-Python parser for ETS2 v907 `.base` map sectors, v25 `.ppd` prefab descriptors, and prefab `.sii` defs.

Format structures cross-referenced against MIT-licensed truckermudgeon/maps and sk-zk/TruckLib.
Extracts only topology needed for route matching and traffic light association:
- Nodes: UID (uint64), world (x, y, z), quaternion rotation, backward/forward item UIDs
- Roads: UID, start/end node UIDs, real arc length (m), road look token
- Prefabs: UID, model token, origin node index, member node UIDs, show_semaphores flag
- Prefab descriptors (.ppd): control nodes, nav curves (entry->exit + semaphore_id), local semaphores
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import IntEnum, IntFlag
import math
import re
import struct
from typing import Any, Callable


_TOKEN_CHARSET = (
    "\x000123456789abcdefghijklmnopqrstuvwxyz_"
)

# TrafficSemaphoreType values that represent actual traffic lights (not barriers/gates)
TRAFFIC_LIGHT_SEMAPHORE_TYPES = frozenset({0, 2, 3, 4, 7, 9})


class RoadClass(IntEnum):
    NON_DRIVABLE = 0
    SLOW_OR_INVIS = 1
    LOCAL = 2
    EXPRESSWAY = 3
    MOTORWAY = 4


class RoadAttrFlags(IntFlag):
    NONE = 0
    RIGHT_LOW_DENSITY = 1 << 0
    LEFT_LOW_DENSITY = 1 << 1
    ONE_WAY = 1 << 2
    EXIT_TEMPLATE_HINT = 1 << 3


class PrefabKindFlags(IntFlag):
    NONE = 0
    SERVICE_OR_GAS = 1 << 0
    TOLL = 1 << 1
    ROUNDABOUT = 1 << 2
    FORK_OR_EXIT = 1 << 3
    CROSS_OR_JUNCTION = 1 << 4


class PrefabTrustFlags(IntFlag):
    """Explicit Schema v2.3 trust bitmask for prefab topology and static timing integrity."""

    TRUSTED = 0
    MISSING_PREFAB_DEF = 1 << 0               # 1: model_token absent from readable prefab*.sii
    MISSING_PPD = 1 << 1                      # 2: .ppd file unreadable / missing / parse failed
    SHADOWED_BY_ENCRYPTED_DEF = 1 << 2        # 4: prefab def or .ppd shadowed by higher-priority encrypted file
    PPD_NODE_COUNT_OR_GEOM_MISMATCH = 1 << 3  # 8: len(ppd.nodes)!=len(node_uids) or control-point back-projection > threshold
    MISSING_MEMBER_NODE = 1 << 4              # 16: >=1 prefab member node missing (e.g. across missing/encrypted sector)
    TIMING_UNTRUSTED = 1 << 5                 # 32: semaphore_profile missing or shadowed (geometry & binding remain valid!)


# Bits 0..4 (0x1F) invalidate prefab topology/geometry/lamp-binding; bit 5 (32) affects static timing ONLY.
PREFAB_TOPO_UNTRUSTED_MASK = int(
    PrefabTrustFlags.MISSING_PREFAB_DEF
    | PrefabTrustFlags.MISSING_PPD
    | PrefabTrustFlags.SHADOWED_BY_ENCRYPTED_DEF
    | PrefabTrustFlags.PPD_NODE_COUNT_OR_GEOM_MISMATCH
    | PrefabTrustFlags.MISSING_MEMBER_NODE
)


class RoadTrustFlags(IntFlag):
    """Explicit Schema v2.3 trust bitmask for road_attrs integrity."""

    TRUSTED = 0
    MISSING_ROAD_LOOK = 1 << 0   # 1: road_look token absent from readable road_look*.sii
    SHADOWED_ROAD_LOOK = 1 << 1  # 2: road_look token shadowed by higher-priority encrypted road_look*.sii


def decode_token64(val: int) -> str:
    """Decode an SCS 64-bit base-38 token into its lowercase ASCII name."""
    if val == 0:
        return ""
    chars: list[str] = []
    v = val
    while v > 0:
        rem = v % 38
        v //= 38
        if rem > 0:
            chars.append(_TOKEN_CHARSET[rem])
    return "".join(chars)


def encode_token64(text: str) -> int:
    """Encode an SCS token string (up to 12 chars of 0-9a-z_) into uint64."""
    val = 0
    mult = 1
    for ch in text.lower():
        idx = _TOKEN_CHARSET.find(ch)
        if idx <= 0:
            continue
        val += idx * mult
        mult *= 38
    return val


@dataclass(frozen=True)
class ParsedNode:
    uid: int
    x: float
    y: float
    z: float
    qw: float
    qx: float
    qy: float
    qz: float
    backward_item_uid: int
    forward_item_uid: int
    flags: int


@dataclass(frozen=True)
class ParsedRoad:
    uid: int
    start_node_uid: int
    end_node_uid: int
    length_m: float
    road_look: str
    flags: int
    right_lanes_variant: str = ""
    left_lanes_variant: str = ""
    right_template_variant: str = ""
    left_template_variant: str = ""
    flags1: int = 0
    flags2: int = 0


@dataclass(frozen=True)
class ParsedRoadLook:
    token: str
    name: str
    lanes_left_count: int
    lanes_right_count: int
    left_class: int
    right_class: int
    left_low_density: bool = False
    right_low_density: bool = False


@dataclass(frozen=True)
class ParsedPrefab:
    uid: int
    model_token: str
    origin_index: int
    node_uids: tuple[int, ...]
    show_semaphores: bool
    custom_semaphores: bool
    semaphore_profile: str
    x: float
    z: float


@dataclass(frozen=True)
class ParsedSign:
    uid: int
    x: float
    y: float
    z: float
    node_uid: int
    model_token: str


@dataclass(frozen=True)
class ParsedTrafficRule:
    rule_id: str
    rule: str
    nums: tuple[float, ...] = ()
    strs: tuple[str, ...] = ()
    additional_rules: tuple[str, ...] = ()


@dataclass(frozen=True)
class ParsedSignModel:
    token: str
    name: str
    traffic_rule: str


@dataclass(frozen=True)
class ParsedCountrySpeedInfo:
    country_id: int
    slug: str
    imperial_units: bool = False
    truck_local_limit: int = 0
    truck_local_urban: int = 0
    truck_expressway_limit: int = 0
    truck_motorway_limit: int = 0


@dataclass
class ParsedSector:
    version: int
    nodes: list[ParsedNode] = field(default_factory=list)
    roads: list[ParsedRoad] = field(default_factory=list)
    prefabs: list[ParsedPrefab] = field(default_factory=list)
    signs: list[ParsedSign] = field(default_factory=list)


class _BinReader:
    __slots__ = ("buf", "pos", "length")

    def __init__(self, buf: bytes) -> None:
        self.buf = buf
        self.pos = 0
        self.length = len(buf)

    def skip(self, n: int) -> None:
        self.pos += n

    def u8(self) -> int:
        v = self.buf[self.pos]
        self.pos += 1
        return v

    def u16(self) -> int:
        v = struct.unpack_from("<H", self.buf, self.pos)[0]
        self.pos += 2
        return v

    def i32(self) -> int:
        v = struct.unpack_from("<i", self.buf, self.pos)[0]
        self.pos += 4
        return v

    def u32(self) -> int:
        v = struct.unpack_from("<I", self.buf, self.pos)[0]
        self.pos += 4
        return v

    def u64(self) -> int:
        v = struct.unpack_from("<Q", self.buf, self.pos)[0]
        self.pos += 8
        return v

    def f32(self) -> float:
        v = struct.unpack_from("<f", self.buf, self.pos)[0]
        self.pos += 4
        return v

    def u64_str(self) -> str:
        ln = self.u64()
        if ln == 0:
            return ""
        s = self.buf[self.pos : self.pos + ln].decode("utf-8", errors="replace")
        self.pos += ln
        return s

    def skip_u64_array(self) -> None:
        n = self.u32()
        self.pos += n * 8

    def read_u64_array(self) -> tuple[int, ...]:
        n = self.u32()
        if n == 0:
            return ()
        vals = struct.unpack_from(f"<{n}Q", self.buf, self.pos)
        self.pos += n * 8
        return vals

    def skip_f32_array(self) -> None:
        n = self.u32()
        self.pos += n * 4

    def skip_u32_array(self) -> None:
        n = self.u32()
        self.pos += n * 4

    def skip_quad_info(self) -> None:
        mat_n = self.u16()
        self.pos += mat_n * 10  # token64 + u16
        col_n = self.u16()
        self.pos += col_n * 4
        self.pos += 4  # sizeX, sizeY
        stor_n = self.u32()
        self.pos += stor_n * 4
        off_n = self.u32()
        self.pos += off_n * 16  # u16, u16, float3
        norm_n = self.u32()
        self.pos += norm_n * 16  # u16, u16, float3

    def skip_veg_spheres(self) -> None:
        n = self.u32()
        self.pos += n * 20  # float3 + f32 + u32


def _read_sector_node(r: _BinReader) -> ParsedNode:
    uid, px, py, pz, qw, qx, qy, qz, b_uid, f_uid, flags = struct.unpack_from(
        "<QiiiffffQQI", r.buf, r.pos
    )
    r.pos += 56
    return ParsedNode(
        uid=uid,
        x=px / 256.0,
        y=py / 256.0,
        z=pz / 256.0,
        qw=qw,
        qx=qx,
        qy=qy,
        qz=qz,
        backward_item_uid=b_uid,
        forward_item_uid=f_uid,
        flags=flags,
    )


def _parse_item(
    r: _BinReader,
    roads_out: list[ParsedRoad],
    prefabs_out: list[ParsedPrefab],
    nodes_out: list[ParsedNode],
    *,
    allow_compound: bool,
    signs_out: list[ParsedSign] | None = None,
    on_trigger: Callable | None = None,
) -> None:
    itype = r.u32()
    # Common header: uid(8) + pos(12) + posR(12) + rot(12) + pad(4) + flags(4) + viewDistance(1) = 53 bytes
    uid, px, _py, pz = struct.unpack_from("<Qfff", r.buf, r.pos)
    flags = struct.unpack_from("<I", r.buf, r.pos + 48)[0]
    r.pos += 53

    if itype == 1:  # Terrain
        # start/end uids(16) + 2*float3(24) + 2*f32(8) + u32(4) + 3*(u64+u16)(30) + 2*(u16+u64+f32+u64+f32+3*(u64+u16+u8+u8+u16+u16)+u16+u16)(2*78=156)
        r.pos += 16 + 24 + 8 + 4 + 30 + 156
        r.skip_veg_spheres()
        r.skip_quad_info()
        r.skip_quad_info()
        r.pos += 32  # 4 * token64
    elif itype == 2:  # Building
        r.pos += 8 + 8 + 8 + 8 + 4 + 4 + 4
        r.skip_f32_array()
    elif itype == 3:  # Road
        # flags1(1)+dlcGuard(1)+flags2(2) = 4
        # roadLook(8), rightLanesVariant(8), leftLanesVariant(8), rightTemplateVariant(8), leftTemplateVariant(8) = 40
        # rightEdgeRight(8), rightEdgeLeft(8), leftEdgeRight(8), leftEdgeLeft(8) = 32
        # rightProfile(8), rightProfileCoef(4), leftProfile(8), leftProfileCoef(4) = 24
        # rightTemplateLook(8), leftTemplateLook(8), material(8) = 24
        # railings: 3 * (8+2+8+2) = 60
        # rightRoadHeight(4), leftRoadHeight(4) = 8
        # Total before startNodeUid = 4 + 40 + 32 + 24 + 24 + 60 + 8 = 192 bytes!
        flags1 = r.buf[r.pos]
        flags2 = struct.unpack_from("<H", r.buf, r.pos + 2)[0]
        road_look_raw, r_lanes_var_raw, l_lanes_var_raw, r_tmpl_var_raw, l_tmpl_var_raw = struct.unpack_from(
            "<5Q", r.buf, r.pos + 4
        )
        start_uid, end_uid, length_m = struct.unpack_from("<QQf", r.buf, r.pos + 192)
        r.pos += 192 + 20
        roads_out.append(
            ParsedRoad(
                uid=uid,
                start_node_uid=start_uid,
                end_node_uid=end_uid,
                length_m=float(length_m),
                road_look=decode_token64(road_look_raw),
                flags=flags,
                right_lanes_variant=decode_token64(r_lanes_var_raw),
                left_lanes_variant=decode_token64(l_lanes_var_raw),
                right_template_variant=decode_token64(r_tmpl_var_raw),
                left_template_variant=decode_token64(l_tmpl_var_raw),
                flags1=flags1,
                flags2=flags2,
            )
        )
    elif itype == 4:  # Prefab
        model_raw, _variant_raw = struct.unpack_from("<QQ", r.buf, r.pos)
        r.pos += 16
        r.skip_u64_array()  # parts
        node_uids = r.read_u64_array()
        r.skip_u64_array()  # connectedItemUids
        r.pos += 8  # ferryLink
        origin_index = r.u16()
        r.pos += len(node_uids) * 12  # terrainInfos: (token64 + f32) * len(node_uids)
        sem_prof_raw = r.u64()
        sem_prof_name = "" if sem_prof_raw in (0, 0xFFFFFFFFFFFFFFFF) else decode_token64(sem_prof_raw)
        prefabs_out.append(
            ParsedPrefab(
                uid=uid,
                model_token=decode_token64(model_raw),
                origin_index=origin_index,
                node_uids=node_uids,
                show_semaphores=bool(flags & 0x00080000),
                custom_semaphores=bool(flags & 0x00000002),
                semaphore_profile=sem_prof_name,
                x=float(px),
                z=float(pz),
            )
        )
    elif itype == 5:  # Model
        r.pos += 24
        r.skip_u64_array()
        r.pos += 8 + 12 + 8 + 4 + 4
    elif itype == 6:  # Company
        r.pos += 32
        n = r.u32()
        r.pos += n * 12  # u64 + u32
    elif itype == 7:  # Service
        r.pos += 16
        r.skip_u64_array()
    elif itype == 8:  # CutPlane
        r.skip_u64_array()
    elif itype == 9:  # Mover
        r.skip_u64_array()
        r.pos += 24 + 12 + 4
        r.skip_f32_array()
        r.skip_u64_array()
    elif itype == 11:  # NoWeather
        r.pos += 4 + 4 + 4 + 16 + 8
    elif itype == 12:  # City
        r.pos += 8 + 4 + 4 + 8
    elif itype == 13:  # Hinge
        r.pos += 8 + 8 + 8 + 4 + 4
    elif itype == 18:  # MapOverlay
        r.pos += 16
    elif itype == 19:  # Ferry
        r.pos += 24 + 12
    elif itype == 22:  # Garage
        r.pos += 8 + 4 + 8 + 8
        r.skip_u64_array()
    elif itype == 23:  # CameraPoint
        r.skip_u64_array()
        r.pos += 8
    elif itype == 34:  # Trigger
        r.skip_u64_array()
        node_uids = r.read_u64_array()
        actions = []
        for ordinal in range(r.u32()):
            token = r.u64()
            count = r.i32()
            params = None
            if count >= 0 and on_trigger is None:
                r.pos += count * 4
                for _ in range(r.u32()):
                    r.u64_str()
                r.skip_u64_array()
                r.pos += 8
            elif count >= 0:
                numbers = [r.f32() for _ in range(count)]
                strings = [r.u64_str() for _ in range(r.u32())]
                links = r.read_u64_array()
                params = dict(numbers=numbers, strings=strings, links=links, range=r.f32(), type=r.u32())
            if on_trigger is not None:
                actions.append((ordinal, decode_token64(token), params))
        radius = r.f32() if len(node_uids) == 1 else None
        if on_trigger is not None:
            on_trigger(uid, flags, node_uids, radius, actions)
    elif itype == 35:  # FuelPump
        r.pos += 16
        r.skip_u64_array()
    elif itype == 36:  # Sign
        s_model_raw, s_node_uid = struct.unpack_from("<QQ", r.buf, r.pos)
        r.pos += 32
        boards_n = r.u8()
        r.pos += boards_n * 24
        ov_tmpl = r.u64_str()
        if ov_tmpl != "":
            ob_n = r.u32()
            for _ in range(ob_n):
                r.pos += 8
                fl = r.u8()
                if fl & 0x01:
                    r.pos += 2
                if fl & 0x02:
                    r.pos += 8
            oi_n = r.u32()
            for _ in range(oi_n):
                r.pos += 12  # id(4) + areaName(8)
                attr_n = r.u32()
                for _ in range(attr_n):
                    av = r.u16()
                    r.pos += 4  # index
                    if av == 1:
                        r.pos += 1
                    elif av in (2, 3, 4):
                        r.pos += 4
                    elif av == 5:
                        r.u64_str()
                    elif av == 6:
                        r.pos += 8
                    else:
                        raise ValueError(f"Unknown Sign override attr type {av}")
        if signs_out is not None:
            s_tok = decode_token64(s_model_raw)
            if s_tok:
                signs_out.append(
                    ParsedSign(
                        uid=uid,
                        x=float(px),
                        y=float(_py),
                        z=float(pz),
                        node_uid=int(s_node_uid),
                        model_token=s_tok,
                    )
                )
    elif itype == 37:  # BusStop
        r.pos += 24
    elif itype == 38:  # TrafficRule
        r.skip_u64_array()
        r.skip_u64_array()
        r.pos += 12
    elif itype == 39:  # BezierPatch
        r.pos += 16 * 12 + 4 + 8 + 4 + 3 * (8 + 2 + 1)
        r.skip_veg_spheres()
        r.skip_quad_info()
    elif itype == 40 and allow_compound:  # Compound
        r.pos += 8  # nodeUid
        child_items_n = r.u32()
        for _ in range(child_items_n):
            _parse_item(r, roads_out, prefabs_out, nodes_out, allow_compound=False, signs_out=signs_out, on_trigger=on_trigger)
        child_nodes_n = r.u32()
        for _ in range(child_nodes_n):
            nodes_out.append(_read_sector_node(r))
    elif itype == 41:  # TrajectoryItem
        r.skip_u64_array()
        r.pos += 8  # flags2
        rr_n = r.u32()
        r.pos += rr_n * 28  # u32 + u64 + u32 + float3
        cp_n = r.u32()
        r.pos += cp_n * 16
        r.skip_u64_array()
    elif itype == 42:  # MapArea
        r.skip_u64_array()
        r.pos += 4
    elif itype == 43:  # FarModel
        r.pos += 8
        m_n = r.u32()
        r.pos += m_n * 20  # u64 + float3
        r.skip_u64_array()
        r.skip_u64_array()
    elif itype == 44:  # Curve
        r.pos += 36  # 4*u64 + f32
        mask = r.u32()
        sub_n = bin(mask).count("1")
        for _ in range(sub_n):
            # model(8)+flags(4)+seed(4)+stretch(4)+scale(4)+fixedStep(4)+mat(8)+color(4)+rot(4)+3*token(24)+look(8) = 76
            r.pos += 76
            r.skip_f32_array()
            r.pos += 20  # 5 * f32
    elif itype == 45:  # CameraPath
        r.skip_u64_array()
        r.skip_u64_array()
        r.skip_u64_array()
        r.skip_u64_array()
        kf_n = r.u32()
        r.pos += kf_n * 40  # 2*i32 + 2*f32 + 2*float3
        r.pos += 4
    elif itype == 46:  # Cutscene
        r.skip_u64_array()
        r.pos += 8
        act_n = r.u32()
        for _ in range(act_n):
            r.skip_u32_array()
            sp_n = r.u32()
            for _ in range(sp_n):
                r.u64_str()
            r.skip_u64_array()
            r.pos += 8
    elif itype == 47:  # Hookup
        r.u64_str()
        r.pos += 8
    elif itype == 48:  # VisibilityArea
        r.pos += 16
        r.skip_u64_array()
    elif itype == 49:  # Gate
        r.pos += 8
        r.skip_u64_array()
        for _ in range(2):
            r.u64_str()
            r.pos += 4
    else:
        raise ValueError(f"Unsupported .base item type {itype} at offset {r.pos - 57}")


def parse_sector_base(raw: bytes, *, on_trigger: Callable | None = None) -> ParsedSector:
    """Parse an ETS2 v907 `.base` sector binary."""
    if len(raw) < 20:
        raise ValueError("Sector .base buffer too short")
    r = _BinReader(raw)
    version = r.u32()
    if version != 907:
        raise ValueError(f"Unsupported .base sector version {version} (expected 907)")
    r.pos += 12  # gameId(8) + padding(4)

    roads: list[ParsedRoad] = []
    prefabs: list[ParsedPrefab] = []
    nodes: list[ParsedNode] = []
    signs: list[ParsedSign] = []

    item_count = r.u32()
    for _ in range(item_count):
        _parse_item(r, roads, prefabs, nodes, allow_compound=True, signs_out=signs, on_trigger=on_trigger)

    node_count = r.u32()
    for _ in range(node_count):
        nodes.append(_read_sector_node(r))

    # Trailing visibleAreaChildUids
    if r.pos + 4 <= r.length:
        r.skip_u64_array()

    if r.pos != r.length:
        raise ValueError(f"Sector parse length mismatch: parsed {r.pos} of {r.length} bytes")

    return ParsedSector(version=version, nodes=nodes, roads=roads, prefabs=prefabs, signs=signs)


@dataclass(frozen=True)
class PpdControlNode:
    pos: tuple[float, float, float]
    rot: tuple[float, float, float]
    input_lanes: tuple[int, ...]
    output_lanes: tuple[int, ...]


@dataclass(frozen=True)
class PpdNavCurve:
    index: int
    start_pos: tuple[float, float, float]
    end_pos: tuple[float, float, float]
    length_m: float
    next_lines: tuple[int, ...]
    prev_lines: tuple[int, ...]
    semaphore_id: int  # -1 if none


@dataclass(frozen=True)
class PpdSemaphore:
    pos: tuple[float, float, float]
    rot_quat: tuple[float, float, float, float]  # (qw, qx, qy, qz)
    sem_type: int
    lamp_id: int
    intervals: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)  # (green, orange_to_red, red, orange_to_green)
    cycle_offset: float = 0.0
    profile: str = ""


@dataclass(frozen=True)
class ParsedPpd:
    version: int
    nodes: tuple[PpdControlNode, ...]
    nav_curves: tuple[PpdNavCurve, ...]
    semaphores: tuple[PpdSemaphore, ...]

    @property
    def has_traffic_lights(self) -> bool:
        return any(s.sem_type in TRAFFIC_LIGHT_SEMAPHORE_TYPES for s in self.semaphores)

    def entry_exit_info(self) -> dict[str, dict[str, Any]]:
        """Derive entry_node_idx -> exit_node_idx curve distance and bound semaphore IDs."""
        # Map curve_idx -> output_node_idx for all curves terminating at an output lane
        curve_to_exit_node: dict[int, int] = {}
        for n_idx, node in enumerate(self.nodes):
            for c_idx in node.output_lanes:
                if c_idx >= 0:
                    curve_to_exit_node[c_idx] = n_idx

        result: dict[str, dict[str, Any]] = {}
        for entry_idx, node in enumerate(self.nodes):
            for start_c in node.input_lanes:
                if start_c < 0 or start_c >= len(self.nav_curves):
                    continue
                # BFS along next_lines to reach every reachable exit control node
                queue: list[tuple[int, float, set[int]]] = [(start_c, 0.0, set())]
                visited_state: set[int] = set()
                while queue:
                    cid, acc_len, sems = queue.pop(0)
                    if cid < 0 or cid >= len(self.nav_curves) or cid in visited_state:
                        continue
                    visited_state.add(cid)
                    c = self.nav_curves[cid]
                    new_len = acc_len + max(0.0, c.length_m)
                    new_sems = set(sems)
                    if c.semaphore_id >= 0:
                        new_sems.add(c.semaphore_id)
                    if cid in curve_to_exit_node:
                        exit_idx = curve_to_exit_node[cid]
                        key = f"{entry_idx}->{exit_idx}"
                        prev = result.get(key)
                        if prev is None:
                            result[key] = {
                                "curve_len_m": round(new_len, 2),
                                "semaphore_ids": sorted(new_sems),
                            }
                        else:
                            merged_sems = sorted(set(prev["semaphore_ids"]) | new_sems)
                            prev["semaphore_ids"] = merged_sems
                            prev["curve_len_m"] = round(min(prev["curve_len_m"], new_len), 2)
                    for nxt in c.next_lines:
                        if nxt >= 0 and nxt not in visited_state:
                            queue.append((nxt, new_len, new_sems))
        return result

    def arm_topology(self, entry_exit: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
        """Compute PPD-local branching geometry (independent of world road curvature) per entry node.

        Returns compact dict keyed by str(entry_idx) for entries with >= 2 reachable exits:
          {
            "<entry_idx>": {
              "in_lanes": int,
              "exits": {
                "<exit_idx>": {
                  "out_lanes": int,
                  "chord_ang": float,   # +right, -left in deg relative to entry forward in PPD local XZ
                  "tan_ang": float,     # outward exit tangent angle (+right, -left) in PPD local XZ
                  "len": float,
                }
              }
            }
          }
        """
        ee = entry_exit if entry_exit is not None else self.entry_exit_info()
        by_entry: dict[int, list[int]] = {}
        for k in ee:
            a_s, b_s = k.split("->")
            by_entry.setdefault(int(a_s), []).append(int(b_s))

        curve_to_exit: dict[int, int] = {}
        for ni, nd in enumerate(self.nodes):
            for c_idx in nd.output_lanes:
                if c_idx >= 0:
                    curve_to_exit[c_idx] = ni

        out: dict[str, Any] = {}
        for e_idx, exits in by_entry.items():
            if len(exits) < 2 or e_idx >= len(self.nodes):
                continue
            en = self.nodes[e_idx]
            fx, fz = en.rot[0], en.rot[2]
            fl = math.hypot(fx, fz)
            if fl < 1e-5:
                continue
            fx, fz = fx / fl, fz / fl
            # ETS2 right-hand Y-up XZ right vector of (fx, fz) is (-fz, fx)
            rx, rz = -fz, fx

            # Trace which input lanes of `en` can reach each exit node, recording their PPD-local lateral offset!
            # This gives the TRUE physical ramp departure side (left vs right) even on monolithic cloverleaf/diamond
            # interchanges where the exit node itself sits at +-90 deg on an overpass!
            exit_in_lats: dict[int, list[float]] = {}
            for start_c in en.input_lanes:
                if start_c < 0 or start_c >= len(self.nav_curves):
                    continue
                c0 = self.nav_curves[start_c]
                lat0 = (c0.start_pos[0] - en.pos[0]) * rx + (c0.start_pos[2] - en.pos[2]) * rz
                queue = [start_c]
                visited: set[int] = set()
                reached_here: set[int] = set()
                while queue:
                    cid = queue.pop(0)
                    if cid < 0 or cid >= len(self.nav_curves) or cid in visited:
                        continue
                    visited.add(cid)
                    if cid in curve_to_exit:
                        reached_here.add(curve_to_exit[cid])
                    for nxt in self.nav_curves[cid].next_lines:
                        if nxt >= 0 and nxt not in visited:
                            queue.append(nxt)
                for ex_i in reached_here:
                    exit_in_lats.setdefault(ex_i, []).append(lat0)

            ex_map: dict[str, Any] = {}
            for o_idx in sorted(set(exits)):
                if o_idx >= len(self.nodes):
                    continue
                on = self.nodes[o_idx]
                dx, dz = on.pos[0] - en.pos[0], on.pos[2] - en.pos[2]
                chord_len = math.hypot(dx, dz)
                if chord_len >= 1e-3:
                    chord_ang = math.degrees(math.atan2(dx * rx + dz * rz, dx * fx + dz * fz))
                else:
                    chord_ang = 0.0
                # ControlNode rot points inward at exit nodes -> outward travel tangent is (-rot_x, -rot_z)
                ox, oz = -on.rot[0], -on.rot[2]
                ol = math.hypot(ox, oz)
                if ol >= 1e-5:
                    tan_ang = math.degrees(math.atan2(ox * rx + oz * rz, ox * fx + oz * fz))
                else:
                    tan_ang = chord_ang
                ee_item = ee.get(f"{e_idx}->{o_idx}", {})
                lats = exit_in_lats.get(o_idx, [])
                lane_lat = round(sum(lats) / len(lats), 2) if lats else None
                ex_map[str(o_idx)] = {
                    "out_lanes": len(on.output_lanes),
                    "in_reach": len(lats),
                    "lane_lat": lane_lat,
                    "chord_ang": round(chord_ang, 1),
                    "tan_ang": round(tan_ang, 1),
                    "len": round(float(ee_item.get("curve_len_m", chord_len)), 1),
                }
            if len(ex_map) >= 2:
                out[str(e_idx)] = {
                    "in_lanes": len(en.input_lanes),
                    "exits": ex_map,
                }
        return out


def parse_ppd(raw: bytes) -> ParsedPpd:
    """Parse an ETS2 v25 `.ppd` prefab descriptor binary."""
    if len(raw) < 96:
        raise ValueError("PPD buffer too short")
    header = struct.unpack_from("<12I", raw, 0)
    version = header[0]
    if version not in (24, 25):
        raise ValueError(f"Unsupported .ppd version {version}")
    num_nodes = header[1]
    num_nav_curves = header[2]
    num_semaphores = header[4]

    ptrs = struct.unpack_from("<12I", raw, 48)
    off_nodes = ptrs[0]
    off_nav_curves = ptrs[1]
    off_semaphores = ptrs[3]

    # ControlNode: 4*u32(16) + pos(12) + rot(12) + inputLanes(32) + outputLanes(32) = 104 bytes
    nodes: list[PpdControlNode] = []
    pos = off_nodes
    for _ in range(num_nodes):
        vals = struct.unpack_from("<4I6f16i", raw, pos)
        pos += 104
        nodes.append(
            PpdControlNode(
                pos=(vals[4], vals[5], vals[6]),
                rot=(vals[7], vals[8], vals[9]),
                input_lanes=tuple(v for v in vals[10:18] if v >= 0),
                output_lanes=tuple(v for v in vals[18:26] if v >= 0),
            )
        )

    # NavCurve: token(8)+flags(4)+leadsTo(4)+startPos(12)+endPos(12)+startRot(16)+endRot(16)+len(4)+next(16)+prev(16)+cntN(4)+cntP(4)+semId(4)+rule(8)+navIdx(4) = 132 bytes
    nav_curves: list[PpdNavCurve] = []
    pos = off_nav_curves
    for idx in range(num_nav_curves):
        # Skip token(8), flags(4), leadsTo(4) = 16
        sx, sy, sz, ex, ey, ez = struct.unpack_from("<6f", raw, pos + 16)
        length_m = struct.unpack_from("<f", raw, pos + 72)[0]
        next_l = struct.unpack_from("<4i", raw, pos + 76)
        prev_l = struct.unpack_from("<4i", raw, pos + 92)
        cnt_n, cnt_p, sem_id = struct.unpack_from("<IIi", raw, pos + 108)
        pos += 132
        nav_curves.append(
            PpdNavCurve(
                index=idx,
                start_pos=(sx, sy, sz),
                end_pos=(ex, ey, ez),
                length_m=float(length_m),
                next_lines=tuple(next_l[: min(4, cnt_n)]),
                prev_lines=tuple(prev_l[: min(4, cnt_p)]),
                semaphore_id=int(sem_id),
            )
        )

    # Semaphore: pos(12)+rot(16)+type(4)+id(4)+intervals(16)+cycle(4)+profile(8)+unk1(4)+unk2(16) = 84 bytes
    semaphores: list[PpdSemaphore] = []
    pos = off_semaphores
    for _ in range(num_semaphores):
        sx, sy, sz, qw, qx, qy, qz, stype, sid, iv0, iv1, iv2, iv3, cyc, prof_raw = struct.unpack_from(
            "<7fII4ffQ", raw, pos
        )
        pos += 84
        prof_name = "" if prof_raw in (0, 0xFFFFFFFFFFFFFFFF) else decode_token64(prof_raw)
        semaphores.append(
            PpdSemaphore(
                pos=(sx, sy, sz),
                rot_quat=(qw, qx, qy, qz),
                sem_type=int(stype),
                lamp_id=int(sid),
                intervals=(float(iv0), float(iv1), float(iv2), float(iv3)),
                cycle_offset=float(cyc),
                profile=prof_name,
            )
        )

    return ParsedPpd(
        version=version,
        nodes=tuple(nodes),
        nav_curves=tuple(nav_curves),
        semaphores=tuple(semaphores),
    )


_PREFAB_BLOCK_RE = re.compile(
    r"prefab_model\s*:\s*prefab\.([0-9a-z_]+)\s*\{([^}]*)\}",
    re.IGNORECASE | re.DOTALL,
)
_PREFAB_DESC_RE = re.compile(r'prefab_desc\s*:\s*"([^"]+)"', re.IGNORECASE)
_SEM_PROF_BLOCK_RE = re.compile(
    r"tr_semaphore_profile\s*:\s*tr_sem_prof\.([0-9a-zA-Z_.]+)\s*\{([^}]*)\}",
    re.IGNORECASE | re.DOTALL,
)
_SEM_INHERITED_RE = re.compile(r"inherited\s*:\s*tr_sem_prof\.([0-9a-zA-Z_.]+)", re.IGNORECASE)
_SEM_INTERVAL_RE = re.compile(
    r"interval\[(\d*)\]\s*:\s*\(\s*([0-9.]+)\s*,\s*([0-9.]+)\s*,\s*([0-9.]+)\s*,\s*([0-9.]+)\s*\)",
    re.IGNORECASE,
)
_COUNTRY_ID_RE = re.compile(r"country_id\s*:\s*(\d+)", re.IGNORECASE)
_ROAD_LOOK_BLOCK_RE = re.compile(
    r"road_look\s*:\s*road\.([0-9a-zA-Z_]+)\s*\{([^}]*)\}",
    re.IGNORECASE | re.DOTALL,
)
_ROAD_LOOK_NAME_RE = re.compile(r'name\s*:\s*"([^"]*)"', re.IGNORECASE)
_LANES_LEFT_RE = re.compile(r"lanes_left\[\]\s*:\s*([0-9a-zA-Z_.]+)", re.IGNORECASE)
_LANES_RIGHT_RE = re.compile(r"lanes_right\[\]\s*:\s*([0-9a-zA-Z_.]+)", re.IGNORECASE)


def classify_traffic_lane_type(lane_type: str) -> int:
    """Map an SCS `traffic_lane.*` string to a `RoadClass` integer."""
    low = (lane_type or "").lower()
    if not low or "no_vehicles" in low or ".rail." in low:
        return int(RoadClass.NON_DRIVABLE)
    if "motorway" in low:
        return int(RoadClass.MOTORWAY)
    if "expressway" in low:
        return int(RoadClass.EXPRESSWAY)
    if "slow_road" in low or "dirt" in low:
        return int(RoadClass.SLOW_OR_INVIS)
    if "local" in low:
        return int(RoadClass.LOCAL)
    return int(RoadClass.LOCAL)


def resolve_effective_road_class(base_class: int, lanes_variant: str) -> int:
    """Apply `.base` per-road `rightLanesVariant`/`leftLanesVariant` override onto `road_look` base class."""
    lv = (lanes_variant or "").lower()
    if not lv:
        return base_class
    if "motorway" in lv:
        return int(RoadClass.MOTORWAY)
    if "expressway" in lv:
        return int(RoadClass.EXPRESSWAY)
    if "local" in lv:
        return int(RoadClass.LOCAL)
    if "slow" in lv or "dirt" in lv:
        return int(RoadClass.SLOW_OR_INVIS)
    if "no_veh" in lv:
        return int(RoadClass.NON_DRIVABLE)
    return base_class


def parse_road_looks_sii(text: str) -> dict[str, ParsedRoadLook]:
    """Parse `def/world/road_look*.sii` into `{look_token: ParsedRoadLook}`."""
    out: dict[str, ParsedRoadLook] = {}
    for m in _ROAD_LOOK_BLOCK_RE.finditer(text):
        tok = m.group(1).lower()
        body = m.group(2)
        nm_m = _ROAD_LOOK_NAME_RE.search(body)
        name = nm_m.group(1) if nm_m else ""
        ll = _LANES_LEFT_RE.findall(body)
        lr = _LANES_RIGHT_RE.findall(body)

        l_classes = [classify_traffic_lane_type(x) for x in ll]
        r_classes = [classify_traffic_lane_type(x) for x in lr]
        # Count drivable road lanes (excluding trams/rails/no_vehicles)
        l_drivable = sum(1 for c in l_classes if c > RoadClass.NON_DRIVABLE)
        r_drivable = sum(1 for c in r_classes if c > RoadClass.NON_DRIVABLE)
        l_cls = max(l_classes) if l_classes else int(RoadClass.NON_DRIVABLE)
        r_cls = max(r_classes) if r_classes else int(RoadClass.NON_DRIVABLE)
        l_low = any("low_density" in x.lower() for x in ll)
        r_low = any("low_density" in x.lower() for x in lr)

        out[tok] = ParsedRoadLook(
            token=tok,
            name=name,
            lanes_left_count=l_drivable,
            lanes_right_count=r_drivable,
            left_class=l_cls,
            right_class=r_cls,
            left_low_density=l_low,
            right_low_density=r_low,
        )
    return out


def classify_prefab_kind_flags(ppd_path: str) -> int:
    """Derive `PrefabKindFlags` bitmask from a prefab's `.ppd` descriptor path."""
    low = (ppd_path or "").lower()
    flags = int(PrefabKindFlags.NONE)
    if any(k in low for k in ("gas", "service", "rest", "parking", "fuel")):
        flags |= int(PrefabKindFlags.SERVICE_OR_GAS)
    if "toll" in low:
        flags |= int(PrefabKindFlags.TOLL)
    if "roundabout" in low:
        flags |= int(PrefabKindFlags.ROUNDABOUT)
    if any(k in low for k in ("fork", "exit", "hw", "highway", "motorway", "ramp")):
        flags |= int(PrefabKindFlags.FORK_OR_EXIT)
    if any(k in low for k in ("cross", "junction", "t_cross")):
        flags |= int(PrefabKindFlags.CROSS_OR_JUNCTION)
    return flags


def parse_prefab_def_sii(text: str) -> dict[str, str]:
    """Parse `def/world/prefab*.sii` into `{model_token: ppd_rel_path}`."""
    out: dict[str, str] = {}
    for m in _PREFAB_BLOCK_RE.finditer(text):
        token = m.group(1).lower()
        body = m.group(2)
        dm = _PREFAB_DESC_RE.search(body)
        if dm:
            path = dm.group(1).strip().lstrip("/")
            out[token] = path
    return out


def is_sane_traffic_light_intervals(iv: tuple[float, float, float, float] | None) -> bool:
    """Reject non-timing barrier/bridge activation distances and degenerate intervals."""
    if iv is None or len(iv) != 4:
        return False
    g, otr, r, otg = iv
    if not all(math.isfinite(x) for x in iv):
        return False
    return (4.0 <= g <= 90.0) and (0.0 <= otr <= 8.0) and (4.0 <= r <= 120.0) and (0.0 <= otg <= 6.0)


def parse_semaphore_profiles_sii(text: str) -> dict[str, dict[str, Any]]:
    """Parse `def/world/semaphore_profile*.sii` into `{profile_name: {inherited, default_iv, ivs}}`."""
    out: dict[str, dict[str, Any]] = {}
    for m in _SEM_PROF_BLOCK_RE.finditer(text):
        pname = m.group(1).lower()
        body = m.group(2)
        inh_m = _SEM_INHERITED_RE.search(body)
        inherited = inh_m.group(1).lower() if inh_m else None
        ivs: dict[int, tuple[float, float, float, float]] = {}
        default_iv: tuple[float, float, float, float] | None = None
        for im in _SEM_INTERVAL_RE.finditer(body):
            tup = (
                round(float(im.group(2)), 2),
                round(float(im.group(3)), 2),
                round(float(im.group(4)), 2),
                round(float(im.group(5)), 2),
            )
            if im.group(1) == "":
                default_iv = tup
            else:
                ivs[int(im.group(1))] = tup
        out[pname] = {"inherited": inherited, "default_iv": default_iv, "ivs": ivs}
    return out


def resolve_semaphore_profile_timing(
    profiles: dict[str, dict[str, Any]],
    base_name: str,
    country_slug: str = "",
    lamp_id: int = 0,
) -> tuple[str, tuple[float, float, float, float]] | None:
    """Resolve `(resolved_profile_name, (green, orange_to_red, red, orange_to_green))` with country inheritance."""
    base = (base_name or "").strip().lower()
    if not base:
        return None
    candidates: list[str] = []
    if country_slug:
        candidates.append(f"{base}.{country_slug.lower()}")
    candidates.append(base)
    for start in candidates:
        cur: str | None = start
        seen: set[str] = set()
        while cur and cur in profiles and cur not in seen:
            seen.add(cur)
            entry = profiles[cur]
            iv = entry["ivs"].get(lamp_id) or entry["default_iv"]
            if iv is not None and is_sane_traffic_light_intervals(iv):
                return (cur, iv)
            cur = entry.get("inherited")
    return None


def parse_country_id_from_sui(text: str) -> int | None:
    m = _COUNTRY_ID_RE.search(text)
    return int(m.group(1)) if m else None


_IMPERIAL_UNITS_RE = re.compile(r"imperial_units\s*:\s*(true|false)", re.IGNORECASE)
_TRAFFIC_RULE_BLOCK_RE = re.compile(
    r"traffic_rule_data\s*:\s*traffic_rule\.([0-9a-zA-Z_]+)\s*\{([^}]*)\}",
    re.IGNORECASE | re.DOTALL,
)
_SIGN_MODEL_BLOCK_RE = re.compile(
    r"sign_model\s*:\s*sign\.([0-9a-zA-Z_]+)\s*\{([^}]*)\}",
    re.IGNORECASE | re.DOTALL,
)
_COUNTRY_SPEED_BLOCK_RE = re.compile(
    r"country_speed_limit\s*:\s*([0-9a-zA-Z_.]+)\s*\{([^}]*)\}",
    re.IGNORECASE | re.DOTALL,
)


def parse_country_sui_info(text: str) -> tuple[int | None, bool]:
    """Return `(country_id, imperial_units)` from `def/country/<slug>.sui`."""
    cid = parse_country_id_from_sui(text)
    im = _IMPERIAL_UNITS_RE.search(text)
    is_imp = bool(im and im.group(1).lower() == "true")
    return (cid, is_imp)


def parse_country_truck_speed_limits_sii(text: str) -> dict[str, int]:
    """Parse `.speed_limit.truck` block in `def/country/<slug>/speed_limits.sii`.

    Returns dict with keys: `local_limit`, `local_urban`, `expressway_limit`, `motorway_limit` (raw country units).
    """
    out = {"local_limit": 0, "local_urban": 0, "expressway_limit": 0, "motorway_limit": 0}
    for m in _COUNTRY_SPEED_BLOCK_RE.finditer(text):
        body = m.group(2)
        vm = re.search(r"vehicle_speed_class\s*:\s*([0-9a-zA-Z_]+)", body, re.IGNORECASE)
        if not vm or vm.group(1).lower() != "truck":
            continue
        cur_lane = ""
        for raw_ln in body.splitlines():
            ln = raw_ln.split("#", 1)[0].strip()
            if not ln:
                continue
            lm = re.match(r"lane_speed_class\[\]\s*:\s*([0-9a-zA-Z_]+)", ln, re.IGNORECASE)
            if lm:
                cur_lane = lm.group(1).lower()
                continue
            vm_lim = re.match(r"limit\[\]\s*:\s*(\d+)", ln, re.IGNORECASE)
            if vm_lim and cur_lane:
                val = int(vm_lim.group(1))
                if cur_lane == "local_road":
                    out["local_limit"] = val
                elif cur_lane == "expressway":
                    out["expressway_limit"] = val
                elif cur_lane == "motorway":
                    out["motorway_limit"] = val
                continue
            vm_urb = re.match(r"urban_limit\[\]\s*:\s*(\d+)", ln, re.IGNORECASE)
            if vm_urb and cur_lane == "local_road":
                out["local_urban"] = int(vm_urb.group(1))
        break
    return out


def parse_traffic_rules_sii(text: str) -> dict[str, ParsedTrafficRule]:
    """Parse `def/world/traffic_rules*.sii` into `{rule_id: ParsedTrafficRule}`."""
    out: dict[str, ParsedTrafficRule] = {}
    for m in _TRAFFIC_RULE_BLOCK_RE.finditer(text):
        tid = m.group(1).lower()
        body = m.group(2)
        rm = re.search(r'rule\s*:\s*"([^"]+)"', body, re.IGNORECASE)
        nums = tuple(float(x) for x in re.findall(r"num_params\[\]\s*:\s*([0-9.+-]+)", body))
        strs = tuple(re.findall(r'str_params\[\]\s*:\s*"([^"]+)"', body))
        adds = tuple(x.lower() for x in re.findall(r"additional_rules\[\]\s*:\s*traffic_rule\.([0-9a-zA-Z_]+)", body))
        out[tid] = ParsedTrafficRule(
            rule_id=tid,
            rule=rm.group(1).lower() if rm else "",
            nums=nums,
            strs=strs,
            additional_rules=adds,
        )
    return out


def parse_sign_models_sii(text: str) -> dict[str, ParsedSignModel]:
    """Parse `def/world/sign*.sii` returning models that reference a `traffic_rule`."""
    out: dict[str, ParsedSignModel] = {}
    for m in _SIGN_MODEL_BLOCK_RE.finditer(text):
        tok = m.group(1).lower()
        body = m.group(2)
        tr_m = re.search(r"traffic_rule\s*:\s*traffic_rule\.([0-9a-zA-Z_]+)", body, re.IGNORECASE)
        if not tr_m:
            continue
        nm_m = re.search(r'sign_name\s*:\s*"([^"]*)"', body, re.IGNORECASE)
        out[tok] = ParsedSignModel(
            token=tok,
            name=nm_m.group(1) if nm_m else "",
            traffic_rule=tr_m.group(1).lower(),
        )
    return out


def resolve_truck_speed_rule(
    rule_id: str,
    traffic_rules: dict[str, ParsedTrafficRule],
    *,
    country_info: ParsedCountrySpeedInfo | None = None,
) -> tuple[int, int, bool, str] | None:
    """Resolve a sign's `traffic_rule` to `(limit_kmh, raw_limit, is_imperial, rule_kind)` for trucks.

    Returns `None` for non-speed rules, resets/limit_end (0), or speed bumps.
    Handles:
    - Direct `speed_limit` rules (e.g. `limit_60`, `limit_60_t`)
    - Combined car/truck rules (e.g. `limit_80_60` -> prefers truck-specific `limit_60_t`)
    - `city_start` rules -> uses country's `truck_local_urban` when available
    - Imperial countries (e.g. UK `imperial_units=True`) -> converts mph to km/h (`round(mph * 1.609344)`)
    """
    rid = (rule_id or "").strip().lower()
    if not rid:
        return None
    rdef = traffic_rules.get(rid)
    if rdef is None:
        return None

    is_imp = bool(country_info and country_info.imperial_units)

    if rid == "city_start":
        if country_info is None or country_info.truck_local_urban <= 0:
            return None
        raw_val = int(country_info.truck_local_urban)
        lim_kmh = int(round(raw_val * 1.609344)) if is_imp else raw_val
        return (lim_kmh, raw_val, is_imp, "city_start")

    if rid in ("speed_bump", "speed_bump2"):
        return None

    # Check truck-specific additional rule first (e.g. limit_80_60 -> limit_60_t)
    truck_specific_val: float | None = None
    for add_id in rdef.additional_rules:
        ad = traffic_rules.get(add_id)
        if ad and ad.rule == "speed_limit" and ad.nums and ad.nums[0] > 0:
            if any("truck" in s.lower() for s in ad.strs):
                truck_specific_val = ad.nums[0]
                break

    if truck_specific_val is not None:
        raw_val = int(round(truck_specific_val))
        lim_kmh = int(round(raw_val * 1.609344)) if is_imp else raw_val
        return (lim_kmh, raw_val, is_imp, "speed_sign_truck")

    if rdef.rule == "speed_limit" and rdef.nums and rdef.nums[0] > 0:
        # Ignore car-only/bus-only rules that explicitly exclude trucks (if any)
        strs_low = [s.lower() for s in rdef.strs]
        if strs_low and not any("truck" in s for s in strs_low):
            # If str_params restricts to specific vehicle classes without truck, skip
            if any(k in s for s in strs_low for k in ("car", "bus", "train", "tram")):
                return None
        raw_val = int(round(rdef.nums[0]))
        lim_kmh = int(round(raw_val * 1.609344)) if is_imp else raw_val
        return (lim_kmh, raw_val, is_imp, "speed_sign")

    return None


_SECTOR_NAME_RE = re.compile(r"^sec([+-]\d+)([+-]\d+)\.base$", re.IGNORECASE)
_SII_INCLUDE_RE = re.compile(r'^\s*@include\s+"([^"]+)"', re.IGNORECASE)


def parse_sector_coords(fname: str) -> tuple[int, int] | None:
    """Parse `(sec_x, sec_z)` integer coordinates from an ETS2 sector filename like `sec+0009+0014.base`."""
    m = _SECTOR_NAME_RE.match(fname.strip())
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)))


def extract_sii_includes(text: str, *, base_dir: str = "") -> list[str]:
    """Extract normalized VFS paths referenced by `@include "..."` directives in an SII/SUI file.

    Ignores commented-out lines starting with `#` or `//`.
    """
    includes: list[str] = []
    norm_base = base_dir.replace("\\", "/").strip("/")
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#") or stripped.startswith("//"):
            continue
        m = _SII_INCLUDE_RE.match(stripped)
        if not m:
            continue
        inc = m.group(1).strip().replace("\\", "/")
        if not inc:
            continue
        if inc.startswith("/"):
            resolved = inc.lstrip("/")
        elif norm_base:
            resolved = f"{norm_base}/{inc}".lstrip("/")
        else:
            resolved = inc
        # Normalize any redundant slashes or './'
        parts: list[str] = []
        for seg in resolved.split("/"):
            if not seg or seg == ".":
                continue
            if seg == "..":
                if parts:
                    parts.pop()
                continue
            parts.append(seg)
        if parts:
            path_norm = "/".join(parts)
            if path_norm not in includes:
                includes.append(path_norm)
    return includes


def verify_prefab_control_nodes_geometry(
    pf: ParsedPrefab,
    ppd: ParsedPpd,
    node_coords: dict[int, tuple[float, float, float, float, int]],
    *,
    max_err_m: float = 5.0,
) -> tuple[bool, float, str]:
    """Verify PPD control-node count and world back-projection congruence against `.base` member nodes.

    Returns `(is_ok, max_observed_err_m, status_code)`:
    - `status_code == "missing_member_node"` if any member node UID is absent from `node_coords`.
    - `status_code == "node_count_mismatch"` if `len(ppd.nodes) != len(pf.node_uids)` or `origin_index` out of range.
    - `status_code == "geom_mismatch"` if any control node deviates by `> max_err_m`.
    - `status_code == "ok"` otherwise.
    """
    n_pf = len(pf.node_uids)
    if n_pf == 0:
        return (False, float("inf"), "missing_member_node")
    if any(u not in node_coords for u in pf.node_uids):
        return (False, float("inf"), "missing_member_node")
    n_ppd = len(ppd.nodes)
    if n_ppd != n_pf or pf.origin_index < 0 or pf.origin_index >= n_ppd:
        return (False, float("inf"), "node_count_mismatch")

    ox, oz, oqw, oqy, _ = node_coords[pf.node_uids[0]]
    onode = ppd.nodes[pf.origin_index]
    max_d = 0.0
    for bi in range(1, n_pf):
        p_idx = (bi + pf.origin_index) % n_ppd
        pnode = ppd.nodes[p_idx]
        wx, wz, _ = transform_ppd_point_to_world(
            pnode.pos[0], pnode.pos[2], ox, oz, oqw, oqy, onode
        )
        nx, nz, _, _, _ = node_coords[pf.node_uids[bi]]
        d = math.hypot(wx - nx, wz - nz)
        if d > max_d:
            max_d = d
    if max_d > max_err_m:
        return (False, round(max_d, 4), "geom_mismatch")
    return (True, round(max_d, 4), "ok")


def transform_ppd_point_to_world(
    local_x: float,
    local_z: float,
    origin_world_x: float,
    origin_world_z: float,
    origin_world_qw: float,
    origin_world_qy: float,
    origin_ppd_node: PpdControlNode,
) -> tuple[float, float, float]:
    """Transform a PPD-local (x, z) point to ETS2 world (x, z), returning (wx, wz, yaw_delta_rad).

    In ETS2 `.base` prefabs, `prefab.node_uids[0]` anchors `ppd.nodes[prefab.origin_index]`.
    Verified across 129 traffic-light prefabs (<=0.039m) and 30/30 live Local\\ETS2LASemaphore items (<=0.01m).
    """
    node_rot = math.atan2(-origin_world_qy, origin_world_qw) * 2.0 - math.pi / 2.0
    ppd_rot = math.atan2(origin_ppd_node.rot[2], origin_ppd_node.rot[0])
    delta = node_rot - ppd_rot
    dx = local_x - origin_ppd_node.pos[0]
    dz = local_z - origin_ppd_node.pos[2]
    cos_d = math.cos(delta)
    sin_d = math.sin(delta)
    wx = origin_world_x + dx * cos_d - dz * sin_d
    wz = origin_world_z + dx * sin_d + dz * cos_d
    return (wx, wz, delta)
