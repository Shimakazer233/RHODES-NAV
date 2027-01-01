"""Opt-in Gitee client. All I/O runs outside the sampling and Tk threads."""
from __future__ import annotations

from dataclasses import dataclass
import http.client
import io
import json
import re
import ssl
import threading
import time
from urllib.parse import urljoin, urlsplit

from .update_release import (
    MIB, PROJECT, TAG, IntegrityError, Pending, UpdateError, asset_names, filename,
    require, verify_checksum, verify_files, verify_manifest, version,
)

API = f"https://gitee.com/api/v5/repos/{PROJECT}"
DOWNLOAD = f"https://gitee.com/{PROJECT}/releases/download/"


@dataclass(frozen=True)
class Offer:
    tag: str
    notes: str
    size: int
    manifest: bytes
    signature: bytes


def select(local, releases, tags):
    versions = {}
    for item in releases:
        tag = item.get("tag_name")
        if not isinstance(tag, str):
            raise UpdateError("发行记录缺少版本")
        key = version(tag)
        if key in versions:
            raise UpdateError("发行版本冲突")
        versions[key] = item
    current = version(local)
    latest = max(versions, default=current)
    for item in tags:
        name = item.get("name")
        if not isinstance(name, str):
            raise UpdateError("标签列表格式错误")
        if version(name) > max(current, latest):
            raise Pending(f"{name} 发行记录同步中，请稍后重试")
    if not versions:
        raise UpdateError("未取得发行记录")
    return versions[latest]


def attachments(row):
    tag = row["tag_name"]
    name = filename(tag)
    assets = row.get("assets") or []
    require(isinstance(assets, list), "附件列表格式错误")
    for suffix in (".sha256", "", ".manifest.json", ".sig"):
        wanted = name + suffix
        matches = [a for a in assets if isinstance(a, dict) and a.get("name") == wanted]
        if not matches:
            if len(asset_names(tag)) == 2 and suffix == ".manifest.json":
                raise IntegrityError(f"{tag} 历史发行版缺少可信签名，禁止安装")
            raise Pending(f"{tag} 附件同步中，请稍后重试")
        require(len(matches) == 1 and matches[0].get("browser_download_url") == DOWNLOAD + tag + "/" + wanted,
                "发行附件重复或来源不符")


class Client:
    def __init__(self, cancel=None, progress=None):
        self.cancel = cancel or threading.Event()
        self.progress = progress

    def guard(self):
        if self.cancel.is_set():
            raise UpdateError("已取消")

    def _transfer(self, url, out, limit, kind):
        deadline = time.monotonic() + 180
        original = urlsplit(url)
        name = original.path.rsplit("/", 1)[-1]
        for hop in range(3):
            self.guard()
            p = urlsplit(url)
            require(p.scheme == "https" and not p.fragment, "不安全的分发地址")
            if hop == 0:
                require(p.netloc == "gitee.com" and
                        (url.startswith(API + "/") if kind == "api" else url.startswith(DOWNLOAD)),
                        "更新来源异常")
            elif hop == 1:
                pattern = "/" + re.escape(PROJECT) + r"/attach_files/[0-9]+/download/" + re.escape(name)
                require(p.netloc == "gitee.com" and re.fullmatch(pattern, p.path), "登录页或异常跳转")
            else:
                require(p.netloc == "foruda.gitee.com" and p.path.startswith("/attach_file/")
                        and ".." not in p.path and "\\" not in p.path, "未核实的分发地址")
            conn = http.client.HTTPSConnection(p.hostname, timeout=12)
            try:
                conn.request("GET", p.path + ("?" + p.query if p.query else ""),
                             headers={"User-Agent": "RHODES-NAV-Updater"})
                response = conn.getresponse()
                status = response.status
                if status in (301, 302, 303, 307, 308):
                    require(kind != "api" and response.getheader("Location"), "异常跳转或需要登录")
                    url = urljoin(url, response.getheader("Location"))
                    continue
                if status == 404 and kind != "api":
                    raise Pending("附件同步中，请稍后重试")
                if status in (408, 500, 502, 503, 504):
                    raise ConnectionError()
                if status == 429:
                    raise UpdateError("Gitee 限流，请稍后重试")
                if status != 200:
                    raise UpdateError(f"Gitee 请求失败 (HTTP {status})")
                mime = response.getheader("Content-Type", "").lower()
                require("html" not in mime and (kind != "api" or "application/json" in mime),
                        "返回网页或响应格式错误")
                length = response.getheader("Content-Length")
                if length:
                    require(length.isdecimal() and int(length) <= limit, "响应长度异常")
                while True:
                    self.guard()
                    if time.monotonic() > deadline:
                        raise TimeoutError()
                    block = response.read(128 * 1024)
                    if not block:
                        break
                    require(out.tell() + len(block) <= limit, "下载超过大小限制")
                    if out.tell() == 0 and kind != "signature":
                        require(not block.lstrip().startswith(b"<"), "返回登录页或验证码")
                        if kind == "zip":
                            require(block.startswith(b"PK\x03\x04"), "ZIP 文件头错误")
                    out.write(block)
                    if kind == "zip" and self.progress:
                        self.progress(out.tell(), limit)
                if not out.tell() or (length and out.tell() != int(length)):
                    raise ConnectionError()
                self.guard()
                return
            finally:
                conn.close()
        raise UpdateError("跳转次数超限")

    def get(self, url, limit, kind, out=None):
        stream = out if out is not None else io.BytesIO()
        for attempt in range(2):
            stream.seek(0)
            stream.truncate()
            try:
                self._transfer(url, stream, limit, kind)
                return stream.getvalue() if out is None else None
            except ssl.SSLCertVerificationError:
                raise UpdateError("HTTPS 证书验证失败") from None
            except ValueError:
                raise UpdateError("更新响应格式错误") from None
            except (OSError, http.client.HTTPException):
                if attempt:
                    raise UpdateError("网络超时或下载中断，请重试") from None
                self.cancel.wait(1)

    def listing(self, resource):
        rows = []
        for page in range(1, 11):
            raw = self.get(f"{API}/{resource}?page={page}&per_page=100", 4 * MIB, "api")
            try:
                items = json.loads(raw)
            except ValueError:
                raise UpdateError("Gitee 列表解析失败") from None
            if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
                raise UpdateError("Gitee 列表格式异常")
            rows.extend(items)
            if len(items) < 100:
                return rows
        raise UpdateError("分页超限，请稍后重试")

    def check(self):
        row = select(TAG, self.listing("releases"), self.listing("tags"))
        tag = row["tag_name"]
        if version(tag) <= version(TAG):
            return tag, None
        attachments(row)
        base = DOWNLOAD + tag + "/" + filename(tag)
        raw = self.get(base + ".manifest.json", 8192, "manifest")
        signature = self.get(base + ".sig", 64, "signature")
        data = verify_manifest(raw, signature, tag)
        return tag, Offer(tag, str(row.get("body") or "")[:12000], data["size"], raw, signature)

    def download(self, offer, work):
        tag = offer.tag
        require(version(tag) > version(TAG), "拒绝重复安装或降级")
        data = verify_manifest(offer.manifest, offer.signature, tag)
        archive = work / filename(tag)
        url = DOWNLOAD + tag + "/" + archive.name
        check = self.get(url + ".sha256", 4096, "checksum")
        verify_checksum(check, data)
        archive.with_suffix(".zip.sha256").write_bytes(check)
        archive.with_suffix(".zip.manifest.json").write_bytes(offer.manifest)
        archive.with_suffix(".zip.sig").write_bytes(offer.signature)
        part = archive.with_suffix(".zip.part")
        try:
            with part.open("xb") as out:
                self.get(url, data["size"], "zip", out)
            self.guard()
            part.rename(archive)
            verify_files(work, tag)
        finally:
            part.unlink(missing_ok=True)
