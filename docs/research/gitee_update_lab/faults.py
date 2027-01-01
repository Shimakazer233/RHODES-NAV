"""Offline fault injection at the HTTPS boundary, with one real old installation."""
import io
import json
import stat
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import gitee
import run
from portable import inventory, snapshot

TAG = "v1.4.0-beta"
NAME = f"RHODES_NAV_{TAG}_win64.zip"
SUM = (64 * "0" + "  " + NAME).encode()


def row(*names):
    return dict(tag_name=TAG, prerelease=False, assets=[
        dict(name=n, browser_download_url=gitee.DOWNLOAD + TAG + "/" + n) for n in names
    ])


def response(data=b"", status=200, content="application/octet-stream", **headers):
    headers.setdefault("Content-Type", content)
    headers.setdefault("Content-Length", str(len(data)))
    return Mock(status=status, getheader=headers.get, read=io.BytesIO(data).read)


def listing(*names):
    return response(json.dumps([row(*names)]).encode(), content="application/json")


class Offline(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        run.LAB.mkdir(exist_ok=True)
        if run.LAB.resolve() != run.LAB:
            raise RuntimeError("隔离目录不可重定向")
        cls.folder = Path(tempfile.mkdtemp(prefix="offline-", dir=run.LAB))
        print(cls.folder)
        cls.app, cls.old, _, cls.before = run.prepare(cls.folder, run.OLD)

    @classmethod
    def tearDownClass(cls):
        run.verify_old(cls.app, cls.old, cls.before)

    def tearDown(self):
        self.assertEqual(snapshot(self.app), self.before)
        self.assertFalse((self.folder / "stage").exists())
        self.assertFalse((self.folder / "backup").exists())
        download = self.folder / ("download-" + TAG)
        if download.exists():
            self.assertFalse(list(download.glob("*.part")))
            self.assertFalse((download / NAME).exists())
            download.rename(self.folder / self._testMethodName)

    def failure(self, pattern, *responses, exception=gitee.CheckFailed):
        with patch("gitee.http.client.HTTPSConnection") as conn, patch("gitee.time.sleep"):
            replies = list(responses)
            if isinstance(replies[0], Mock) and replies[0].getheader("Content-Type") == "application/json":
                tags = json.dumps([{"name": TAG}]).encode()
                replies.insert(1, response(tags, content="application/json"))
            conn.return_value.getresponse.side_effect = replies
            with self.assertRaisesRegex(exception, pattern):
                run.check(self.app, self.old)
            self.assertEqual(conn.call_count, len(replies))

    def test_versions(self):
        v = gitee.version
        self.assertEqual(v("v1.9.0-Beta"), v("1.9-beta"))
        self.assertLess(v("1.9"), v("v1.10.0-beta"))
        self.assertLess(v("1.10-beta"), v("1.10"))
        valid = row(NAME, NAME + ".sha256", TAG + ".zip", NAME.replace("win64", "arm64"))
        older = dict(tag_name=self.old, created_at="2099")
        self.assertEqual(gitee.choose(self.old, [valid, older], [])[1], NAME)
        self.assertIsNone(gitee.choose(TAG, [valid], []))

    def test_tag_only(self):
        older = json.dumps([dict(tag_name=self.old)]).encode()
        self.failure("只有标签", response(older, content="application/json"), exception=gitee.Pending)

    def test_missing_zip(self):
        self.failure("缺少", listing(TAG + ".zip", NAME + ".sha256",
                                   NAME.replace("win64", "win32")), exception=gitee.Pending)

    def test_missing_checksum(self):
        self.failure("缺少", listing(NAME), exception=gitee.Pending)

    def test_not_synced(self):
        self.failure("404", listing(NAME, NAME + ".sha256"), response(SUM),
                     response(status=404), exception=gitee.Pending)

    def test_timeout(self):
        self.failure("TimeoutError", TimeoutError(), TimeoutError())

    def test_limit(self):
        self.failure("429", response(status=429))

    def test_html(self):
        self.failure("网页", listing(NAME, NAME + ".sha256"), response(SUM),
                     response(b"<html>login</html>"))

    def test_login_redirect(self):
        self.failure("登录", listing(NAME, NAME + ".sha256"),
                     response(status=302, Location="/login"))

    def test_unverified_host(self):
        self.failure("未核实", listing(NAME, NAME + ".sha256"),
                     response(status=302, Location="https://invalid.example/package"))

    def test_truncated(self):
        def truncated():
            return response(b"PK\x03\x04cut", **{"Content-Length": "100"})

        self.failure("下载中断", listing(NAME, NAME + ".sha256"), response(SUM),
                     truncated(), truncated())

    def test_bad_hash(self):
        self.failure("SHA-256", listing(NAME, NAME + ".sha256"), response(SUM),
                     response(b"PK\x03\x04damaged"))

    def test_wrong_filename(self):
        self.failure("名称错误", listing(NAME, NAME + ".sha256"), response(SUM + b".src"))

    def test_zip_guards(self):
        for name in ("../escape", "x:stream", "NUL.txt", "x\\y", "/root", "link", "bomb"):
            item = zipfile.ZipInfo("root/" + name)
            item.external_attr = stat.S_IFLNK << 16 if name == "link" else 0
            if name == "bomb":
                item.file_size = 65536
                item.compress_size = 1
            with self.subTest(name=name), self.assertRaises(gitee.CheckFailed):
                inventory(Mock(filelist=[item]), "root")


if __name__ == "__main__":
    unittest.main(verbosity=2)
