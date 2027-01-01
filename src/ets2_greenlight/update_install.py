"""Out-of-tree updater. Only fixed sibling paths derived from a local transaction are used."""
from __future__ import annotations

from contextlib import ExitStack
import ctypes as ct
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import uuid

from .config import PROJECT_ROOT
from .update_package import (
    CONFIG, HELPER, MAIN, extract, layout, migrate, plain, read, safe_part, space, walk,
)
from .update_release import TAG, UpdateError, digest, encode, require, verify_files, version
from .win_shm import SingleInstanceGuard

PREFIX = "RHODES-更新恢复-"
STATE = "transaction.json"


def save(path, data):
    temporary = path.with_name(uuid.uuid4().hex + ".tmp")
    with temporary.open("xb") as out:
        out.write(encode(data))
        out.flush()
        os.fsync(out.fileno())
    os.replace(temporary, path)


def checkpoint(work, state, phase):
    state["phase"] = phase
    save(work / STATE, state)


def validate_root(app):
    require(app.is_absolute() and app.parent != app and app.resolve() == app
            and not str(app).startswith("\\") and safe_part(app.name)
            and not app.name.startswith(PREFIX), "安装目录不明确或经过链接")
    for var in ("SYSTEMROOT", "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMDATA", "USERPROFILE"):
        if os.environ.get(var):
            protected = Path(os.environ[var]).resolve()
            require(not protected.is_relative_to(app), "禁止替换系统或用户根目录")
            if var != "USERPROFILE":
                require(not app.is_relative_to(protected), "请将便携版移出系统目录")
    require(app not in (Path.home() / part for part in ("Desktop", "Documents", "Downloads"))
            and app.name.lower() not in ("plugins", "mod", "profiles", "steam_profiles"),
            "请将便携版放入独立目录")
    if app.exists():
        plain(app)
        require(not any((app / item).exists() for item in
                        ("base_map.scs", "game.log.txt", "bin/win_x64/eurotrucks2.exe", ".git")),
                "请使用独立便携目录")


def identify(work):
    require(re.fullmatch(PREFIX + "[0-9a-f]{32}", work.name) and work.resolve() == work,
            "恢复入口必须从原事务目录运行")
    plain(work)
    plain(work / STATE)
    state = read(work / STATE)
    require(PREFIX + state["id"] == work.name and safe_part(state["name"])
            and state["old"] == TAG and version(state["target"]) > version(TAG),
            "事务版本或标识无效")
    app = work.parent / state["name"]
    validate_root(app)
    for item in ("backup", "stage", "failed"):
        if os.path.lexists(work / item):
            plain(work / item)
    return app, state


def spawn(path, *args):
    env = os.environ.copy()
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    return subprocess.Popen([str(path), *args], cwd=path.parent, env=env)


def prepare(client, offer, voice):
    app = PROJECT_ROOT
    require(getattr(sys, "frozen", False) and Path(sys.executable) == app / MAIN,
            "请使用完整便携版执行安装")
    validate_root(app)
    files = layout(app, TAG, full=True)
    space(app.parent)
    txid = uuid.uuid4().hex
    work = app.parent / (PREFIX + txid)
    work.mkdir()
    try:
        client.download(offer, work)
        for source in walk(app / "_internal"):
            client.guard()
            rel = source.relative_to(app)
            if rel.as_posix() not in files:
                continue
            dest = work / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, dest)
        shutil.copyfile(app / HELPER, work / HELPER)
        client.guard()
        state = dict(id=txid, name=app.name, old=TAG, target=offer.tag,
                     original_id=app.stat().st_ino, parent=os.getpid(), voice=voice)
        checkpoint(work, state, "prepared")
        return work
    except Exception:
        # New, private directory only. No installation or backup exists here yet.
        if work.resolve() == work and not (work / STATE).exists():
            shutil.rmtree(work, ignore_errors=True)
        raise


def handoff(work, cancel):
    child = spawn(work / HELPER, "--install", str(os.getpid()), work.name)
    deadline = time.monotonic() + 25
    while time.monotonic() < deadline:
        if cancel.is_set():
            save(work / "cancel", True)
            raise UpdateError("已取消")
        if child.poll() is not None:
            if (work / "error.json").exists():
                raise UpdateError(read(work / "error.json")["reason"])
            raise UpdateError(f"更新助手提前退出 ({child.returncode})")
        if (work / "waiting").exists() and read(work / "waiting") == child.pid:
            return
        time.sleep(0.1)
    save(work / "cancel", True)
    raise UpdateError("启动更新助手超时")


def image(handle):
    buf = ct.create_unicode_buffer(32768)
    length = ct.c_ulong(len(buf))
    ok = ct.windll.kernel32.QueryFullProcessImageNameW(ct.c_void_p(handle), 0, buf, ct.byref(length))
    require(ok, "无法核对进程身份")
    return Path(buf.value)


def wait_for_app(work, app, state, args):
    pid = state["parent"]
    require(args == ["--install", str(pid), work.name] and os.getppid() == pid
            and state["phase"] == "prepared", "更新交接参数异常")
    kernel = ct.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = ct.c_void_p
    handle = kernel.OpenProcess(0x101000, False, pid)
    require(handle, "原程序已退出")
    try:
        require(image(handle) == app / MAIN, "主进程身份不符")
        require(digest(app / HELPER) == digest(work / HELPER), "助手身份不符")
        save(work / "waiting", os.getpid())
        for _ in range(450):
            if (work / "cancel").exists():
                return False
            if kernel.WaitForSingleObject(ct.c_void_p(handle), 200) == 0:
                code = ct.c_ulong()
                require(kernel.GetExitCodeProcess(ct.c_void_p(handle), ct.byref(code))
                        and code.value == 0 and (work / "approved").exists(), "主程序未正常交接")
                return True
        raise UpdateError("等待主程序退出超时，请重试")
    finally:
        kernel.CloseHandle(ct.c_void_p(handle))


def voice_identity(engine):
    pack = engine.voice_manager.get_pack()
    require(pack and pack.pack_id == engine.cfg.active_voice_pack, "当前语音包不可用")
    if pack.pack_id == "builtin_default":
        require(len(pack.clips) >= 51, "默认语音不完整")
        return "builtin_default"
    return hashlib.sha256(encode([pack.pack_id, sorted(pack.clips)])).hexdigest()


def report_ready(window, token):
    """Called by Tk only after the new main loop has rendered and sampled."""
    require(re.fullmatch("[0-9a-f]{32}", token), "无效事务")
    work = PROJECT_ROOT.parent / (PREFIX + token)
    plain(work)
    state = read(work / STATE)
    require(state["id"] == token and state["name"] == PROJECT_ROOT.name
            and TAG in (state["target"], state["old"]), "健康检查目标错误")
    try:
        layout(PROJECT_ROOT, TAG)
        result = dict(version=TAG, pid=os.getpid(), config=digest(PROJECT_ROOT / CONFIG),
                      voice=voice_identity(window.engine), resources=True,
                      gui=bool(window.root.winfo_exists() and window.engine.latest_frame is not None))
    except Exception:
        result = dict(pid=os.getpid(), gui=False)
    save(work / f"ready-{os.getpid()}.json", result)

    def finish():
        if (work / "close-{}".format(os.getpid())).exists():
            window._on_close()
        elif (work / "result.json").exists():
            window.updates.notice(read(work / "result.json")["message"])
        elif time.monotonic() < deadline:
            window.root.after(250, finish)

    deadline = time.monotonic() + 100
    finish()


def restart(app, work, state, tag):
    expected_config = digest(app / CONFIG)
    child = spawn(app / MAIN, "--update-health", state["id"])
    reply = work / f"ready-{child.pid}.json"
    try:
        require(image(child._handle) == app / MAIN, "新版进程路径错误")
        deadline = time.monotonic() + 60
        while child.poll() is None and time.monotonic() < deadline:
            if reply.is_file():
                result = read(reply)
                require(result == dict(version=tag, pid=child.pid, config=expected_config,
                                       voice=state["voice"], resources=True, gui=True),
                        "程序自检未通过，请检查配置和语音")
                require(child.poll() is None, "程序提前退出")
                return
            time.sleep(0.2)
        raise UpdateError("程序启动失败或自检超时")
    except Exception:
        if child.poll() is None:
            save(work / f"close-{child.pid}", True)
            try:
                child.wait(10)
            except subprocess.TimeoutExpired:
                raise UpdateError("请退出未响应的助手，再运行外部恢复入口") from None
        raise


def describe(exc):
    if isinstance(exc, UpdateError):
        return str(exc)
    if isinstance(exc, PermissionError):
        return "文件占用或目录不可写"
    if isinstance(exc, FileNotFoundError):
        return "缺少程序或资源"
    return "文件操作或启动失败"


def finish(work, state, status, message):
    checkpoint(work, state, status)
    save(work / "result.json", dict(status=status, message=message))


def recover(app, work, state, reason):
    backup = work / "backup"
    if state["phase"] in ("healthy", "restored"):
        return
    require(state["phase"] in ("prepared", "extracting", "before_backup", "before_activate",
                               "checking_new", "isolating", "restoring", "checking_old"),
            "无法确认恢复阶段")
    if backup.exists():
        require(backup.stat().st_ino == state["original_id"], "备份身份不符")
        layout(backup, state["old"])
        if app.exists():
            require(app.stat().st_ino == state["new_id"], "安装位置已被其他目录使用")
            checkpoint(work, state, "isolating")
            app.rename(work / "failed")
        checkpoint(work, state, "restoring")
        backup.rename(app)
    require(app.stat().st_ino == state["original_id"], "无法确认原安装目录")
    layout(app, state["old"])
    checkpoint(work, state, "checking_old")
    restart(app, work, state, state["old"])
    finish(work, state, "restored", f"安装失败，已恢复旧版。{reason}")


def install(app, work, state):
    require(app.stat().st_ino == state["original_id"], "安装目录已发生变化")
    old = layout(app, TAG)
    target = state["target"]
    space(work)
    archive = verify_files(work, target)
    stage = work / "stage"
    checkpoint(work, state, "extracting")
    extract(archive, target, stage)
    state["conflicts"] = migrate(app, stage, old)
    state["new_id"] = stage.stat().st_ino
    checkpoint(work, state, "before_backup")
    app.rename(work / "backup")
    checkpoint(work, state, "before_activate")
    stage.rename(app)
    checkpoint(work, state, "checking_new")
    restart(app, work, state, target)
    message = f"已更新至 {target}。旧版保存在 {work.name} 的 backup 目录。"
    if state["conflicts"]:
        message += f" 有 {state['conflicts']} 个冲突文件留在备份。"
    finish(work, state, "healthy", message)


def helper(args):
    work = Path(sys.executable).parent
    try:
        app, state = identify(work)
        key = hashlib.sha256(str(app).casefold().encode()).hexdigest()
        with ExitStack() as stack:
            lock = SingleInstanceGuard("Local\\RHODES_UPDATE_" + key)
            stack.callback(lock.release)
            if not lock.acquire():
                raise UpdateError("另一个更新或恢复任务正在运行")
            if not args:
                recover(app, work, state, "上次安装中断")
            elif wait_for_app(work, app, state, args):
                try:
                    install(app, work, state)
                except Exception as exc:
                    recover(app, work, state, describe(exc))
        return 0
    except Exception as exc:
        if args and (work / STATE).exists():
            save(work / "error.json", dict(reason=describe(exc), error=type(exc).__name__))
        if not args or (work / "approved").exists():
            ct.windll.user32.MessageBoxW(None, describe(exc) + "。请关闭程序后在原恢复目录重试。",
                                         "RHODES NAV 更新恢复", 0x10)
        return 1
