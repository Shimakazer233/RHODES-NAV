"""Run a verified portable copy, including its actual Tk window, in the lab."""
import ctypes as ct
from ctypes import wintypes as wt
import os
import re
import subprocess
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from portable import EXE, CONFIG, require

kernel = ct.WinDLL("kernel32", use_last_error=True)
user = ct.WinDLL("user32", use_last_error=True)
enum_callback = ct.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)


def environment(base):
    env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "COMSPEC") if k in os.environ}
    env.update(USERPROFILE=str(base / "profile"), HOME=str(base / "profile"),
               HOMEDRIVE=base.drive, HOMEPATH=str(base / "profile")[2:],
               APPDATA=str(base / "roaming"), LOCALAPPDATA=str(base / "local"),
               TEMP=str(base / "temp"), TMP=str(base / "temp"),
               PATH=os.environ["SYSTEMROOT"] + r"\System32")
    return env


@contextmanager
def launch(app, mode, *args):
    exe = app / EXE
    cmd = [exe, "--mode", mode, "--config", app / CONFIG, *args]
    process = subprocess.Popen(cmd, cwd=app, env=environment(app.parent))
    try:
        name = ct.create_unicode_buffer(32768)
        length = wt.DWORD(len(name))
        ok = kernel.QueryFullProcessImageNameW(wt.HANDLE(process._handle), 0, name, ct.byref(length))
        require(ok and Path(name.value).samefile(exe), "启动路径不符")
        print(f"pid={process.pid} {app.name}/{exe.name} {mode} image OK")
        yield process
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(10)


def read_log(app):
    path = app / "logs/app.log"
    return path.read_text("utf-8") if path.is_file() else ""


def read_report(report):
    data = report.read_text("utf-8")
    match = re.search(r"RHODES NAV .*? (v[\d.]+(?:-beta)?) 自检", data)
    require(match, "自检没有版本")
    for token in ("64-bit=True, frozen=True", "配置校验: 通过 (lead=6.5s", "map_compat_mode=True",
                  "本地地图索引: 已隔离", "档案数: 2", "实验语音 (lab_voice) | 片段=1",
                  "[OK] ets2la_plugin.dll", "[OK] scs-telemetry.dll", "=== 自检完成 ==="):
        require(token in data, f"自检缺少 {token}")
    return match[1]


def selfcheck(app, label):
    start = len(read_log(app))
    report = app.parent / (label + ".txt")
    require(not report.exists(), "自检报告冲突")
    with launch(app, "selfcheck", "--report-file", report) as child:
        require(child.wait(30) == 0, "自检进程失败")
    tag = read_report(report)
    require(f"RHODES NAV {tag} startup (mode=selfcheck, frozen=True" in read_log(app)[start:],
            "缺少本次自检启动日志")
    print(tag, "selfcheck OK, isolated SDK, lead=6.5, lab_voice=1, DLL=2")
    return tag


def find_window(pid, tag):
    result = []

    @enum_callback
    def inspect(hwnd, _):
        owner = wt.DWORD()
        user.GetWindowThreadProcessId(wt.HWND(hwnd), ct.byref(owner))
        if owner.value == pid and user.IsWindowVisible(wt.HWND(hwnd)):
            title = ct.create_unicode_buffer(256)
            user.GetWindowTextW(wt.HWND(hwnd), title, len(title))
            if title.value.startswith(f"RHODES NAV {tag} //"):
                result.append(hwnd)
        return True

    user.EnumWindows(inspect, 0)
    return result[0] if result else None


@contextmanager
def gui(app, tag):
    start = len(read_log(app))
    with launch(app, "ui", "--mutex-name", "Local\\RhodesLab_" + uuid.uuid4().hex) as child:
        deadline = time.monotonic() + 25
        while child.poll() is None and time.monotonic() < deadline:
            if find_window(child.pid, tag):
                break
            time.sleep(0.1)
        time.sleep(0.8)
        require(child.poll() is None and find_window(child.pid, tag), "窗口未就绪")
        require(f"RHODES NAV {tag} startup (mode=ui, frozen=True" in read_log(app)[start:],
                "缺少本次界面启动日志")
        print(tag, "GUI title and startup log OK")
        try:
            yield
        finally:
            hwnd = find_window(child.pid, tag)
            require(child.poll() is None and hwnd, "测试窗口意外退出")
            require(user.PostMessageW(wt.HWND(hwnd), 0x10, 0, 0), "WM_CLOSE 失败")
            require(child.wait(20) == 0, "界面退出失败")
            print(f"pid={child.pid} normal exit")
