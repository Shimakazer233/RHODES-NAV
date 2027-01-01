"""Shared format for portable release assets. The private key stays with the publisher."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from . import __version__
from .update_keys import SIGNING_KEY_ID, TRUSTED_KEYS

TAG = "v" + __version__
PROJECT = "Shimakazer233/RHODES-NAV"
MIB = 1024 * 1024
MAX_ZIP = 96 * MIB


class UpdateError(Exception):
    """Safe for display. Do not include file paths, network responses or URLs."""


class Pending(UpdateError):
    pass


class IntegrityError(UpdateError):
    pass


def require(condition, message):
    if not condition:
        raise IntegrityError(message)


def version(tag: str):
    match = re.fullmatch(
        r"v?(\d{1,9})\.(\d{1,9})(?:\.(\d{1,9}))?(?:-(beta)(?:\.(\d{1,9}))?)?",
        tag, re.ASCII | re.I,
    )
    if not match:
        raise UpdateError("无法识别发行版本，请手动核对")
    major, minor, patch, beta, number = match.groups()
    return int(major), int(minor), int(patch or 0), beta is None, int(number or 0)


def filename(tag):
    version(tag)
    return f"RHODES_NAV_{tag}_win64.zip"


def asset_names(tag):
    name = filename(tag)
    names = [name + ".sha256", name]
    if version(tag) >= version("1.5.0-beta"):
        names.extend([name + ".manifest.json", name + ".sig"])
    return names


def digest(path: Path):
    sha = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(MIB), b""):
            sha.update(block)
    return sha.hexdigest()


def manifest(tag, key_id, size, sha256):
    return dict(format=1, project=PROJECT, version=tag, platform="win64", filename=filename(tag),
                size=size, sha256=sha256, key_id=key_id)


def encode(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def verify_manifest(raw, signature, tag):
    require(TRUSTED_KEYS, "此构建未配置正式更新公钥，已禁用安装")
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        from cryptography.exceptions import InvalidSignature
    except ImportError:
        raise IntegrityError("缺少签名验证组件") from None
    try:
        data = json.loads(raw)
        key_id = data["key_id"]
        key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(TRUSTED_KEYS[key_id]))
        key.verify(signature, raw)
        size, sha = data["size"], data["sha256"]
        require(type(size) is int and 0 < size <= MAX_ZIP and re.fullmatch("[0-9a-f]{64}", sha),
                "签名清单大小或摘要异常")
        require(raw == encode(manifest(tag, key_id, size, sha)), "签名清单与项目、平台或版本不符")
        return data
    except (KeyError, TypeError, ValueError, InvalidSignature):
        raise IntegrityError("签名无效或密钥不受信任") from None


def verify_checksum(check, data):
    fields = check.split()
    require(len(fields) == 2 and fields[0].lower() == data["sha256"].encode()
            and fields[1] == data["filename"].encode(), "校验文件名或摘要不符")


def verify_files(folder, tag):
    archive = folder / filename(tag)
    raw = archive.with_suffix(".zip.manifest.json").read_bytes()
    signature = archive.with_suffix(".zip.sig").read_bytes()
    data = verify_manifest(raw, signature, tag)
    verify_checksum(archive.with_suffix(".zip.sha256").read_bytes(), data)
    require(archive.stat().st_size == data["size"] and digest(archive) == data["sha256"],
            "安装包大小或 SHA-256 不符")
    return archive
