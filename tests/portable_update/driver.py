"""Injected only into disposable acceptance builds, never imported by production."""
import io
import json
import os
from pathlib import Path
import time

from ets2_greenlight import update_client, update_install
from ets2_greenlight.update_release import TAG, asset_names

SCENARIO = os.environ["RN_CASE"]
BASE = Path(os.environ["RN_CASE_DIR"])
FEED = Path(os.environ["RN_FEED"])
TARGET = "v1.5.0-beta.2"


def record(event):
    with (BASE / "events.txt").open("a", encoding="utf-8") as log:
        print(TAG, os.getpid(), event, file=log)


class MockConnection:
    def __init__(self, host, timeout):
        assert host == "gitee.com"
        self.status = 200

    def request(self, method, path, headers):
        assert method == "GET" and set(headers) == {"User-Agent"}
        record("GET " + path)
        if SCENARIO == "network":
            time.sleep(0.7)
            raise TimeoutError
        if "/releases?" in path:
            assets = [dict(name=name, browser_download_url=update_client.DOWNLOAD + TARGET + "/" + name)
                      for name in asset_names(TARGET)]
            body = json.dumps([dict(tag_name=TARGET, body="隔离验收 <b>纯文本</b>",
                                    assets=assets, prerelease=False)]).encode()
        elif "/tags?" in path:
            body = json.dumps([dict(name=TARGET)]).encode()
        else:
            body = (FEED / path.split("/")[-1]).read_bytes()
        self.data = io.BytesIO(body)
        self.size = len(body)

    def getresponse(self):
        return self

    def getheader(self, key, default=None):
        return {"Content-Type": "application/json", "Content-Length": str(self.size)}.get(key, default)

    def read(self, size):
        if self.size > 1024 * 1024 and SCENARIO == "cancel":
            time.sleep(0.02)
        return self.data.read(size)

    def close(self):
        pass


original_checkpoint = update_install.checkpoint


def checkpoint(work, state, phase):
    original_checkpoint(work, state, phase)
    record(phase)
    if SCENARIO == phase:
        os._exit(72)
    if phase == "checking_new":
        app = BASE / state["name"]
        if SCENARIO == "startfail":
            (app / "RHODES_NAV.exe").rename(app / "disabled.exe")
        if SCENARIO == "degrade":
            (app / "data/voice_packs/lab/processed/ready.wav").rename(BASE / "missing.wav")


update_install.checkpoint = checkpoint
update_client.http.client.HTTPSConnection = MockConnection


def exercise(win, health):
    ui = win.updates
    root = win.root
    record("window " + str(bool(health)))
    start = time.monotonic()
    frames = set()

    def finish(result):
        record(result)
        (BASE / "done").write_text(result, encoding="utf-8")
        win._on_close()

    def watch():
        frames.add(id(win.engine.latest_frame))
        if time.monotonic() - start > 70:
            finish("TIMEOUT " + (ui.status.get() if ui.panel else ui.message))
            return
        if ui.busy:
            if SCENARIO == "cancel" and ui.panel and ui.progress["value"] > 0:
                ui.later.invoke()
            root.after(50, watch)
            return
        if SCENARIO == "cancel" and not ui.panel:
            finish("cancelled")
            return
        if not ui.panel:
            finish("panel missing")
            return
        status = ui.status.get()
        record(status)
        if SCENARIO == "network":
            finish("offline-live" if len(frames) >= 3 and "失败" in status else "sampling failed")
        elif TAG == TARGET:
            finish(status)
        elif ui.offer:
            ui.install_button.invoke()
            ui.install_button.invoke()
            root.after(100, watch if SCENARIO == "cancel" else detect_failure)
        else:
            finish("check failed " + status)

    def detect_failure():
        if not ui.busy:
            finish("install failed " + ui.status.get())
            return
        root.after(100, detect_failure)

    def begin():
        if health:
            work = BASE / ("RHODES-更新恢复-" + health)
            if not (work / "result.json").exists():
                root.after(100, begin)
                return
            if TAG != TARGET:
                finish("restored")
                return
        if SCENARIO == "offline":
            finish("offline")
            return
        win._update_btn.invoke()
        if ui.panel and not ui.busy:
            ui.retry.invoke()
        root.after(60, watch)

    root.after(1800, begin)
