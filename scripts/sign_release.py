"""Offline Ed25519 signing for final, immutable RHODES NAV portable ZIPs."""
from __future__ import annotations

import argparse
import getpass
import hashlib
import os
import json
from pathlib import Path
import sys
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "src"))
from ets2_greenlight import update_release as release


def public_hex(key):
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    return key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()


def write_backup(path, key):
    from cryptography.hazmat.primitives.serialization import (
        BestAvailableEncryption, Encoding, PrivateFormat, load_pem_private_key,
    )
    if not sys.stdin.isatty():
        raise ValueError("请在交互终端中输入备份口令")
    password = getpass.getpass("New key passphrase: ")
    if len(password) < 16 or password != getpass.getpass("Confirm passphrase: "):
        raise ValueError("口令需至少 16 个字符且两次输入一致")
    encrypted = key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, BestAvailableEncryption(password.encode()))
    with path.open("xb") as out:
        out.write(encrypted)
        out.flush()
        os.fsync(out.fileno())
    restored = load_pem_private_key(path.read_bytes(), password=password.encode())
    release.require(public_hex(restored) == public_hex(key), "备份回读失败")


def read_backup(path):
    from cryptography.hazmat.primitives.serialization import load_pem_private_key
    if not sys.stdin.isatty():
        raise ValueError("请在交互终端中输入备份口令")
    return load_pem_private_key(path.read_bytes(), password=getpass.getpass("Passphrase: ").encode())


def check_identity(key):
    public = public_hex(key)
    release.require(release.TRUSTED_KEYS.get(release.SIGNING_KEY_ID) == public, "私钥与当前正式公钥不匹配")


def check_build(archive, tag):
    with zipfile.ZipFile(archive) as package:
        info = json.loads(package.read(archive.stem + "/release-files.json"))
        release.require(info["project"] == "RHODES-NAV" and info["version"] == tag,
                        "ZIP 内部版本或项目不匹配")
        key_id = info["signing_key"]
        release.require(key_id in release.TRUSTED_KEYS and info["trusted_keys"].get(key_id)
                        == release.TRUSTED_KEYS[key_id], "该构建未内置可信公钥")
        return key_id


def verify(folder, tag):
    archive = release.verify_files(folder, tag)
    key_id = check_build(archive, tag)
    info = json.loads(archive.with_suffix(".zip.manifest.json").read_bytes())
    release.require(info["key_id"] == key_id, "构建与签名密钥标识不符")


def sign(folder, key):
    tag = release.TAG
    archive = folder / release.filename(tag)
    key_id = check_build(archive, tag)
    release.require(key_id == release.SIGNING_KEY_ID and release.TRUSTED_KEYS[key_id] == public_hex(key),
                    "密钥未获本构建授权")
    with zipfile.ZipFile(archive) as package:
        from ets2_greenlight.update_package import FILES, REQUIRED, inventory
        members = inventory(package, archive.stem)
        info = json.loads(package.read(archive.stem + "/" + FILES))
        expected = info["files"]
        release.require(info["trusted_keys"] == release.TRUSTED_KEYS, "构建的信任集合有误")
        release.require(all(name in expected for name in REQUIRED) and
                        set(expected) | {FILES} == {name for name, _ in members}, "构建清单不完整")
        for name, item in members:
            if name != FILES:
                release.require(hashlib.sha256(package.read(item)).hexdigest() == expected[name],
                                "压缩包内容与文件清单不一致")
    sha = release.digest(archive)
    data = release.manifest(tag, key_id, archive.stat().st_size, sha)
    release.verify_checksum(archive.with_suffix(".zip.sha256").read_bytes(), data)
    raw = release.encode(data)
    signature = key.sign(raw)
    release.verify_manifest(raw, signature, tag)
    outputs = {archive.with_suffix(".zip.manifest.json"): raw, archive.with_suffix(".zip.sig"): signature}
    for target, content in outputs.items():
        if target.exists():
            release.require(target.read_bytes() == content, "已有不同签名材料，停止覆盖")
    for target, content in outputs.items():
        if not target.exists():
            with target.open("xb") as out:
                out.write(content)
    verify(folder, tag)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("generate", "sign", "verify", "generate-local",
                                            "sign-local", "backup-local", "restore-local", "status-local"))
    parser.add_argument("--id", help="Unique ID for generate-local")
    parser.add_argument("--key", type=Path)
    parser.add_argument("--dist", type=Path, default=ROOT / "dist")
    args = parser.parse_args()
    if args.command in ("generate", "sign", "backup-local", "restore-local"):
        if not args.key or args.key.resolve().is_relative_to(ROOT) or args.key.resolve().is_relative_to(args.dist.resolve()):
            parser.error("--key must be outside the repository and distribution directory")
    if args.command == "verify":
        verify(args.dist, release.TAG)
    elif args.command in ("generate", "generate-local"):
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        key = Ed25519PrivateKey.generate()
        if args.command == "generate":
            write_backup(args.key, key)
        else:
            import windows_signing
            if not args.id:
                parser.error("generate-local requires --id")
            windows_signing.store(args.id, key)
        print("Ed25519 public key:", public_hex(key))
        return
    elif args.command == "sign":
        sign(args.dist, read_backup(args.key))
    else:
        import windows_signing
        key_id = release.SIGNING_KEY_ID
        if args.command == "restore-local":
            key = read_backup(args.key)
            check_identity(key)
            windows_signing.store(key_id, key)
            print(key_id, "restored")
            return
        if args.command == "backup-local":
            key = windows_signing.load(key_id, recovery=True)
            check_identity(key)
            write_backup(args.key, key)
            print(key_id, "encrypted backup verified")
            return
        key = windows_signing.load(key_id)
        check_identity(key)
        if args.command == "status-local":
            check_identity(windows_signing.load(key_id, recovery=True))
            print(key_id, "active and recovery copies verified")
            return
        sign(args.dist, key)
    print(release.TAG, "signature OK")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        reason = str(exc) if isinstance(exc, release.UpdateError) else type(exc).__name__
        sys.exit("Signing operation failed: " + reason)
