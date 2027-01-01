"""Local, disposable end-to-end builds. Requires an interactive Windows desktop."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import uuid
import zipfile

ROOT = Path(__file__).resolve().parents[2]
OLD = "v1.5.0-beta.1"
NEW = "v1.5.0-beta.2"


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def sources(dest):
    dest.mkdir(parents=True)
    for name in ("src", "scripts", "voice_pack_template", "tests"):
        shutil.copytree(ROOT / name, dest / name, ignore=shutil.ignore_patterns("__pycache__"))
    for name in ("LICENSE", "config/config.example.json", "docs/THIRD_PARTY_LICENSES.md",
                 "samples/synthetic_ab_demo.jsonl", "tools/plugin_manager.py"):
        (dest / name).parent.mkdir(exist_ok=True)
        shutil.copyfile(ROOT / name, dest / name)
    reference = ROOT / "dist/candidate-20270101-e1c00408/RHODES_NAV_v1.4.0-beta_win64.zip"
    assert sha(reference) == "e1c00408f4a3fa30517525ac10bae653e4a0599333c6491fbc957056f234ff9e"
    with zipfile.ZipFile(reference) as z:
        for entry in z.namelist():
            rel = entry.split("/", 1)[1]
            if rel.startswith(("vendor/", "data/voice_packs/builtin_default/", "assets/audio/")):
                target = dest / rel
                target.parent.mkdir(exist_ok=True, parents=True)
                target.write_bytes(z.read(entry))


def replace(path, old, new):
    content = path.read_text("utf-8")
    assert content.count(old) == 1, old
    path.write_text(content.replace(old, new), encoding="utf-8")


def build(dest):
    with (dest / "build.log").open("wb") as log:
        subprocess.run([sys.executable, "-B", "-X", "utf8", "scripts/build_portable_release.py"],
                       cwd=dest, stdout=log, stderr=subprocess.STDOUT, check=True)


def pair(base):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    key = Ed25519PrivateKey.generate()
    public = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
    for branch, tag in (("A", OLD), ("B", NEW)):
        dest = base / branch
        sources(dest)
        src = dest / "src/ets2_greenlight"
        replace(src / "__init__.py", '"1.5.0-beta"', '"' + tag[1:] + '"')
        (src / "update_keys.py").write_text(
            f'SIGNING_KEY_ID = "isolated"\nTRUSTED_KEYS = {{"isolated": "{public}"}}\n', encoding="utf-8"
        )
        shutil.copyfile(Path(__file__).with_name("driver.py"), src / "lab_driver.py")
        replace(dest / "scripts/rhodes_nav_entry.py", "    multiprocessing.freeze_support()",
                "    multiprocessing.freeze_support()\n    from ets2_greenlight import lab_driver")
        replace(src / "cli.py", "        win.run()",
                "        from .lab_driver import exercise\n        exercise(win, health)\n        win.run()")
        build(dest)
        print("built", branch, flush=True)
    sys.path.insert(0, str(base / "B/scripts"))
    import sign_release
    sign_release.sign(base / "B/dist", key)
    sign_release.verify(base / "B/dist", NEW)
    print("B signature verified")


def wait_for(predicate, seconds=95):
    end = time.monotonic() + seconds
    while not predicate():
        if time.monotonic() > end:
            raise TimeoutError()
        time.sleep(0.2)


def scenario(base, name):
    folder = base / (name + "-" + uuid.uuid4().hex[:6])
    app = folder / "我的 RHODES 便携版"
    print(folder, flush=True)
    shutil.copytree(base / "A/dist" / f"RHODES_NAV_{OLD}_win64", app)
    for child in ("game", "docs", "temp", "home", "local", "roaming"):
        (folder / child).mkdir()
    cfg_file = app / "config/default_config.json"
    cfg = json.loads(cfg_file.read_bytes())
    cfg.update(ets2_game_dir=str(folder / "game"), ets2_docs_dir=str(folder / "docs"),
               first_run_completed=True, always_on_top=False, map_compat_mode=True,
               map_runtime_mode="pure_sdk", lead_time_sec=6.5, voice_enabled=False,
               greenwave_voice_enabled=False, recording_enabled=False, active_voice_pack="lab")
    cfg_file.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    wav = app / "data/voice_packs/lab/processed/ready.wav"
    wav.parent.mkdir(parents=True)
    shutil.copyfile(app / "assets/audio/green_soon_zh.wav", wav)
    (wav.parent.parent / "manifest.json").write_text(json.dumps(
        dict(name="LAB", clips={"ready": dict(rel_processed="processed/ready.wav")})), encoding="utf-8")
    note = app / "个人.txt"
    note.write_text("private", encoding="utf-8")
    (app / "extra.dll").write_bytes(b"obsolete")
    saved = sha(wav), sha(note)
    old_helper = sha(app / "RHODES_Updater.exe")
    env = {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR", "COMSPEC")}
    env.update(RN_CASE=name, RN_CASE_DIR=str(folder), RN_FEED=str(base / "B/dist"),
               USERPROFILE=str(folder / "home"), HOME=str(folder / "home"),
               TMP=str(folder / "temp"), TEMP=str(folder / "temp"),
               LOCALAPPDATA=str(folder / "local"), APPDATA=str(folder / "roaming"),
               PATH=os.environ["SYSTEMROOT"] + r"\System32")
    exe = app / "RHODES_NAV.exe"
    shell = Path(env["SYSTEMROOT"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    shortcut = folder / "before.lnk"
    if name == "success":
        env["RN_SHORTCUT"] = str(shortcut)
        env["RN_TARGET"] = str(exe)
        subprocess.run([shell, "-NoProfile", "-Command",
                        "$s=(New-Object -ComObject WScript.Shell).CreateShortcut($env:RN_SHORTCUT)\n"
                        "$s.TargetPath=$env:RN_TARGET\n$s.Save()"], env=env, check=True)
        link_digest = sha(shortcut)
    locked = note.open("rb") if name == "lock" else None
    try:
        child = subprocess.Popen([exe], cwd=app, env=env)
        assert child.wait(95) == 0
        if name in ("before_backup", "before_activate", "checking_new"):
            work = next(folder.glob("RHODES-更新恢复-*"))
            wait_for(lambda: name in (folder / "events.txt").read_text("utf-8"))
            time.sleep(0.8)
            recovery = subprocess.Popen([work / "RHODES_Updater.exe"], cwd=work, env=env)
            assert recovery.wait(80) == 0
        wait_for(lambda: (folder / "done").exists())
    finally:
        if locked:
            locked.close()
    result = (folder / "done").read_text("utf-8")
    events = (folder / "events.txt").read_text("utf-8")
    print(events, flush=True)
    assert (sha(wav), sha(note)) == saved
    settings = json.loads(cfg_file.read_bytes())
    assert settings["lead_time_sec"] == 6.5 and settings["active_voice_pack"] == "lab"
    assert not list(folder.rglob("*.part"))
    if name == "success":
        assert result == "已是最新" and events.count("_win64.zip\n") == 1
        assert sha(app / "RHODES_Updater.exe") != old_helper
        assert sha(app / "RHODES_Updater.exe") == sha(exe)
        assert not (app / "extra.dll").exists()
        assert next(folder.glob("RHODES-更新恢复-*/backup/extra.dll")).exists()
        assert sha(shortcut) == link_digest
        time.sleep(1)
        (folder / "done").rename(folder / "first-result")
        subprocess.run([shell, "-NoProfile", "-Command",
                        "$sh=New-Object -ComObject WScript.Shell\n"
                        "exit $sh.Run($env:RN_SHORTCUT,1,$true)"], env=env, check=True, timeout=45)
        assert (folder / "done").read_text("utf-8") == "已是最新"
        assert (folder / "events.txt").read_text("utf-8").count("_win64.zip\n") == 1
        print("original shortcut reopened new GUI")
    else:
        expected = {"network": "offline-live", "cancel": "cancelled", "offline": "offline"}
        assert result == expected.get(name, "restored"), result
        assert sha(app / "RHODES_Updater.exe") == old_helper
        if name == "offline":
            assert "GET " not in events
    print("PASS", name, flush=True)
    time.sleep(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("base", type=Path)
    parser.add_argument("steps", nargs="+")
    args = parser.parse_args()
    for step in args.steps:
        if step == "pair":
            pair(args.base)
        elif step == "candidate":
            sources(args.base / "candidate")
            build(args.base / "candidate")
        elif step == "sources":
            sources(args.base / "regression")
        else:
            scenario(args.base, step)
