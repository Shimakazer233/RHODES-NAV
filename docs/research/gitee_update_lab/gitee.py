"""Opt-in anonymous Gitee release discovery. Never import publisher credentials."""
import http.client
import io
import json
import re
import ssl
import sys
import time
from pathlib import Path
from urllib.parse import urljoin, urlsplit

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "scripts"))
import release_dual_platform as release

REPO = f"/{release.DEFAULT_GITEE_OWNER}/{release.DEFAULT_GITEE_REPO}"
API = release.GITEE_API_BASE + "/repos" + REPO
DOWNLOAD = "https://gitee.com" + REPO + "/releases/download/"
MIB = 1024 * 1024


class CheckFailed(Exception):
    pass


class Pending(CheckFailed):
    pass


def version(tag):
    match = re.fullmatch(r"v?(\d{1,9})\.(\d{1,9})(?:\.(\d{1,9}))?(-beta)?", tag, re.ASCII | re.I)
    if not match:
        raise CheckFailed("无法识别版本")
    major, minor, patch, beta = match.groups()
    return int(major), int(minor), int(patch or 0), beta is None


def transfer(url, out, limit, kind):
    """One attempt, direct TLS only. Never log a URL or forward response headers."""
    deadline = time.monotonic() + 120
    filename = urlsplit(url).path.rsplit("/", 1)[-1]
    chain = []
    for hop in range(4):
        p = urlsplit(url)
        if p.scheme != "https" or p.netloc not in ("gitee.com", "foruda.gitee.com"):
            raise CheckFailed("分发地址未核实")
        if hop and p.netloc == "gitee.com" and not re.fullmatch(
            re.escape(REPO) + r"/attach_files/[0-9]+/download/" + re.escape(filename), p.path
        ):
            raise CheckFailed("非附件跳转，可能需要登录")
        conn = http.client.HTTPSConnection(p.hostname, timeout=15)
        try:
            conn.request("GET", p.path + ("?" + p.query if p.query else ""),
                         headers={"User-Agent": "RHODES-NAV-Lab/1"})
            r = conn.getresponse()
            chain.append(f"{p.hostname}/{r.status}")
            if r.status in (301, 302, 303, 307, 308):
                if kind == "json" or not r.getheader("Location"):
                    raise CheckFailed("异常跳转")
                url = urljoin(url, r.getheader("Location"))
                continue
            if r.status in (408, 500, 502, 503, 504):
                raise ConnectionError(f"HTTP {r.status}")
            if r.status == 404 and kind != "json":
                raise Pending("附件 HTTP 404")
            if r.status != 200:
                raise CheckFailed(f"HTTP {r.status}")
            content_type = r.getheader("Content-Type", "").lower()
            if "html" in content_type or (kind == "json" and "application/json" not in content_type):
                raise CheckFailed("HTTP 200 返回网页或非预期类型")
            length = r.getheader("Content-Length")
            if length and (not length.isdecimal() or int(length) > limit):
                raise CheckFailed("长度异常")
            while True:
                if time.monotonic() >= deadline:
                    raise TimeoutError()
                chunk = r.read(128 * 1024)
                if not chunk:
                    break
                if out.tell() + len(chunk) > limit:
                    raise CheckFailed("超出大小限制")
                if out.tell() == 0:
                    if chunk.lstrip().startswith(b"<"):
                        raise CheckFailed("HTTP 200 返回网页")
                    if kind == "zip" and not chunk.startswith(b"PK\x03\x04"):
                        raise CheckFailed("ZIP 头错误")
                out.write(chunk)
            if not out.tell() or (length and out.tell() != int(length)):
                raise ConnectionError("下载中断")
            return " -> ".join(chain)
        finally:
            conn.close()
    raise CheckFailed("跳转次数超限")


def get(url, out, limit, kind):
    start = time.monotonic()
    for attempt in range(2):
        out.seek(0)
        out.truncate()
        try:
            path = transfer(url, out, limit, kind)
            print(f"{kind} {path} {out.tell()} B {time.monotonic()-start:.3f}s attempts={attempt+1}")
            return
        except ssl.SSLCertVerificationError:
            raise CheckFailed("证书验证失败") from None
        except (OSError, http.client.HTTPException) as exc:
            reason = type(exc).__name__
            if type(exc) is ConnectionError:
                reason = str(exc)
            if attempt:
                raise CheckFailed(reason) from None
            time.sleep(1)


def listing(resource):
    rows = []
    for page in range(1, 11):
        body = io.BytesIO()
        print(resource, "page", page)
        get(f"{API}/{resource}?page={page}&per_page=100", body, 4 * MIB, "json")
        try:
            items = json.loads(body.getvalue())
        except ValueError:
            raise CheckFailed("列表 JSON 无效") from None
        if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
            raise CheckFailed("列表格式异常")
        rows.extend(items)
        if len(items) < 100:
            return rows
    raise CheckFailed("列表分页超限")


def choose(local, rows, tags, ceiling=None):
    candidates = {}
    for row in rows:
        tag = row.get("tag_name")
        if not isinstance(tag, str):
            raise CheckFailed("缺少标签")
        key = version(tag)
        if ceiling and key > version(ceiling):
            continue
        if key in candidates:
            raise CheckFailed("版本重复，请重试")
        candidates[key] = row
    # A Git tag may arrive before the Release. Never derive a download from a tag.
    published = max(candidates, default=version(local))
    for item in tags:
        name = item.get("name")
        if not isinstance(name, str):
            raise CheckFailed("标签格式异常")
        try:
            key = version(name)
        except CheckFailed:
            continue
        if ceiling and key > version(ceiling):
            continue
        if key > max(published, version(local)):
            raise Pending(f"{name} 只有标签，发行记录尚未同步")
    if not candidates:
        raise CheckFailed("无可识别发行版")
    newest = max(candidates)
    row = candidates[newest]
    tag = row["tag_name"]
    print(f"local={local} remote={tag} created_at={row.get('created_at')} prerelease={row.get('prerelease')}")
    if newest <= version(local):
        print("已是最新" if newest == version(local) else "本地版本更高，保留当前版本")
        return None
    name = f"RHODES_NAV_{tag}_win64.zip"
    assets = row.get("assets") or []
    if not isinstance(assets, list):
        raise CheckFailed("附件列表格式异常")
    urls = []
    for filename in (name + ".sha256", name):
        matches = [a for a in assets if isinstance(a, dict) and a.get("name") == filename]
        if len(matches) != 1:
            raise Pending(f"{tag} 缺少或重复 {filename}")
        url = matches[0].get("browser_download_url")
        if url != DOWNLOAD + tag + "/" + filename:
            raise CheckFailed("附件网址与版本或文件名不符")
        urls.append(url)
    return tag, name, urls


def download(selection, folder):
    _, name, urls = selection
    folder.mkdir()
    archive = folder / name
    checksum = folder / (name + ".sha256")
    for url, target, kind, limit in (
        (urls[0], checksum, "sha256", 4096),
        (urls[1], archive, "zip", 64 * MIB),
    ):
        part = target.with_suffix(target.suffix + ".part")
        try:
            with part.open("xb") as out:
                get(url, out, limit, kind)
            if kind == "sha256":
                line = part.read_bytes().strip()
                if not re.fullmatch(rb"[0-9a-fA-F]{64}\s+\*?" + re.escape(name.encode()), line):
                    raise CheckFailed("校验文件内容或名称错误")
            digest = release.compute_sha256(part)
            print(target.name, digest)
            if kind == "zip" and release.parse_sha256_file(checksum)[0] != digest:
                raise CheckFailed("SHA-256 不符，停止安装")
            part.rename(target)
        finally:
            part.unlink(missing_ok=True)
    return archive
