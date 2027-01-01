"""External updater & test entry. Every scenario starts in a new directory."""
import argparse
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import gitee
from gitee import CheckFailed, Pending
from portable import (CACHE, EXE, USER_FILES, migrate, preflight, reference, require,
                      seed, snapshot, unpack, verify_installed)
from windows import gui, read_report, selfcheck

LAB = Path("D:/RHODES_UpdateLab")
OLD = "v1.3.3-beta"
LATEST_FIXTURE = "v1.4.0-beta"


def check(app, local, ceiling=None, action="stage"):
    selected = gitee.choose(local, gitee.listing("releases"), gitee.listing("tags"), ceiling)
    if not selected:
        return None
    tag = selected[0]
    if action == "report":
        print("复查发现更新，仅报告，不继续安装")
        return tag
    archive = gitee.download(selected, app.parent / ("download-" + tag))
    dest = app.parent / action
    unpack(archive, tag, dest)
    print("下载验证完成", tag)
    return tag


def recheck(app, chain):
    # Use the report from a new execution of the installed binary, not the version
    # selected for installation. This subprocess only reads the installation.
    tag = read_report(app.parent / "fresh.txt")
    verify_installed(app, tag)
    require(f"RHODES NAV {tag} " in (app / "README_使用说明.txt").read_text("utf-8")[:200],
            "重查版本冲突")
    if chain:
        require(check(app, tag, action="verified-only"), "当前没有下一版")
        print("下一版已下载核验，停在安装前")
    else:
        check(app, tag, action="report")


def prepare(folder, starting_tag):
    preflight(folder)
    app = folder / "app"
    original = unpack(reference(starting_tag), starting_tag, app)
    seed(app)
    old = selfcheck(app, "before")
    require(old == starting_tag, "起点版本冲突")
    before = snapshot(app)
    print("before", before)
    return app, old, original, before


def switch(app, old, target, before, fault=None):
    folder = app.parent
    backup = folder / "backup"
    app.rename(backup)
    try:
        (folder / "stage").rename(app)
        if fault == "start":
            (app / EXE).rename(app / "disabled.exe")
        if fault == "health":
            (app / USER_FILES[2]).rename(folder / "missing.wav")
        require(selfcheck(app, "after") == target, "升级后版本冲突")
        with gui(app, target):
            pass
        require(snapshot(app) == before and not (app / CACHE).exists(), "用户数据或索引异常")
        print("after", snapshot(app))
    except BaseException:
        if app.exists():
            app.rename(folder / "failed")
        backup.rename(app)
        print("已恢复旧目录，复验")
        verify_old(app, old, before)
        raise


def verify_old(app, old, before):
    require(selfcheck(app, "restored") == old, "恢复版本冲突")
    with gui(app, old):
        pass
    require(snapshot(app) == before and (app / CACHE).read_bytes() == b"obsolete index marker",
            "旧数据未完整恢复")
    print("restored", snapshot(app))


def upgrade(folder, chain):
    app, old, original, before = prepare(folder, "v1.3.2-beta" if chain else OLD)
    with gui(app, old):
        target = check(app, old, OLD if chain else None)
    if target is None:
        return
    migrate(app, folder / "stage", original)
    switch(app, old, target, before)
    require(selfcheck(app, "fresh") == target, "复查前自检失败")
    command = [sys.executable, "-I", "-B", "-X", "utf8", "-u", HERE / "run.py",
               "next" if chain else "recheck"]
    subprocess.run(command, cwd=app, check=True)
    require(snapshot(app) == before and (folder / "verified-only").exists() == chain,
            "复查状态异常")


def fault_case(folder, fault):
    app, old, original, before = prepare(folder, OLD)
    stage = folder / "stage"
    unpack(reference(LATEST_FIXTURE), LATEST_FIXTURE, stage)
    if fault == "lock":
        with (app / EXE).open("rb"):
            try:
                migrate(app, stage, original)
            except CheckFailed as exc:
                require("WinError=32" in str(exc), str(exc))
                print("正确阻止覆盖", exc)
            else:
                raise AssertionError("未检测到占用")
        verify_old(app, old, before)
        return
    migrate(app, stage, original)
    try:
        switch(app, old, LATEST_FIXTURE, before, fault)
    except FileNotFoundError as exc:
        require(fault == "start" and exc.winerror == 2, "非预期启动失败")
    except CheckFailed as exc:
        require(fault == "health" and "自检缺少 实验语音" in str(exc), str(exc))
    else:
        raise AssertionError("未触发回滚")
    require((folder / "failed").is_dir() and (folder / "restored.txt").exists(), "缺少恢复证据")
    print("rollback OK", fault)


def main():
    parser = argparse.ArgumentParser(description="仅在独立目录运行实测。online/chain/recheck/next 主动访问 Gitee")
    parser.add_argument("mode", choices=["online", "chain", "lock", "start", "health", "recheck", "next"])
    mode = parser.parse_args().mode
    if mode in ("recheck", "next"):
        app = Path.cwd()
        require(app.name == "app" and app.parent.parent == LAB, "请从隔离安装目录启动")
        recheck(app, mode == "next")
        return
    LAB.mkdir(exist_ok=True)
    require(LAB.resolve() == LAB, "隔离目录不可重定向")
    folder = Path(tempfile.mkdtemp(prefix=mode + "-", dir=LAB))
    print(folder)
    if mode in ("online", "chain"):
        upgrade(folder, mode == "chain")
    else:
        fault_case(folder, mode)


if __name__ == "__main__":
    try:
        main()
    except Pending as exc:
        sys.exit(f"发现新版但附件未就绪，请稍后重试。{exc}")
    except CheckFailed as exc:
        sys.exit(f"检查失败，保留当前版本，请稍后重试。{exc}")
