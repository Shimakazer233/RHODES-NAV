"""Portable layout, safe extraction and migration. Never deploy the staged SDK."""
from __future__ import annotations

import json
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import stat
import zipfile

from .update_release import MIB, UpdateError, digest, filename, require

MAIN = "RHODES_NAV.exe"
HELPER = "RHODES_Updater.exe"
FILES = "release-files.json"
CONFIG = "config/default_config.json"
BUILTIN = "data/voice_packs/builtin_default/"
REQUIRED = (MAIN, HELPER, CONFIG, "_internal/base_library.zip", "assets/audio/green_soon_zh.wav",
            BUILTIN + "manifest.json", BUILTIN + "AUDIO_PROVENANCE.json",
            "vendor/ets2la_sdk_1.62/ets2la_plugin.dll", "vendor/ets2la_sdk_1.62/scs-telemetry.dll")


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def plain(path):
    attrs = path.lstat()
    require(not stat.S_ISLNK(attrs.st_mode)
            and not getattr(attrs, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT,
            "目录中有链接或重解析点，请手动升级")


def walk(root):
    for path in root.iterdir():
        plain(path)
        if path.is_dir():
            yield from walk(path)
        else:
            yield path


def safe_part(part):
    return (part and not part.endswith((".", " ")) and not re.search(r'[\x00-\x1f<>:"/\\|?*]', part)
            and not PureWindowsPath(part).is_reserved())


def layout(root, tag, *, full=False):
    plain(root)
    plain(root / FILES)
    info = read(root / FILES)
    require(info["version"] == tag and info["project"] == "RHODES-NAV", "当前安装版本不匹配")
    files = info["files"]
    require(all(rel in files for rel in REQUIRED), "便携包资源清单缺失")
    for rel in files if full else REQUIRED:
        parts = rel.split("/")
        require(all(safe_part(p) for p in parts), "非法资源路径")
        path = root / rel
        require(path.is_file() and path.resolve().is_relative_to(root), "安装缺少必要资源")
        if rel != CONFIG:
            require(digest(path) == files[rel], "程序或内置资源已改变")
    require(files[MAIN] == files[HELPER], "更新助手与主程序版本不一致")
    return files


def inventory(z, expected):
    members = {}
    total = 0
    require(0 < len(z.filelist) <= 4000, "ZIP 项数异常")
    for item in z.filelist:
        parts = item.orig_filename.split("/")
        require(len(parts) >= 2 and parts[0] == expected and all(safe_part(p) for p in parts),
                "ZIP 目录或路径不合法")
        mode = stat.S_IFMT(item.external_attr >> 16)
        require(mode in (0, stat.S_IFREG) and not item.external_attr & 0x410
                and not item.flag_bits & 1, "拒绝链接、加密或目录项")
        total += item.file_size
        require(total <= 256 * MIB and item.file_size <= 96 * MIB
                and item.file_size <= 200 * max(1, item.compress_size), "ZIP 解压体积异常")
        rel = "/".join(parts[1:])
        require(rel.casefold() not in members, "ZIP 路径重名")
        members[rel.casefold()] = (rel, item)
    return members.values()


def extract(archive, tag, stage):
    stage.mkdir()
    with zipfile.ZipFile(archive) as z:
        members = inventory(z, filename(tag)[:-4])
        for rel, item in members:
            target = stage / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            require(target.resolve().is_relative_to(stage), "越界路径")
            with z.open(item) as source, target.open("xb") as out:
                shutil.copyfileobj(source, out)
            require(target.stat().st_size == item.file_size, "解压不完整")
    files = layout(stage, tag, full=True)
    require(set(files) | {FILES} == {rel for rel, _ in members}, "文件清单不完整")
    require(digest(stage / CONFIG) == files[CONFIG], "配置模板损坏")
    exe = (stage / MAIN).read_bytes()
    start = int.from_bytes(exe[60:64], "little")
    require(exe[:2] == b"MZ" and exe[start:start+6] == b"PE\0\0\x64\x86", "入口不是 x64 程序")
    clips = read(stage / BUILTIN / "manifest.json")["clips"]
    require(len(clips) >= 51 and all(BUILTIN + c["rel_processed"] in files for c in clips.values()),
            "内置语音不完整")


def space(parent, extra=0):
    if shutil.disk_usage(parent).free < 512 * MIB + extra:
        raise UpdateError("可用空间不足，请清理安装盘后重试")


def unlocked(path):
    if os.name != "nt":
        return
    import ctypes as ct
    kernel = ct.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.restype = ct.c_void_p
    handle = kernel.CreateFileW(str(path), 0x80000000, 0, None, 3, 0, None)
    if handle == ct.c_void_p(-1).value:
        raise UpdateError("文件占用或不可读，请关闭占用程序后重试")
    kernel.CloseHandle(ct.c_void_p(handle))


def migrate(app, stage, old):
    """The entire original stays in backup, including conflicts and obsolete binaries."""
    user_files = []
    conflicts = 0
    for path in walk(app):
        unlocked(path)
        rel = path.relative_to(app).as_posix()
        if rel == FILES or (rel in old and rel != CONFIG):
            continue
        dest = stage / rel
        if rel != CONFIG and (dest.exists() or rel.lower().startswith(("_internal/", "vendor/", BUILTIN))
                              or path.suffix.lower() in (".exe", ".dll", ".pyd", ".sys")):
            conflicts += 1
            continue
        user_files.append((path, dest))
    space(app.parent, sum(p.stat().st_size for p, _ in user_files))
    for path, dest in user_files:
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, dest)
        require(digest(path) == digest(dest), "个人文件复制校验失败")
    return conflicts
