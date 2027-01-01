"""Gitee protocol, release trust, file handling and rollback regressions."""
import hashlib
import io
import json
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
import zipfile

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from ets2_greenlight import update_client as client
from ets2_greenlight import update_install as install
from ets2_greenlight import update_package as package
from ets2_greenlight import update_release as release

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import release_dual_platform as publisher
import sign_release

TAG = release.TAG
NAME = release.filename(TAG)
OLD = "v1.4.0-beta"
PAYLOAD = b"PK\x03\x04data"


def row(tag=TAG):
    return dict(tag_name=tag, body="<b>hello</b>", prerelease=False, assets=[
        dict(name=name, browser_download_url=client.DOWNLOAD + tag + "/" + name, size=20)
        for name in release.asset_names(tag)
    ])


def response(data=b"", status=200, **headers):
    headers.setdefault("Content-Type", "application/octet-stream")
    headers.setdefault("Content-Length", str(len(data)))
    return Mock(status=status, getheader=headers.get, read=io.BytesIO(data).read)


class UpdaterTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.key = Ed25519PrivateKey.generate()
        trust = patch.object(release, "TRUSTED_KEYS", {"lab": sign_release.public_hex(self.key)})
        trust.start()
        self.addCleanup(trust.stop)
        self.sha = hashlib.sha256(PAYLOAD).hexdigest()
        self.info = release.manifest(TAG, "lab", len(PAYLOAD), self.sha)
        self.raw = release.encode(self.info)
        self.sig = self.key.sign(self.raw)
        self.offer = client.Offer(TAG, "", len(PAYLOAD), self.raw, self.sig)
        self.check = f"{self.sha}  {NAME}\n".encode()
        self.api = client.Client()
        self.api.cancel.wait = Mock()

    def download(self, *responses):
        with patch.object(client, "TAG", OLD), patch("http.client.HTTPSConnection") as conn:
            conn.return_value.getresponse.side_effect = responses
            try:
                self.api.download(self.offer, self.work)
            finally:
                self.assertFalse(list(self.work.glob("*.part")))
                self.assertEqual(conn.call_count, len(responses))

    def test_versions(self):
        v = release.version
        self.assertEqual(v("v1.9.0-Beta"), v("1.9-beta"))
        self.assertLess(v("1.9"), v("v1.10.0-beta"))
        self.assertLess(v("1.10-beta"), v("1.10"))
        self.assertLess(v("1.5.0-beta.1"), v("1.5.0-beta.2"))
        with self.assertRaises(release.UpdateError):
            v("1.5.0-unknown")
        self.assertEqual(client.select(OLD, [row(), row(OLD)], [])["tag_name"], TAG)
        with self.assertRaises(release.UpdateError):
            client.select(OLD, [row(), row()], [])

    def test_tag_only(self):
        with self.assertRaises(release.Pending):
            client.select(OLD, [row(OLD)], [{"name": TAG}])

    def test_missing_zip(self):
        entry = row()
        entry["assets"][1]["name"] = TAG + ".zip"
        entry["assets"].append({"name": NAME.replace("win64", "arm64")})
        with self.assertRaises(release.Pending):
            client.attachments(entry)

    def test_missing_checksum(self):
        entry = row()
        entry["assets"].pop(0)
        with self.assertRaises(release.Pending):
            client.attachments(entry)

    def test_not_synced(self):
        with self.assertRaises(release.Pending):
            self.download(response(self.check), response(status=404))

    def test_timeout(self):
        with self.assertRaisesRegex(release.UpdateError, "超时"):
            self.download(TimeoutError(), TimeoutError())

    def test_limit(self):
        with self.assertRaisesRegex(release.UpdateError, "限流"):
            self.download(response(status=429))

    def test_html(self):
        with self.assertRaises(release.IntegrityError):
            self.download(response(self.check), response(b"<html>"))

    def test_login_redirect(self):
        with self.assertRaises(release.IntegrityError):
            self.download(response(status=302, Location="/login"))

    def test_unverified_host(self):
        with self.assertRaises(release.IntegrityError):
            self.download(response(status=302, Location="https://other.example/file"))

    def test_truncated(self):
        with self.assertRaisesRegex(release.UpdateError, "中断"):
            self.download(response(self.check), *[response(PAYLOAD[:4], **{"Content-Length": "8"})
                                                   for _ in range(2)])

    def test_bad_hash(self):
        with self.assertRaisesRegex(release.IntegrityError, "SHA-256"):
            self.download(response(self.check), response(PAYLOAD[:-1] + b"X"))

    def test_wrong_filename(self):
        with self.assertRaises(release.IntegrityError):
            self.download(response(self.check + b".src"))

    def test_zip_guards(self):
        for name in ("../escape", "x:stream", "NUL.txt", "x\\y", "/root", "link", "bomb"):
            item = zipfile.ZipInfo("root/" + name)
            item.external_attr = stat.S_IFLNK << 16 if name == "link" else 0
            if name == "bomb":
                item.file_size, item.compress_size = 65536, 1
            with self.subTest(name=name), self.assertRaises(release.IntegrityError):
                package.inventory(Mock(filelist=[item]), "root")
        items = [zipfile.ZipInfo("root/" + x) for x in ("readme", "README")]
        with self.assertRaises(release.IntegrityError):
            package.inventory(Mock(filelist=items), "root")

    def test_manifest_and_signature_bound_to_target(self):
        release.verify_manifest(self.raw, self.sig, TAG)
        for field, value in (("project", "other"), ("platform", "arm64"), ("format", 2),
                             ("filename", "other.zip"), ("version", OLD), ("key_id", "unknown")):
            raw = release.encode(dict(self.info, **{field: value}))
            with self.subTest(field=field), self.assertRaises(release.IntegrityError):
                release.verify_manifest(raw, self.key.sign(raw), TAG)
        with self.assertRaises(release.IntegrityError):
            release.verify_manifest(self.raw, Ed25519PrivateKey.generate().sign(self.raw), TAG)
        with patch.object(release, "TRUSTED_KEYS", {}), self.assertRaises(release.IntegrityError):
            release.verify_manifest(self.raw, self.sig, TAG)

    def test_unsigned_legacy_and_incomplete_new(self):
        with self.assertRaises(release.IntegrityError):
            client.attachments(row(OLD))
        latest = row()
        latest["assets"].pop()
        with self.assertRaises(release.Pending):
            client.attachments(latest)
        with self.assertRaises(publisher.ReleaseSyncError):
            publisher.package_assets(latest, TAG)

    def test_signed_download_and_no_downgrade(self):
        self.download(response(self.check), response(PAYLOAD))
        self.assertEqual(release.verify_files(self.work, TAG).read_bytes(), PAYLOAD)
        with self.assertRaises(release.IntegrityError):
            self.api.download(self.offer, self.work)

    def test_pagination(self):
        with patch.object(self.api, "get", side_effect=[json.dumps([{}]*100), "[{}]"]) as get:
            self.assertEqual(len(self.api.listing("releases")), 101)
            self.assertIn("page=2", get.call_args.args[0])

    def test_offline_same_or_older_no_attachments(self):
        for tag in (OLD, TAG):
            with patch.object(self.api, "listing", side_effect=[[row(tag)], []]), \
                    patch.object(self.api, "get") as get:
                self.assertEqual(self.api.check(), (tag, None))
                get.assert_not_called()

    def test_no_space(self):
        with patch.object(package.shutil, "disk_usage", return_value=Mock(free=0)), \
                self.assertRaisesRegex(release.UpdateError, "空间"):
            package.space(self.work)

    def test_cancel(self):
        self.api.cancel.set()
        with self.assertRaisesRegex(release.UpdateError, "取消"):
            self.download()

    def test_unsafe_root(self):
        with self.assertRaises(release.IntegrityError):
            install.validate_root(Path(self.work.anchor))

    def test_gitee_diagnostic_redaction(self):
        from ets2_greenlight.diagnostics import sanitize_text
        text = sanitize_text("GET https://foruda.gitee.com/attach_file/item?signature=marker_private")
        self.assertNotIn("marker_private", text)
        self.assertNotIn("signature", text)

    def test_startup_disabled_and_daily(self):
        from ets2_greenlight.update_ui import Updates
        window = Mock()
        with patch("ets2_greenlight.update_ui.tk.BooleanVar") as flag, \
                patch("ets2_greenlight.update_ui.read") as read, \
                patch("ets2_greenlight.update_ui.time.time", return_value=100000):
            for enabled, last, calls in ((False, 0, 0), (True, 99999, 0), (True, 0, 1)):
                window.root.after.reset_mock()
                read.return_value = dict(auto=enabled, last=last, skip="")
                flag.return_value.get.return_value = enabled
                Updates(window, Mock())
                self.assertEqual(window.root.after.call_count, calls)

    def test_close_cancels_and_no_duplicate_check(self):
        from ets2_greenlight.update_ui import Updates
        with patch("ets2_greenlight.update_ui.tk.BooleanVar"), \
                patch("ets2_greenlight.update_ui.read", side_effect=FileNotFoundError):
            ui = Updates(Mock(), Mock())
        ui.panel = Mock()
        ui.busy = True
        with patch.object(ui, "start") as start:
            ui.check()
            start.assert_not_called()
        ui.close()
        self.assertTrue(ui.cancel.is_set())
        self.assertIsNone(ui.panel)

    def test_publish_four_assets(self):
        self.assertEqual(len(publisher.package_assets(row(), TAG)), 4)
        self.assertEqual(len(publisher.package_assets(row(OLD), OLD)), 2)
        paths = [self.work / name for name in release.asset_names(TAG)]
        for path in paths:
            path.write_bytes(b"fixture")
        with patch.object(publisher, "_run_cmd") as run:
            run.return_value.returncode = 1
            publisher._upsert_github_release_cli(tag=TAG, title="fixture", files=paths,
                                                notes_file=self.work / "notes", prerelease=False)
            self.assertEqual([call.args[0][2] for call in run.call_args_list],
                             ["view", "create"] + ["upload"]*4 + ["edit"])

    def test_four_anonymous_verifications(self):
        archive = self.work / NAME
        with zipfile.ZipFile(archive, "w") as z:
            z.writestr(archive.stem + "/release-files.json", json.dumps(dict(
                project="RHODES-NAV", version=TAG, signing_key="lab", trusted_keys=release.TRUSTED_KEYS,
            )))
        sha = release.digest(archive)
        raw = release.encode(release.manifest(TAG, "lab", archive.stat().st_size, sha))
        assets = {NAME: archive.read_bytes(), NAME + ".manifest.json": raw,
                  NAME + ".sig": self.key.sign(raw), NAME + ".sha256": f"{sha}  {NAME}".encode()}
        entry = row()

        def public_get(url, *, save_to=None, **kwargs):
            if save_to is None:
                return dict(status=200)
            data = assets[save_to.name]
            save_to.write_bytes(data)
            return dict(status=200, downloaded_bytes=len(data), sha256=hashlib.sha256(data).hexdigest())

        def verify():
            for asset in entry["assets"]:
                data = assets[asset["name"]]
                asset.update(size=len(data), digest="sha256:" + hashlib.sha256(data).hexdigest())
            return publisher.verify_cross_platform(tag=TAG, github_owner="o", github_repo="r",
                                                   gitee_owner="o", gitee_repo="r")

        with patch.object(publisher, "fetch_github_release", return_value=entry), \
                patch.object(publisher, "get_remote_tag_sha", return_value="abc"), \
                patch.object(publisher.GiteeClient, "get_release_by_tag", return_value=dict(entry, id=1)), \
                patch.object(publisher.GiteeClient, "list_attach_files", return_value=entry["assets"]), \
                patch.object(publisher, "probe_anonymous_url", side_effect=public_get) as probe:
            result = verify()
            self.assertTrue(result["ok"])
            self.assertTrue(result["signature_verified"])
            self.assertEqual(probe.call_count, 6)
            # Matching platform digests alone cannot authenticate a substituted signature.
            assets[NAME + ".sig"] = Ed25519PrivateKey.generate().sign(raw)
            result = verify()
            self.assertFalse(result["ok"])
            self.assertFalse(result["signature_verified"])
