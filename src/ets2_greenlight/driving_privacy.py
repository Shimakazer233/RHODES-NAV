"""Privacy boundary for locally recorded and re-exported driving sessions."""

from __future__ import annotations

from functools import lru_cache
import math
import os
from pathlib import Path
import re
from typing import Any

from .config import AppConfig, MAP_RUNTIME_MODES
from .diagnostics import sanitize_text
from .models import ChannelStatus


# Only replay parameters and display settings. Never copy an entire config,
# including user directories, custom voice pack names or local service endpoints.
_NUMERIC_FIELDS = """
    lead_time_sec audio_latency_sec late_stop_min_sec jump_skip_upper_sec stop_speed_kmh
    stop_hold_sec exit_speed_kmh search_radius_m preview_max_distance_m lateral_corridor_m
    facing_max_angle_deg intersection_cluster_radius_m sample_hz heartbeat_timeout_sec
    strict_transition_verification voice_enabled preview_enabled greenwave_enabled
    greenwave_voice_enabled highway_exit_enabled highway_exit_voice_enabled highway_hud_enabled
    highway_straight_hud_enabled highway_straight_voice_enabled toll_enabled toll_voice_enabled
    speed_assist_enabled road_limit_notice_enabled road_limit_voice_enabled overspeed_visual_enabled
    overspeed_tolerance_kmh road_limit_display_sec overspeed_display_sec speed_hud_x speed_hud_y
    highway_exit_config_version highway_exit_lead_sec highway_exit_buffer_m
    highway_exit_fixed_distance_m highway_exit_min_distance_m highway_exit_max_distance_m
    highway_exit_late_skip_m highway_exit_min_speed_kmh highway_exit_stable_sec
    highway_exit_announce_service highway_hud_show_distance_m greenwave_min_verified_cycles
    greenwave_use_map_timing greenwave_margin_start_sec greenwave_margin_end_sec
    greenwave_max_horizon_sec greenwave_min_speed_kmh greenwave_min_speed_limit_ratio
    greenwave_max_drop_ratio greenwave_max_drop_kmh greenwave_max_boost_kmh
    greenwave_reaction_sec greenwave_comfort_accel_mps2 greenwave_comfort_decel_mps2
    greenwave_display_confirm_sec greenwave_stable_sec greenwave_min_interval_width_kmh
    greenwave_max_distance_error_ratio greenwave_near_onset_enabled
    greenwave_near_onset_max_distance_m greenwave_near_onset_max_eta_sec
    greenwave_near_onset_min_speed_kmh hud_scale hud_opacity hud_show_distance_m
    hud_auto_hide hud_click_through map_compat_mode
""".split()
_CHOICES = {
    "map_runtime_mode": MAP_RUNTIME_MODES,
    "semaphore_facing_axis": ("-z", "+z"),
    "highway_exit_lead_mode": ("dynamic", "fixed"),
    "greenwave_speech_mode": ("auto", "full_only", "stitch_only"),
    "voice_missing_fallback": ("default_voice", "same_pack_generic", "mute"),
}


def safe_config(cfg: AppConfig | dict[str, Any]) -> dict[str, Any]:
    values = vars(cfg) if isinstance(cfg, AppConfig) else cfg
    if not isinstance(values, dict):
        return {}
    result = {}
    for key in _NUMERIC_FIELDS:
        value = values.get(key)
        if type(value) in (int, float, bool) and abs(value) < 2**31:
            result[key] = value
    for key, choices in _CHOICES.items():
        if isinstance(values.get(key), str) and values[key] in choices:
            result[key] = values[key]
    return result


_PRIVATE_FIELDS = frozenset({
    "user", "username", "windowsuser", "hostname", "computername", "activeprofile",
    "profile", "profilename", "profileid", "playername", "accountname", "accountid",
    "steam", "steamid", "steamid64", "steamuserid", "steamname", "userprofile",
    "activevoicepack", "cliplabel", "privatekey", "signingkey", "password", "secret",
    "apikey", "accesstoken", "refreshtoken", "authorization", "cookie", "email",
    "account", "useraccount", "displayname", "userdata", "realname", "personalname",
    "profiles", "userdirectory", "userdir", "homedir", "steamaccountid", "windowsusername",
    "login", "loginname", "userid", "playerid", "steamusername", "steamid32", "steamprofile",
})
_REPLAY_VALUES = {
    "record_type": {"session_header", "event", "frame"},
    "status": {status.value for status in ChannelStatus},
}
_IDENTIFIERS = {
    "session_id": re.compile(r"[a-f0-9]{8}", re.I),
    "route_hash": re.compile(r"[a-f0-9]{12}", re.I),
    "map_fingerprint": re.compile(r"[a-f0-9]{20}", re.I),
}
_STEAM_ID = re.compile(r"(?<!\d)7656119\d{10}(?!\d)|STEAM_\d+:\d+:\d+|\[U:\d+:\d+\]", re.I)
_PERSONAL_PATH = re.compile(
    r"""(?:[A-Za-z]:[\\/]|\\\\|//|<USER_HOME>[\\/]|(?:^|[\s="'(])(?:~/|/(?:home|Users|mnt|root|var|tmp)/))"""
    r"""[^"'<>\r\n|]*""",
    re.I,
)
_SECRET_TEXT = re.compile(
    r"-----BEGIN [^\r\n]*PRIVATE KEY|(?:user(?:name)?|steam_?id|password|private_?key|api_?key)\s*[:=]"
    r"|(?:用户名|玩家名|档案名)\s*[:：=]",
    re.I,
)


def _clean_text(text: str) -> str:
    if _SECRET_TEXT.search(text):
        return "<REDACTED>"
    text = _PERSONAL_PATH.sub("<PATH>", text)
    return sanitize_text(_STEAM_ID.sub("<STEAM_ID>", text))


@lru_cache(maxsize=2048)
def _short_text(text: str, identity: tuple[str, ...]) -> str:
    # Repeated status codes dominate each frame. Scope the cache to the
    # current user and machine, including when a different user imports a log.
    if text and text.strip().lower() in identity:
        return "<USER>"
    return _clean_text(text)


@lru_cache(maxsize=1024)
def _field_name(key: str) -> str:
    return key.lower().replace("_", "").replace("-", "").replace(" ", "")


def sanitize_record(row: dict[str, Any]) -> dict[str, Any]:
    """Return a clean copy, preserving numeric map UIDs and JSON field types."""
    identity = tuple(os.environ.get(k, "").lower() for k in ("USERNAME", "USER", "COMPUTERNAME", "USERPROFILE"))

    def clean(value: Any) -> Any:
        if isinstance(value, dict):
            result = {}
            for key, item in value.items():
                key = str(key)
                name = _field_name(key)
                if name in _PRIVATE_FIELDS:
                    continue
                if name in ("config", "settings", "configuration"):
                    result[key] = safe_config(item)
                elif key in _REPLAY_VALUES and isinstance(item, str) and item in _REPLAY_VALUES[key]:
                    result[key] = item
                elif key in _IDENTIFIERS and isinstance(item, str) and _IDENTIFIERS[key].fullmatch(item):
                    # A short numeric login may also occur inside an opaque
                    # session ID. Replacing it would break the file grouping.
                    result[key] = item
                else:
                    # Preserve technical field names even on a machine whose
                    # login happens to be "route", "speed" or "frame".
                    if not key.isidentifier() or "7656119" in key:
                        key = _clean_text(key)
                    result[key] = clean(item)
            return result
        if isinstance(value, (list, tuple)):
            return [clean(item) for item in value]
        if isinstance(value, Path):
            return "<PATH>"
        if isinstance(value, str):
            return _short_text(value, identity) if len(value) <= 128 else _clean_text(value)
        if isinstance(value, (int, float)):
            if 76561190000000000 <= value < 76561200000000000:
                return "<STEAM_ID>"
            if isinstance(value, float) and not math.isfinite(value):
                return None
        return value

    return clean(row)
