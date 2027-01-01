"""Only for fresh disposable onedir installations built from pinned release ZIPs."""
import ctypes as ct
import json
import os
import re
import shutil
import stat
import tempfile
import time
import zipfile
from pathlib import Path, PureWindowsPath

from gitee import MIB, ROOT, CheckFailed, release

# Independent acceptance records, never used to choose a remote version.
RECORDS = {
    "v1.3.2-beta": (21633716, "656f5d49585cd1bbaa7a94fd682994e424c5630a49190120cb458e823c541688"),
    "v1.3.3-beta": (22675587, "0b5afae3c921ad6ee50d566022b8021455897d55ce1cca1dbb3e7d4f161c598a"),
    "v1.4.0-beta": (19017497, "e1c00408f4a3fa30517525ac10bae653e4a0599333c6491fbc957056f234ff9e"),
}
SOURCES = {
    "v1.3.2-beta": ROOT / "dist",
    "v1.3.3-beta": Path("D:/RHODES_NAV_v133_audio/dist"),
    "v1.4.0-beta": ROOT / "dist/candidate-20270101-e1c00408",
}
EXE = "RHODES_NAV.exe"
CONFIG = "config/default_config.json"
PACK = "data/voice_packs/lab_voice"
USER_FILES = (CONFIG, PACK + "/manifest.json", PACK + "/processed/ready.wav", "notes/随车记录.txt")
CACHE = "data/map_index_v2.sqlite"


def require(ok, message):
    if not ok:
        raise CheckFailed(message)


def reference(tag):
    archive = SOURCES[tag] / f"RHODES_NAV_{tag}_win64.zip"
    release.verify_local_package_pair(archive, Path(str(archive) + ".sha256"))
    return archive


def inventory(z, root):
    entries = {}
    total = 0
    require(0 < len(z.filelist) <= 3000, "成员数异常")
    for item in z.filelist:
        parts = item.orig_filename.split("/")
        require(len(parts) > 1 and parts[0] == root, "包根目录错误")
        for part in parts:
            require(part and not part.endswith((".", " ")) and
                    not re.search(r'[\x00-\x1f<>:"/\\|?*]', part) and
                    not PureWindowsPath(part).is_reserved(), "危险路径")
        mode = stat.S_IFMT(item.external_attr >> 16)
        require(mode in (0, stat.S_IFREG) and not item.external_attr & 0x410
                and not item.flag_bits & 1, "拒绝链接、目录或加密项")
        total += item.file_size
        require(total <= 160*MIB and item.file_size <= 64*MIB and
                item.file_size <= 150 * max(1, item.compress_size), "解压大小异常")
        relative = "/".join(parts[1:])
        key = relative.casefold()
        require(key not in entries, "重复路径")
        entries[key] = (relative, item)
    return entries


def verify_record(archive, tag):
    actual = archive.stat().st_size, release.compute_sha256(archive)
    require(RECORDS.get(tag) == actual, f"{tag} 未获本地记录确认，停止 {actual}")
    require(archive.name == f"RHODES_NAV_{tag}_win64.zip", "包名错误")


def verify_installed(app, tag):
    archive = app.parent / ("download-" + tag) / f"RHODES_NAV_{tag}_win64.zip"
    verify_record(archive, tag)
    with zipfile.ZipFile(archive) as z:
        require(z.read(f"{archive.stem}/{EXE}") == (app / EXE).read_bytes(), "已安装入口与自检版本不符")


def unpack(archive, tag, dest):
    verify_record(archive, tag)
    with zipfile.ZipFile(archive) as z:
        files = inventory(z, archive.stem)
        for key in (EXE, CONFIG, "_internal/base_library.zip", "data/voice_packs/builtin_default/manifest.json"):
            require(key.casefold() in files, "便携包缺件")
        readme = z.read(files["readme_使用说明.txt"][1]).decode("utf-8")
        require(f"RHODES NAV {tag} " in readme[:200], "说明版本错误")
        exe = z.read(files[EXE.casefold()][1])
        offset = int.from_bytes(exe[60:64], "little")
        require(exe[:2] == b"MZ" and exe[offset:offset+6] == b"PE\0\0\x64\x86", "入口非 x64")
        require(z.testzip() is None, "CRC 失败")
        dest.mkdir()
        for rel, item in files.values():
            target = dest / rel
            require(target.resolve().is_relative_to(dest.resolve()), "越界")
            target.parent.mkdir(parents=True, exist_ok=True)
            with z.open(item) as source, target.open("xb") as out:
                shutil.copyfileobj(source, out)
            require(target.stat().st_size == item.file_size, "解压不完整")
    print(tag, "pinned, x64, CRC OK", len(files), "files")
    return set(files)


def preflight(folder):
    require(shutil.disk_usage(folder).free >= 512*MIB, "空间不足")
    with tempfile.TemporaryFile(dir=folder) as f:
        f.write(b"write test")


def seed(app):
    base = app.parent
    for name in ("game", "docs", "profile", "temp", "roaming", "local"):
        (base / name).mkdir()
    # 1.3.x falls back to other Steam locations unless both markers exist.
    for file in ("base_map.scs", "def.scs"):
        (base / "game" / file).touch()
    log = base / "docs/game.log.txt"
    log.touch()
    future = time.time() + 86400
    os.utime(log, (future, future))
    path = app / CONFIG
    cfg = json.loads(path.read_text("utf-8"))
    cfg.update(ets2_game_dir=str(base / "game"), ets2_docs_dir=str(base / "docs"),
               first_run_completed=True, always_on_top=False, map_compat_mode=True,
               recording_enabled=False, voice_enabled=False, lead_time_sec=6.5,
               greenwave_voice_enabled=False, highway_exit_voice_enabled=False,
               road_limit_voice_enabled=False, active_voice_pack="lab_voice")
    path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    voice = app / PACK
    (voice / "processed").mkdir(parents=True)
    shutil.copyfile(app / "assets/audio/green_soon_zh.wav", voice / "processed/ready.wav")
    manifest = {"name": "实验语音", "builtin": False,
                "clips": {"ready": {"rel_processed": "processed/ready.wav", "custom": True}}}
    (voice / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (app / "notes").mkdir()
    (app / USER_FILES[-1]).write_text("RHODES update test 2027", encoding="utf-8")
    (app / CACHE).write_bytes(b"obsolete index marker")


def snapshot(app):
    return [release.compute_sha256(app / rel) for rel in USER_FILES]


def files_below(folder):
    for path in folder.iterdir():
        require(not path.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT, "拒绝重解析点")
        if path.is_dir():
            yield from files_below(path)
        else:
            yield path


def migrate(app, staged, original):
    preflight(app)
    kernel = ct.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.restype = ct.c_void_p
    # Open with no sharing after the GUI exited. No writes to the source files.
    for path in files_below(app):
        handle = kernel.CreateFileW(str(path), 0x80000000, 0, None, 3, 0, None)
        if handle == ct.c_void_p(-1).value:
            raise CheckFailed(f"文件占用或不可读 WinError={ct.get_last_error()}")
        kernel.CloseHandle(ct.c_void_p(handle))
        rel = path.relative_to(app).as_posix()
        if rel != CONFIG and rel.casefold() in original:
            continue
        if re.fullmatch(r"data/(map_index_v2\.sqlite.*|dlc_scan_cache\.json|verified_timings.*\.json)", rel):
            continue
        target = staged / rel
        # Unknown files that collide with new resources stay in the complete backup.
        if target.exists() and rel != CONFIG:
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
    require(not (staged / CACHE).exists() and snapshot(staged) == snapshot(app), "迁移核对失败")
