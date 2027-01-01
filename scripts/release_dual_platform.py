"""Dual-platform release & Gitee mirror synchronization tool for RHODES-NAV.

Supports:
1. `publish`: Local dual-platform release workflow (tests -> prepared artifacts ->
   SHA256 and signature verification -> non-force push + idempotent Release &
   attachment upload -> cross-platform verification), with single-platform retry
   via `--target github|gitee|both`.
2. `sync-from-github`: Sync an already-published GitHub Release (branch, tag,
   release metadata and version-specific assets) via Gitee Official OpenAPI v5
   (designed for GitHub Actions and local single-platform Gitee retry).
3. `verify`: Cross-platform consistency check (commit SHA, tag, release metadata,
   attachment byte size & SHA256, plus unauthenticated Gitee access/download probe).

Security guarantees:
- Never writes passwords, private keys, or tokens into source files, Git commits,
  remote URLs, or logs.
- Reads tokens strictly from environment variables (`GITEE_TOKEN`, `GITHUB_TOKEN`).
- Never uses `--force` or deletes remote branches.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import mimetypes
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, TypeVar
import urllib.error
import urllib.parse
import urllib.request
import uuid


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))
from ets2_greenlight import update_release
from sign_release import verify as verify_signature
DEFAULT_GITHUB_OWNER = "Shimakazer233"
DEFAULT_GITHUB_REPO = "RHODES-NAV"
DEFAULT_GITEE_OWNER = "Shimakazer233"
DEFAULT_GITEE_REPO = "RHODES-NAV"
GITEE_API_BASE = "https://gitee.com/api/v5"
GITHUB_API_BASE = "https://api.github.com"
USER_AGENT = "RHODES-NAV-DualRelease/1.0"


class ReleaseSyncError(RuntimeError):
    """Raised when a release synchronization or verification step fails."""


class TransientError(ReleaseSyncError):
    """Temporary network or upstream failure suitable for a bounded retry."""


T = TypeVar("T")
RETRY_STATUS = {408, 429, 500, 502, 503, 504}


def progress(message: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {redact_secrets(message)}", file=sys.stderr, flush=True)


def retry(operation: Callable[[], T], label: str, attempts: int = 3) -> T:
    for attempt in range(1, attempts + 1):
        try:
            return operation()
        except (TransientError, TimeoutError, ConnectionError, urllib.error.URLError, http.client.HTTPException) as exc:
            if isinstance(exc, urllib.error.HTTPError) and exc.code not in RETRY_STATUS:
                raise ReleaseSyncError(f"{label}: HTTP {exc.code}") from exc
            reason = str(exc) if isinstance(exc, TransientError) else type(exc).__name__
            if attempt == attempts:
                raise ReleaseSyncError(f"{label} failed after {attempts} attempts: {reason}") from exc
            progress(f"{label}: {reason}, retry {attempt + 1}/{attempts}")
            time.sleep(2 ** attempt)
    raise ValueError("attempts must be positive")


def redact_secrets(text: str, secrets: list[str] | None = None) -> str:
    """Mask any secret token occurrences before logging or raising errors."""
    out = str(text or "")
    candidates = list(secrets or [])
    for env_key in ("GITEE_TOKEN", "GITHUB_TOKEN", "GH_TOKEN"):
        val = os.environ.get(env_key, "").strip()
        if val:
            candidates.append(val)
    for secret in candidates:
        if secret and len(secret) >= 6:
            out = out.replace(secret, "***REDACTED***")
    # Also mask access_token query params if any URL ever contained one
    out = re.sub(r"(access_token=)[^&\s\"']+", r"\1***REDACTED***", out)
    return out


def compute_sha256(path: Path) -> str:
    """Return lowercase hex SHA-256 digest of a file."""
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().lower()


def parse_sha256_file(sha256_path: Path) -> tuple[str, str]:
    """Parse standard `<64-hex>  <filename>` checksum file."""
    raw = sha256_path.read_text(encoding="utf-8").strip()
    if not raw:
        raise ReleaseSyncError(f"Empty SHA256 file: {sha256_path}")
    first_line = raw.splitlines()[0].strip()
    parts = first_line.split()
    if len(parts) < 2:
        raise ReleaseSyncError(f"Invalid SHA256 line format in {sha256_path}: {first_line!r}")
    digest = parts[0].strip().lower()
    filename = parts[-1].strip().lstrip("*")
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ReleaseSyncError(f"Invalid SHA256 digest in {sha256_path}: {digest!r}")
    return digest, filename


def verify_local_package_pair(zip_path: Path, sha256_path: Path) -> dict[str, Any]:
    """Verify local ZIP and .sha256 file exist and match exactly."""
    if not zip_path.is_file():
        raise ReleaseSyncError(f"Missing ZIP package: {zip_path}")
    if not sha256_path.is_file():
        raise ReleaseSyncError(f"Missing SHA256 file: {sha256_path}")
    expected_sha, recorded_name = parse_sha256_file(sha256_path)
    if recorded_name != zip_path.name:
        raise ReleaseSyncError(
            f"SHA256 filename mismatch: file lists {recorded_name!r}, expected {zip_path.name!r}"
        )
    actual_sha = compute_sha256(zip_path)
    if actual_sha != expected_sha:
        raise ReleaseSyncError(
            f"Local ZIP SHA256 mismatch for {zip_path.name}: actual={actual_sha}, expected={expected_sha}"
        )
    return {
        "zip_path": str(zip_path),
        "zip_name": zip_path.name,
        "zip_size": zip_path.stat().st_size,
        "zip_sha256": actual_sha,
        "sha256_path": str(sha256_path),
        "sha256_name": sha256_path.name,
        "sha256_size": sha256_path.stat().st_size,
        "sha256_file_sha256": compute_sha256(sha256_path),
    }


def _run_cmd(
    args: list[str],
    *,
    cwd: Path = ROOT,
    env: dict[str, str] | None = None,
    capture: bool = True,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)

    def run() -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                args, cwd=str(cwd), env=merged_env, text=True, capture_output=capture,
                encoding="utf-8", errors="replace", timeout=90 if args[0] == "git" else None,
            )
        except subprocess.TimeoutExpired as exc:
            raise TransientError(f"{args[0]} {args[1]} timed out") from exc

    proc = retry(run, "Git", attempts=2)
    if check and proc.returncode != 0:
        detail = redact_secrets((proc.stderr or "") + "\n" + (proc.stdout or "")).strip()
        cmd_str = redact_secrets(" ".join(args))
        raise ReleaseSyncError(f"Command failed (exit {proc.returncode}): {cmd_str}\n{detail}")
    return proc


def _create_git_askpass_script(temp_dir: Path) -> Path:
    """Create a temporary GIT_ASKPASS helper that reads credentials only from env."""
    if os.name == "nt":
        script = temp_dir / "git_askpass.cmd"
        script.write_text(
            "@echo off\r\n"
            "setlocal\r\n"
            "set PROMPT=%~1\r\n"
            "echo %PROMPT% | findstr /I \"Username\" >nul\r\n"
            "if %errorlevel%==0 (\r\n"
            "  echo %RHODES_GIT_USER%\r\n"
            ") else (\r\n"
            "  echo %RHODES_GIT_PASS%\r\n"
            ")\r\n",
            encoding="ascii",
        )
    else:
        script = temp_dir / "git_askpass.sh"
        script.write_text(
            "#!/bin/sh\n"
            "case \"$1\" in\n"
            "  *Username*|*username*) printf '%s\\n' \"$RHODES_GIT_USER\" ;;\n"
            "  *) printf '%s\\n' \"$RHODES_GIT_PASS\" ;;\n"
            "esac\n",
            encoding="utf-8",
        )
        script.chmod(stat.S_IRWXU)
    return script


def git_push_non_force(
    *,
    remote_or_url: str,
    refspecs: list[str],
    cwd: Path = ROOT,
    https_username: str | None = None,
    https_token: str | None = None,
    dry_run: bool = False,
) -> list[str]:
    """Push specified refspecs without --force. Uses ephemeral GIT_ASKPASS for HTTPS."""
    for ref in refspecs:
        if ref.startswith("+") or ref.startswith(":"):
            raise ReleaseSyncError(f"Refusing force or delete refspec: {ref!r}")
    if https_token and "@" in remote_or_url and "://" in remote_or_url:
        raise ReleaseSyncError("Credentials must never be embedded in remote URL")

    # Note: Gitee SSH/HTTPS sometimes rejects --atomic; keep standard non-force push!
    cmd = ["git", "push", remote_or_url, *refspecs]
    if dry_run:
        return cmd

    if https_token:
        if not https_username:
            raise ReleaseSyncError("https_username is required for HTTPS token push")
        with tempfile.TemporaryDirectory(prefix="rhodes_askpass_") as td:
            askpass = _create_git_askpass_script(Path(td))
            env = {
                "GIT_ASKPASS": str(askpass),
                "GIT_TERMINAL_PROMPT": "0",
                "RHODES_GIT_USER": https_username,
                "RHODES_GIT_PASS": https_token,
            }
            _run_cmd(cmd, cwd=cwd, env=env)
    else:
        _run_cmd(cmd, cwd=cwd, env={"GIT_TERMINAL_PROMPT": "0"})
    return cmd


def _http_json(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    form_data: dict[str, Any] | None = None,
    json_body: dict[str, Any] | None = None,
    timeout: int = 20,
    secrets: list[str] | None = None,
) -> tuple[int, Any]:
    req_headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    data_bytes: bytes | None = None
    if form_data is not None:
        encoded = {}
        for k, v in form_data.items():
            if v is None:
                continue
            if isinstance(v, bool):
                encoded[k] = "true" if v else "false"
            else:
                encoded[k] = str(v)
        data_bytes = urllib.parse.urlencode(encoded).encode("utf-8")
        req_headers["Content-Type"] = "application/x-www-form-urlencoded"
    elif json_body is not None:
        data_bytes = json.dumps(json_body).encode("utf-8")
        req_headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data_bytes, headers=req_headers, method=method.upper())

    def send() -> tuple[int, Any]:
        try:
            response = urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.HTTPError as exc:
            if exc.code in RETRY_STATUS:
                raise TransientError(f"HTTP {exc.code}") from exc
            response = exc
        with response:
            raw = response.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw) if raw.strip() else None
        except json.JSONDecodeError:
            parsed = redact_secrets(raw[:300], secrets)
        return response.getcode(), parsed

    if method == "POST":
        # Reconcile uncertain writes by tag before trying another create.
        return send()
    return retry(send, f"{method} {urllib.parse.urlsplit(url).path}")


def _stream_multipart_upload(
    url: str,
    *,
    file_path: Path,
    field_name: str = "file",
    extra_fields: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
    timeout: int = 45,
    secrets: list[str] | None = None,
) -> tuple[int, Any]:
    """Stream multipart/form-data file upload via http.client without reading whole file into RAM."""
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https":
        raise ReleaseSyncError(f"Refusing non-HTTPS upload URL: {url}")

    boundary = f"----RhodesNavBoundary{uuid.uuid4().hex}"
    parts_prefix: list[bytes] = []
    for k, v in (extra_fields or {}).items():
        parts_prefix.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{k}"\r\n\r\n'
            f"{v}\r\n".encode("utf-8")
        )

    ctype = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
    file_header = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{field_name}"; filename="{file_path.name}"\r\n'
        f"Content-Type: {ctype}\r\n\r\n"
    ).encode("utf-8")
    closing = f"\r\n--{boundary}--\r\n".encode("utf-8")

    file_size = file_path.stat().st_size
    total_len = sum(len(p) for p in parts_prefix) + len(file_header) + file_size + len(closing)

    path_with_query = parsed.path + (f"?{parsed.query}" if parsed.query else "")
    conn = http.client.HTTPSConnection(parsed.hostname, parsed.port or 443, timeout=timeout)
    start = last_log = time.monotonic()
    progress(f"Upload {file_path.name} ({file_size} bytes)")
    try:
        conn.putrequest("POST", path_with_query)
        conn.putheader("User-Agent", USER_AGENT)
        conn.putheader("Accept", "application/json")
        conn.putheader("Content-Type", f"multipart/form-data; boundary={boundary}")
        conn.putheader("Content-Length", str(total_len))
        for hk, hv in (headers or {}).items():
            conn.putheader(hk, hv)
        conn.endheaders()

        for part in parts_prefix:
            conn.send(part)
        conn.send(file_header)
        with file_path.open("rb") as fh:
            while True:
                chunk = fh.read(64 * 1024)
                if not chunk:
                    break
                conn.send(chunk)
                now = time.monotonic()
                if now - last_log >= 20 or fh.tell() == file_size:
                    progress(f"{file_path.name}: sent {fh.tell()}/{file_size} bytes in {now - start:.0f}s")
                    last_log = now
                if now - start > 900:
                    raise TimeoutError("Upload exceeded 15 minutes")
        conn.send(closing)

        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw) if raw.strip() else None
        except json.JSONDecodeError:
            payload = redact_secrets(raw, secrets)
        return resp.status, payload
    except OSError as exc:
        raise TransientError(f"Upload {file_path.name}: {type(exc).__name__}") from exc
    finally:
        conn.close()


class GiteeClient:
    """Minimal client for Gitee Official OpenAPI v5 Release & Attachment endpoints."""

    def __init__(self, owner: str, repo: str, token: str | None = None) -> None:
        self.owner = owner
        self.repo = repo
        self.token = (token or "").strip()

    @property
    def _secrets(self) -> list[str]:
        return [self.token] if self.token else []

    def _auth_headers(self) -> dict[str, str]:
        if not self.token:
            return {}
        return {"Authorization": f"Bearer {self.token}"}

    def _repo_url(self, suffix: str) -> str:
        return f"{GITEE_API_BASE}/repos/{urllib.parse.quote(self.owner)}/{urllib.parse.quote(self.repo)}{suffix}"

    def get_release_by_tag(self, tag: str) -> dict[str, Any] | None:
        url = self._repo_url(f"/releases/tags/{urllib.parse.quote(tag)}")
        status, data = _http_json("GET", url, headers=self._auth_headers(), secrets=self._secrets)
        if status == 404:
            return None
        # Gitee API v5 returns HTTP 200 with null / empty body when no release exists for the tag
        if status == 200 and (data is None or (isinstance(data, dict) and not data.get("id"))):
            return None
        if status != 200 or not isinstance(data, dict):
            raise ReleaseSyncError(
                redact_secrets(f"Gitee get_release_by_tag({tag}) failed ({status}): {data}", self._secrets)
            )
        return data

    def upsert_release(
        self,
        *,
        tag_name: str,
        name: str,
        body: str,
        target_commitish: str = "main",
        prerelease: bool = False,
    ) -> tuple[dict[str, Any], str]:
        """Create release if absent, or update existing release by tag (idempotent)."""
        if not self.token:
            raise ReleaseSyncError("GITEE_TOKEN is required to create or update Gitee releases")
        existing = self.get_release_by_tag(tag_name)
        safe_body = body if body and body.strip() else f"RHODES-NAV {tag_name}"
        if existing is None:
            url = self._repo_url("/releases")
            status, data = _http_json(
                "POST",
                url,
                headers=self._auth_headers(),
                form_data={
                    "tag_name": tag_name,
                    "name": name,
                    "body": safe_body,
                    "prerelease": bool(prerelease),
                    "target_commitish": target_commitish or "main",
                },
                secrets=self._secrets,
            )
            if status not in (200, 201) or not isinstance(data, dict):
                raise ReleaseSyncError(
                    redact_secrets(f"Gitee create release failed ({status}): {data}", self._secrets)
                )
            return data, "created"

        release_id = existing["id"]
        if (
            existing.get("name") == name
            and (existing.get("body") or "").strip().splitlines() == safe_body.strip().splitlines()
            and bool(existing.get("prerelease")) == prerelease
        ):
            return existing, "unchanged"
        url = self._repo_url(f"/releases/{release_id}")
        status, data = _http_json(
            "PATCH",
            url,
            headers=self._auth_headers(),
            form_data={
                "tag_name": tag_name,
                "name": name,
                "body": safe_body,
                "prerelease": bool(prerelease),
            },
            secrets=self._secrets,
        )
        if status not in (200, 201) or not isinstance(data, dict):
            raise ReleaseSyncError(
                redact_secrets(f"Gitee update release {release_id} failed ({status}): {data}", self._secrets)
            )
        return data, "updated"

    def list_attach_files(self, release_id: int) -> list[dict[str, Any]]:
        url = self._repo_url(f"/releases/{release_id}/attach_files?per_page=100")
        status, data = _http_json("GET", url, headers=self._auth_headers(), secrets=self._secrets)
        if status == 200 and data is None:
            return []
        if status != 200 or not isinstance(data, list):
            raise ReleaseSyncError(
                redact_secrets(f"Gitee list_attach_files({release_id}) failed ({status}): {data}", self._secrets)
            )
        return data

    def delete_attach_file(self, release_id: int, attach_file_id: int) -> None:
        if not self.token:
            raise ReleaseSyncError("GITEE_TOKEN is required to delete Gitee release attachments")
        url = self._repo_url(f"/releases/{release_id}/attach_files/{attach_file_id}")
        status, data = _http_json("DELETE", url, headers=self._auth_headers(), secrets=self._secrets)
        if status not in (200, 204):
            raise ReleaseSyncError(
                redact_secrets(
                    f"Gitee delete_attach_file({release_id}, {attach_file_id}) failed ({status}): {data}",
                    self._secrets,
                )
            )

    def upload_attach_file(self, release_id: int, file_path: Path) -> dict[str, Any]:
        if not self.token:
            raise ReleaseSyncError("GITEE_TOKEN is required to upload Gitee release attachments")
        url = self._repo_url(f"/releases/{release_id}/attach_files")
        status, data = _stream_multipart_upload(
            url,
            file_path=file_path,
            field_name="file",
            headers=self._auth_headers(),
            secrets=self._secrets,
        )
        if status in RETRY_STATUS:
            raise TransientError(f"Upload {file_path.name}: HTTP {status}")
        if status not in (200, 201) or not isinstance(data, dict):
            raise ReleaseSyncError(
                redact_secrets(
                    f"Gitee upload_attach_file({file_path.name}) failed ({status}): {data}",
                    self._secrets,
                )
            )
        return data

    def sync_attachments_idempotent(
        self,
        release_id: int,
        files: list[Path],
        *,
        replace_existing: bool = False,
    ) -> list[dict[str, Any]]:
        """Upload attachments idempotently: skip identical name+size, replace mismatched."""
        existing = self.list_attach_files(release_id)
        by_name: dict[str, list[dict[str, Any]]] = {}
        for item in existing:
            by_name.setdefault(str(item.get("name", "")), []).append(item)

        results: list[dict[str, Any]] = []
        for path in files:
            local_size = path.stat().st_size
            progress(f"Inspect {path.name} ({local_size} bytes)")
            matches = by_name.get(path.name, [])
            if matches and not replace_existing:
                # If exactly one exists with matching byte size, skip duplicate upload
                if len(matches) == 1 and int(matches[0].get("size") or -1) == local_size:
                    results.append(
                        {
                            "name": path.name,
                            "action": "skipped_identical_size",
                            "id": matches[0].get("id"),
                            "size": local_size,
                        }
                    )
                    continue
            # Remove stale / duplicate / mismatched entries before re-uploading
            for stale in matches:
                if stale.get("id") is not None:
                    self.delete_attach_file(release_id, int(stale["id"]))
            uploaded = self._upload_with_retry(release_id, path)
            results.append(
                {
                    "name": path.name,
                    "action": "replaced" if matches else "uploaded",
                    "id": uploaded.get("id"),
                    "size": uploaded.get("size", local_size),
                }
            )
        return results

    def _upload_with_retry(self, release_id: int, path: Path) -> dict[str, Any]:
        first_attempt = True

        def upload() -> dict[str, Any]:
            nonlocal first_attempt
            if not first_attempt:
                # An interrupted response may hide a successful upload.
                current = [a for a in self.list_attach_files(release_id) if a.get("name") == path.name]
                if len(current) == 1 and current[0].get("size") == path.stat().st_size:
                    return current[0]
                if current:
                    raise ReleaseSyncError(f"Unexpected attachment state for {path.name}")
            first_attempt = False
            return self.upload_attach_file(release_id, path)

        return retry(upload, path.name, attempts=2)

    def download_attach_file_authenticated(self, release_id: int, attach_file_id: int, dest: Path) -> str:
        url = self._repo_url(f"/releases/{release_id}/attach_files/{attach_file_id}/download")
        return download_url_to_file(url, dest, headers=self._auth_headers())


    def get_tag_commit_sha(self, tag: str) -> str | None:
        url = self._repo_url("/tags")
        status, data = _http_json("GET", url, headers=self._auth_headers(), secrets=self._secrets)
        if status != 200 or not isinstance(data, list):
            return None
        for item in data:
            if item.get("name") == tag:
                return (item.get("commit") or {}).get("sha")
        return None


def fetch_github_release(owner: str, repo: str, tag: str, token: str | None = None) -> dict[str, Any]:
    headers = {"Accept": "application/vnd.github+json"}
    secrets: list[str] = []
    if token:
        headers["Authorization"] = f"Bearer {token}"
        secrets.append(token)
    url = f"{GITHUB_API_BASE}/repos/{owner}/{repo}/releases/tags/{urllib.parse.quote(tag)}"
    status, data = _http_json("GET", url, headers=headers, secrets=secrets)
    if status != 200 or not isinstance(data, dict):
        raise ReleaseSyncError(redact_secrets(f"GitHub release {tag} lookup failed ({status}): {data}", secrets))
    return data


def get_remote_tag_sha(repo_url: str, tag: str) -> str | None:
    """Resolve commit SHA of a tag (peeling annotated tag if needed) via git ls-remote."""
    proc = _run_cmd(["git", "ls-remote", "--tags", repo_url, f"refs/tags/{tag}", f"refs/tags/{tag}^{{}}"], check=False)
    if proc.returncode != 0:
        return None
    direct_sha: str | None = None
    peeled_sha: str | None = None
    for line in proc.stdout.splitlines():
        parts = line.strip().split()
        if len(parts) < 2:
            continue
        sha, ref = parts[0], parts[1]
        if ref == f"refs/tags/{tag}^{{}}":
            peeled_sha = sha
        elif ref == f"refs/tags/{tag}":
            direct_sha = sha
    return peeled_sha or direct_sha


def _download(url: str, dest: Path | None, headers: dict[str, str] | None, timeout: int) -> dict[str, Any]:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for key, value in (headers or {}).items():
        # Keep credentials on the original request only, never on CDN redirects.
        req.add_unredirected_header(key, value)
    start = last_log = time.monotonic()
    with urllib.request.urlopen(req, timeout=timeout) as response:
        final_path = urllib.parse.urlsplit(response.geturl()).path
        login = "/login" in final_path or "/sign_in" in final_path
        size = response.headers.get("Content-Length", "")
        report = {
            "url": url, "status": response.status, "requires_login": login,
            "content_type": response.headers.get("Content-Type", ""),
            "content_length": int(size) if size.isdigit() else None,
            "sha256": None, "downloaded_bytes": None,
        }
        if dest is None or login:
            return report
        digest = hashlib.sha256()
        with dest.open("wb") as fh:
            while chunk := response.read1(256 * 1024):
                now = time.monotonic()
                if now - start > 300:
                    raise TimeoutError("Download exceeded five minutes")
                fh.write(chunk)
                digest.update(chunk)
                if now - last_log >= 20:
                    progress(f"Downloaded {fh.tell()}/{size or '?'} bytes in {now - start:.0f}s")
                    last_log = now
            report["downloaded_bytes"] = fh.tell()
        if size.isdigit() and report["downloaded_bytes"] != int(size):
            raise TransientError("Incomplete HTTP download")
        report["sha256"] = digest.hexdigest()
        return report


def download_url_to_file(url: str, dest: Path, *, headers: dict[str, str] | None = None, timeout: int = 45) -> str:
    report = retry(lambda: _download(url, dest, headers, timeout), f"Download {dest.name}", attempts=2)
    if not report["sha256"]:
        raise ReleaseSyncError(f"Login required for {dest.name}")
    return report["sha256"]


def probe_anonymous_url(url: str, *, download_and_hash_if_direct: bool = False, timeout: int = 45,
                        save_to: Path | None = None) -> dict[str, Any]:
    """Follow public redirects without credentials and never log signed CDN URLs."""
    if save_to is not None:
        return retry(lambda: _download(url, save_to, None, timeout), f"Anonymous GET {url}", attempts=2)
    with tempfile.TemporaryDirectory(prefix="rhodes_anonymous_") as td:
        dest = Path(td) / "attachment" if download_and_hash_if_direct else None
        return retry(lambda: _download(url, dest, None, timeout), f"Anonymous GET {url}", attempts=2)


def package_assets(release: dict[str, Any], tag: str) -> dict[str, dict[str, Any]]:
    assets = {}
    for name in update_release.asset_names(tag):
        matches = [a for a in release.get("assets") or [] if a.get("name") == name]
        if (
            len(matches) != 1
            or int(matches[0].get("size") or 0) <= 0
            or matches[0].get("state", "uploaded") != "uploaded"
        ):
            raise ReleaseSyncError(f"Expected one non-empty GitHub release asset: {name}")
        assets[name] = matches[0]
    return assets


def verify_cross_platform(
    *,
    tag: str,
    github_owner: str,
    github_repo: str,
    gitee_owner: str,
    gitee_repo: str,
    github_token: str | None = None,
    gitee_token: str | None = None,
    expected_zip_sha256: str | None = None,
    verify_gitee_auth_download: bool = True,
) -> dict[str, Any]:
    """Verify commit SHA, tag, release metadata, attachment integrity & anonymous access."""
    gh_repo_url = f"https://github.com/{github_owner}/{github_repo}.git"
    gt_repo_url = f"https://gitee.com/{gitee_owner}/{gitee_repo}.git"

    gh_rel = fetch_github_release(github_owner, github_repo, tag, token=github_token)
    gt_client = GiteeClient(gitee_owner, gitee_repo, token=gitee_token)
    gt_rel = gt_client.get_release_by_tag(tag)
    if gt_rel is None:
        raise ReleaseSyncError(f"Gitee release not found for tag {tag}")

    gh_tag_sha = get_remote_tag_sha(gh_repo_url, tag)
    gt_tag_sha = get_remote_tag_sha(gt_repo_url, tag) or gt_client.get_tag_commit_sha(tag)

    gh_assets = package_assets(gh_rel, tag)
    attachments = gt_client.list_attach_files(int(gt_rel["id"]))
    gt_attach = {a["name"]: a for a in attachments}

    asset_checks: list[dict[str, Any]] = []
    errors: list[str] = []

    if len(gt_attach) != len(attachments):
        errors.append("Duplicate Gitee release attachments")
    if (gh_rel.get("body") or "").strip().splitlines() != (gt_rel.get("body") or "").strip().splitlines():
        errors.append("Release notes mismatch")
    if not gh_tag_sha or not gt_tag_sha or gh_tag_sha != gt_tag_sha:
        errors.append(f"Tag commit SHA mismatch: github={gh_tag_sha}, gitee={gt_tag_sha}")

    if bool(gh_rel.get("prerelease")) != bool(gt_rel.get("prerelease")):
        errors.append(
            f"Prerelease flag mismatch: github={gh_rel.get('prerelease')}, gitee={gt_rel.get('prerelease')}"
        )

    if (gh_rel.get("name") or "").strip() != (gt_rel.get("name") or "").strip():
        errors.append(
            f"Release title mismatch: github={gh_rel.get('name')!r}, gitee={gt_rel.get('name')!r}"
        )

    signed = len(gh_assets) == 4
    signature_verified = False
    with tempfile.TemporaryDirectory(prefix="rhodes_verify_") as td:
        tmp = Path(td)
        public = tmp / "public"
        public.mkdir()
        for name, gh_a in sorted(gh_assets.items()):
            gt_a = gt_attach.get(name)
            gh_size = int(gh_a.get("size") or 0)
            gh_digest_raw = str(gh_a.get("digest") or "")
            gh_sha = gh_digest_raw.split(":", 1)[1].lower() if gh_digest_raw.startswith("sha256:") else None
            if expected_zip_sha256 and name.endswith(".zip") and not gh_sha:
                gh_sha = expected_zip_sha256.lower()

            progress(f"Verify {name} ({gh_size} bytes)")
            if not gh_sha:
                gh_sha = download_url_to_file(gh_a["browser_download_url"], tmp / name)
            entry: dict[str, Any] = {
                "name": name,
                "github_size": gh_size,
                "github_sha256": gh_sha,
                "gitee_present": gt_a is not None,
                "gitee_size": int(gt_a.get("size") or 0) if gt_a else None,
                "size_match": False,
                "gitee_auth_download_sha256": None,
                "sha256_match": None,
                "gitee_browser_download_url": (
                    f"https://gitee.com/{gitee_owner}/{gitee_repo}/releases/download/{tag}/{urllib.parse.quote(name)}"
                ),
            }
            if gt_a is None:
                errors.append(f"Missing attachment on Gitee: {name}")
                asset_checks.append(entry)
                continue

            entry["size_match"] = entry["gitee_size"] == gh_size
            if not entry["size_match"]:
                errors.append(f"Size mismatch for {name}: github={gh_size}, gitee={entry['gitee_size']}")

            if verify_gitee_auth_download and gitee_token and gt_a.get("id") is not None:
                progress(f"Authenticated download {name}")
                dl_sha = gt_client.download_attach_file_authenticated(
                    int(gt_rel["id"]), int(gt_a["id"]), tmp / name
                )
                entry["gitee_auth_download_sha256"] = dl_sha
                if gh_sha:
                    entry["sha256_match"] = dl_sha == gh_sha
                    if not entry["sha256_match"]:
                        errors.append(f"SHA256 mismatch for {name}: github={gh_sha}, gitee={dl_sha}")

            progress(f"Anonymous download {name}")
            anon_probe = probe_anonymous_url(
                entry["gitee_browser_download_url"],
                download_and_hash_if_direct=True,
                save_to=public / name if signed else None,
            )
            entry["anonymous_download_probe"] = anon_probe
            public_match = (
                anon_probe.get("status") == 200
                and not anon_probe.get("requires_login")
                and anon_probe.get("downloaded_bytes") == gh_size
                and anon_probe.get("sha256") == gh_sha
            )
            if not public_match:
                errors.append(f"Anonymous download failed size or SHA256 verification for {name}")
            entry["sha256_match"] = public_match and entry["sha256_match"] is not False
            asset_checks.append(entry)

        if signed and not errors:
            try:
                verify_signature(public, tag)
                signature_verified = True
            except (update_release.UpdateError, OSError, ValueError, KeyError) as exc:
                errors.append(f"Public Gitee release signature verification failed ({type(exc).__name__})")

    repo_anon = probe_anonymous_url(f"https://gitee.com/{gitee_owner}/{gitee_repo}")
    rel_anon = probe_anonymous_url(f"https://gitee.com/{gitee_owner}/{gitee_repo}/releases/tag/{tag}")
    if repo_anon.get("status") != 200 or repo_anon.get("requires_login"):
        errors.append(f"Gitee repo page not anonymously accessible: {repo_anon}")
    if rel_anon.get("status") != 200 or rel_anon.get("requires_login"):
        errors.append(f"Gitee release page not anonymously accessible: {rel_anon}")

    report = {
        "tag": tag,
        "ok": len(errors) == 0,
        "errors": errors,
        "github": {
            "repo_url": f"https://github.com/{github_owner}/{github_repo}",
            "release_url": gh_rel.get("html_url"),
            "tag_commit_sha": gh_tag_sha,
            "title": gh_rel.get("name"),
            "prerelease": bool(gh_rel.get("prerelease")),
        },
        "gitee": {
            "repo_url": f"https://gitee.com/{gitee_owner}/{gitee_repo}",
            "release_url": f"https://gitee.com/{gitee_owner}/{gitee_repo}/releases/tag/{tag}",
            "release_id": gt_rel.get("id"),
            "tag_commit_sha": gt_tag_sha,
            "title": gt_rel.get("name"),
            "prerelease": bool(gt_rel.get("prerelease")),
            "anonymous_repo_access": repo_anon,
            "anonymous_release_page_access": rel_anon,
        },
        "assets": asset_checks,
        "signature_verified": signature_verified if signed else None,
    }
    return report


def cmd_sync_from_github(args: argparse.Namespace) -> int:
    gitee_token = os.environ.get("GITEE_TOKEN", "").strip()
    if not gitee_token and not args.dry_run:
        raise ReleaseSyncError("GITEE_TOKEN environment variable is required for Gitee sync")
    github_token = os.environ.get("GITHUB_TOKEN", "").strip() or os.environ.get("GH_TOKEN", "").strip() or None

    progress(f"[1/6] Read GitHub release {args.tag}")
    gh_rel = fetch_github_release(args.github_owner, args.github_repo, args.tag, token=github_token)
    release_title = str(gh_rel.get("name") or f"RHODES-NAV {args.tag}")
    release_body = str(gh_rel.get("body") or "")
    prerelease = bool(gh_rel.get("prerelease"))
    target_commitish = str(gh_rel.get("target_commitish") or "main")

    assets = package_assets(gh_rel, args.tag)
    progress("[2/6] Download and validate Windows ZIP and checksum")
    with tempfile.TemporaryDirectory(prefix="rhodes_sync_") as td:
        tmp_dir = Path(td)
        local_files: list[Path] = []
        for asset in assets.values():
            name = str(asset["name"])
            progress(f"Check GitHub asset {name}")
            dl_url = str(asset["browser_download_url"])
            expected_size = int(asset.get("size") or 0)
            gh_digest_raw = str(asset.get("digest") or "")
            gh_sha = gh_digest_raw.split(":", 1)[1].lower() if gh_digest_raw.startswith("sha256:") else None

            dest = tmp_dir / name
            # Reuse local dist file if provided and matches exact size & SHA256
            reused = False
            if args.local_dist_dir and gh_sha:
                candidate = Path(args.local_dist_dir) / name
                if candidate.is_file() and candidate.stat().st_size == expected_size:
                    # Upload the same snapshot that passes digest and signature checks.
                    shutil.copyfile(candidate, dest)
                    reused = compute_sha256(dest) == gh_sha
            if not reused:
                dl_headers = {"Authorization": f"Bearer {github_token}"} if github_token else None
                dl_sha = download_url_to_file(dl_url, dest, headers=dl_headers)
                if dest.stat().st_size != expected_size:
                    raise ReleaseSyncError(
                        f"Downloaded asset size mismatch for {name}: got {dest.stat().st_size}, expected {expected_size}"
                    )
                if gh_sha and dl_sha != gh_sha:
                    raise ReleaseSyncError(
                        f"Downloaded asset SHA256 mismatch for {name}: got {dl_sha}, expected {gh_sha}"
                    )
            local_files.append(dest)

        by_name = {path.name: path for path in local_files}
        zip_name = f"RHODES_NAV_{args.tag}_win64.zip"
        verified_pair = verify_local_package_pair(by_name[zip_name], by_name[zip_name + ".sha256"])
        if len(assets) == 4:
            verify_signature(tmp_dir, args.tag)
        progress(f"[3/6] Push refs to Gitee, ZIP verified {verified_pair['zip_sha256']}")

        # Push branch (if requested) and tag to Gitee (strictly non-force)
        refspecs: list[str] = []
        if args.sync_branch:
            refspecs.append(f"refs/heads/{args.sync_branch}:refs/heads/{args.sync_branch}")
        refspecs.append(f"refs/tags/{args.tag}:refs/tags/{args.tag}")

        push_mode = args.gitee_push_mode
        if push_mode == "auto":
            push_mode = "https" if os.environ.get("GITHUB_ACTIONS") == "true" else "ssh"

        if push_mode == "https":
            gitee_url = f"https://gitee.com/{args.gitee_owner}/{args.gitee_repo}.git"
            git_push_non_force(
                remote_or_url=gitee_url,
                refspecs=refspecs,
                https_username=args.gitee_username or args.gitee_owner,
                https_token=gitee_token,
                dry_run=args.dry_run,
            )
        else:
            git_push_non_force(
                remote_or_url=args.gitee_remote,
                refspecs=refspecs,
                dry_run=args.dry_run,
            )

        if args.dry_run:
            print(
                json.dumps(
                    {
                        "dry_run": True,
                        "tag": args.tag,
                        "refspecs": refspecs,
                        "push_mode": push_mode,
                        "verified_pair": verified_pair,
                    },
                    indent=2,
                    ensure_ascii=False,
                )
            )
            return 0

        gt = GiteeClient(args.gitee_owner, args.gitee_repo, token=gitee_token)
        progress("[4/6] Synchronize Gitee release metadata")
        gt_rel, rel_action = retry(
            lambda: gt.upsert_release(
                tag_name=args.tag, name=release_title, body=release_body,
                target_commitish=target_commitish, prerelease=prerelease,
            ),
            "Gitee release upsert", attempts=2,
        )
        progress(f"[5/6] Check attachments on Gitee release {gt_rel['id']} ({rel_action})")
        attach_results = gt.sync_attachments_idempotent(
            int(gt_rel["id"]),
            local_files,
            replace_existing=args.replace_attachments,
        )

    for result in attach_results:
        progress(f"{result['name']}: {result['action']}")
    progress("[6/6] Verify tags, release notes and actual attachment downloads")
    report = verify_cross_platform(
        tag=args.tag,
        github_owner=args.github_owner,
        github_repo=args.github_repo,
        gitee_owner=args.gitee_owner,
        gitee_repo=args.gitee_repo,
        github_token=github_token,
        gitee_token=gitee_token,
        expected_zip_sha256=verified_pair["zip_sha256"],
        verify_gitee_auth_download=True,
    )
    report["sync_summary"] = {
        "release_action": rel_action,
        "attachments": attach_results,
    }
    print(json.dumps(report, indent=2, ensure_ascii=False))

    summary_file = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if summary_file:
        _write_github_step_summary(Path(summary_file), report)

    if not report["ok"]:
        raise ReleaseSyncError(f"Cross-platform verification failed: {report['errors']}")
    return 0


def _write_github_step_summary(path: Path, report: dict[str, Any]) -> None:
    lines = [
        f"## RHODES-NAV Gitee Mirror Sync (`{report['tag']}`)",
        "",
        f"- **Status**: {'PASS' if report['ok'] else 'FAIL'}",
        f"- **GitHub Tag SHA**: `{report['github']['tag_commit_sha']}`",
        f"- **Gitee Tag SHA**: `{report['gitee']['tag_commit_sha']}`",
        f"- **Gitee Release**: {report['gitee']['release_url']}",
    ]
    if report.get("signature_verified") is not None:
        status = "PASS" if report["signature_verified"] else "UNVERIFIED"
        lines.append(f"- **Public Ed25519 signature**: {status}")
    lines.extend([
        "",
        "| Asset | GitHub Size | Gitee Size | SHA256 Match | Anonymous Download |",
        "|---|---:|---:|:---:|---|",
    ])
    for a in report.get("assets", []):
        anon = a.get("anonymous_download_probe") or {}
        anon_desc = (
            "Login required"
            if anon.get("requires_login")
            else f"HTTP {anon.get('final_status') or anon.get('status')}"
        )
        lines.append(
            f"| `{a['name']}` | {a['github_size']} | {a['gitee_size']} | "
            f"{'YES' if a.get('sha256_match') else 'NO'} | {anon_desc} |"
        )
    if report.get("errors"):
        lines.extend(["", "### Errors"] + [f"- {e}" for e in report["errors"]])
    with path.open("a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def _upsert_github_release_cli(
    *,
    tag: str,
    title: str,
    notes_file: Path,
    prerelease: bool,
    files: list[Path],
    dry_run: bool = False,
) -> dict[str, Any]:
    """Create or update GitHub Release and upload assets idempotently via `gh` CLI."""
    if dry_run:
        return {"action": "dry_run", "tag": tag}

    check = _run_cmd(["gh", "release", "view", tag, "--json", "tagName,assets,isDraft"], check=False)
    existing_assets: dict[str, dict[str, Any]] = {}
    if check.returncode != 0:
        cmd = [
            "gh",
            "release",
            "create",
            tag,
            "--verify-tag",
            "--draft",
            "--title",
            title,
            "--notes-file",
            str(notes_file),
        ]
        _run_cmd(cmd)
        action = "created"
        draft = True
    else:
        data = json.loads(check.stdout or "{}")
        draft = data["isDraft"]
        for a in data.get("assets", []):
            existing_assets[str(a["name"])] = a
        action = "updated"

    uploaded: list[dict[str, Any]] = []
    for path in files:
        local_sha = compute_sha256(path)
        local_size = path.stat().st_size
        remote = existing_assets.get(path.name)
        remote_digest = str((remote or {}).get("digest") or "")
        remote_sha = remote_digest.split(":", 1)[1].lower() if remote_digest.startswith("sha256:") else None
        if remote and int(remote.get("size") or -1) == local_size and remote_sha == local_sha:
            uploaded.append({"name": path.name, "action": "skipped_identical"})
            continue
        _run_cmd(["gh", "release", "upload", tag, str(path), "--clobber"])
        uploaded.append({"name": path.name, "action": "uploaded"})
    # Publish the draft only after every required asset is uploaded.
    cmd = [
        "gh", "release", "edit", tag, "--title", title, "--notes-file", str(notes_file),
        f"--prerelease={'true' if prerelease else 'false'}",
    ]
    if draft:
        cmd.append("--draft=false")
        if not prerelease:
            cmd.append("--latest")
    _run_cmd(cmd)
    return {"action": action, "assets": uploaded}


def cmd_publish(args: argparse.Namespace) -> int:
    """End-to-end local dual-platform release publisher with single-platform retry."""
    tag = args.tag.strip()
    if not tag.startswith("v"):
        raise ReleaseSyncError(f"Tag must start with 'v' (e.g. v1.3.2-beta), got {tag!r}")

    if tag != update_release.TAG:
        raise ReleaseSyncError("The publish tag must match the source version")
    # Confirm local tag exists
    tag_check = _run_cmd(["git", "rev-parse", "-q", "--verify", f"refs/tags/{tag}"], check=False)
    if tag_check.returncode != 0:
        raise ReleaseSyncError(f"Local Git tag {tag!r} does not exist. Create annotated tag before publishing.")

    if not args.skip_tests:
        print("[1/6] Running full automated regression test suite...")
        _run_cmd([sys.executable, "-m", "unittest", "discover", "-s", "tests"], capture=False)
    else:
        print("[1/6] Skipping tests (--skip-tests).")

    if args.dist_dir and not args.skip_build:
        raise ReleaseSyncError("--dist-dir requires --skip-build to reuse the signed release")
    if not args.skip_build:
        print("[2/6] Building single audited Windows portable ZIP & SHA256...")
        _run_cmd([sys.executable, str(ROOT / "scripts" / "build_portable_release.py")], capture=False)
    else:
        print("[2/6] Skipping build (--skip-build); reusing existing dist artifacts.")

    dist = args.dist_dir or ROOT / "dist"
    zip_path = dist / update_release.filename(tag)
    sha_path = zip_path.with_suffix(".zip.sha256")
    print("[3/6] Verifying local ZIP and SHA256 pair...")
    pair_info = verify_local_package_pair(zip_path, sha_path)
    files = [zip_path.parent / name for name in update_release.asset_names(tag)]
    if len(files) == 4:
        verify_signature(zip_path.parent, tag)

    notes_path = Path(args.notes_file) if args.notes_file else None
    if notes_path and not notes_path.is_file():
        raise ReleaseSyncError(f"Release notes file not found: {notes_path}")

    refspecs: list[str] = []
    if args.sync_branch:
        refspecs.append(f"refs/heads/{args.sync_branch}:refs/heads/{args.sync_branch}")
    refspecs.append(f"refs/tags/{tag}:refs/tags/{tag}")

    if args.target in ("both", "github"):
        if not notes_path:
            raise ReleaseSyncError("--notes-file is required when publishing to GitHub")
        print("[4/6] Pushing branch/tag & publishing GitHub Release...")
        git_push_non_force(remote_or_url=args.github_remote, refspecs=refspecs, dry_run=args.dry_run)
        _upsert_github_release_cli(
            tag=tag,
            title=args.title or f"RHODES-NAV {tag}",
            notes_file=notes_path,
            prerelease=bool(args.prerelease),
            files=files,
            dry_run=args.dry_run,
        )

    if args.target in ("both", "gitee"):
        if args.gitee_via_actions:
            print("[5/6] Triggering GitHub Actions workflow for Gitee sync...")
            if not args.dry_run:
                _run_cmd(
                    [
                        "gh",
                        "workflow",
                        "run",
                        "sync-gitee-release.yml",
                        "-f",
                        f"tag_name={tag}",
                        "-f",
                        f"sync_branch={args.sync_branch or ''}",
                    ]
                )
        else:
            print("[5/6] Syncing branch/tag, Release & attachments directly to Gitee...")
            gitee_token = os.environ.get("GITEE_TOKEN", "").strip()
            if not gitee_token and not args.dry_run:
                raise ReleaseSyncError("GITEE_TOKEN env var is required for direct Gitee upload (or use --gitee-via-actions)")
            push_mode = args.gitee_push_mode
            if push_mode == "https":
                git_push_non_force(
                    remote_or_url=f"https://gitee.com/{args.gitee_owner}/{args.gitee_repo}.git",
                    refspecs=refspecs,
                    https_username=args.gitee_username or args.gitee_owner,
                    https_token=gitee_token,
                    dry_run=args.dry_run,
                )
            else:
                git_push_non_force(remote_or_url=args.gitee_remote, refspecs=refspecs, dry_run=args.dry_run)

            if not args.dry_run:
                body_text = notes_path.read_text(encoding="utf-8") if notes_path else ""
                title_text = args.title or f"RHODES-NAV {tag}"
                prerelease_flag = bool(args.prerelease)
                if not body_text:
                    gh_rel = fetch_github_release(args.github_owner, args.github_repo, tag)
                    body_text = str(gh_rel.get("body") or "")
                    title_text = args.title or str(gh_rel.get("name") or title_text)
                    prerelease_flag = bool(gh_rel.get("prerelease"))
                gt = GiteeClient(args.gitee_owner, args.gitee_repo, token=gitee_token)
                gt_rel, _ = gt.upsert_release(
                    tag_name=tag,
                    name=title_text,
                    body=body_text,
                    target_commitish=args.sync_branch or "main",
                    prerelease=prerelease_flag,
                )
                gt.sync_attachments_idempotent(int(gt_rel["id"]), files)

    if args.dry_run:
        print(json.dumps({"dry_run": True, "tag": tag, "target": args.target, "pair": pair_info}, indent=2))
        return 0

    if args.target == "both" and not args.gitee_via_actions:
        print("[6/6] Running cross-platform verification...")
        report = verify_cross_platform(
            tag=tag,
            github_owner=args.github_owner,
            github_repo=args.github_repo,
            gitee_owner=args.gitee_owner,
            gitee_repo=args.gitee_repo,
            gitee_token=os.environ.get("GITEE_TOKEN", "").strip() or None,
            expected_zip_sha256=pair_info["zip_sha256"],
        )
        print(json.dumps(report, indent=2, ensure_ascii=False))
        if not report["ok"]:
            raise ReleaseSyncError(f"Cross-platform verification failed: {report['errors']}")
    else:
        print("[6/6] Publish stage completed. Run `verify --tag <tag>` once Actions sync finishes.")
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    github_token = os.environ.get("GITHUB_TOKEN", "").strip() or os.environ.get("GH_TOKEN", "").strip() or None
    gitee_token = os.environ.get("GITEE_TOKEN", "").strip() or None
    report = verify_cross_platform(
        tag=args.tag,
        github_owner=args.github_owner,
        github_repo=args.github_repo,
        gitee_owner=args.gitee_owner,
        gitee_repo=args.gitee_repo,
        github_token=github_token,
        gitee_token=gitee_token,
        verify_gitee_auth_download=bool(gitee_token and not args.no_auth_download),
    )
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0 if report["ok"] else 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="RHODES-NAV Dual-Platform Release & Gitee Sync Tool")
    p.add_argument("--github-owner", default=DEFAULT_GITHUB_OWNER)
    p.add_argument("--github-repo", default=DEFAULT_GITHUB_REPO)
    p.add_argument("--gitee-owner", default=DEFAULT_GITEE_OWNER)
    p.add_argument("--gitee-repo", default=DEFAULT_GITEE_REPO)
    p.add_argument("--gitee-username", default="", help="Gitee username for HTTPS push (defaults to --gitee-owner)")

    sub = p.add_subparsers(dest="command", required=True)

    sp_sync = sub.add_parser("sync-from-github", help="Sync a published GitHub Release to Gitee")
    sp_sync.add_argument("--tag", required=True, help="Release tag name, e.g. v1.3.1-beta")
    sp_sync.add_argument("--sync-branch", default="main", help="Branch to fast-forward push (empty to skip)")
    sp_sync.add_argument("--gitee-remote", default="gitee", help="Local git remote name for SSH mode")
    sp_sync.add_argument("--gitee-push-mode", choices=("auto", "ssh", "https"), default="auto")
    sp_sync.add_argument("--local-dist-dir", default="", help="Optional local dist/ dir to reuse verified files")
    sp_sync.add_argument("--replace-attachments", action="store_true", help="Force re-upload existing attachments")
    sp_sync.add_argument("--dry-run", action="store_true")
    sp_sync.set_defaults(func=cmd_sync_from_github)

    sp_pub = sub.add_parser("publish", help="Build once and publish/retry Release on GitHub and/or Gitee")
    sp_pub.add_argument("--tag", required=True, help="Release tag name, e.g. v1.3.2-beta")
    sp_pub.add_argument("--title", default="", help="Release title")
    sp_pub.add_argument("--notes-file", default="", help="Path to Markdown release notes file")
    sp_pub.add_argument("--prerelease", action="store_true", help="Mark release as prerelease on both platforms")
    sp_pub.add_argument("--target", choices=("both", "github", "gitee"), default="both")
    sp_pub.add_argument("--sync-branch", default="main", help="Branch to push (empty to push tag only)")
    sp_pub.add_argument("--github-remote", default="origin")
    sp_pub.add_argument("--gitee-remote", default="gitee")
    sp_pub.add_argument("--gitee-push-mode", choices=("ssh", "https"), default="ssh")
    sp_pub.add_argument("--gitee-via-actions", action="store_true", help="Trigger GitHub Actions instead of direct Gitee upload")
    sp_pub.add_argument("--skip-tests", action="store_true")
    sp_pub.add_argument("--skip-build", action="store_true")
    sp_pub.add_argument("--dist-dir", type=Path, help="Existing signed package directory (with --skip-build)")
    sp_pub.add_argument("--dry-run", action="store_true")
    sp_pub.set_defaults(func=cmd_publish)

    sp_ver = sub.add_parser("verify", help="Verify GitHub & Gitee tag, release, attachment & anonymous download")
    sp_ver.add_argument("--tag", required=True)
    sp_ver.add_argument("--no-auth-download", action="store_true")
    sp_ver.set_defaults(func=cmd_verify)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (ReleaseSyncError, update_release.UpdateError) as exc:
        print(f"ERROR: {redact_secrets(str(exc))}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
