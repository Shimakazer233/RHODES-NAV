from __future__ import annotations

import hashlib
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import release_dual_platform as rdp  # noqa: E402


class TestReleaseDualPlatform(unittest.TestCase):
    def test_verify_local_package_pair_ok_and_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            zip_file = d / "RHODES_NAV_v1.3.1-beta_win64.zip"
            zip_file.write_bytes(b"PK\x03\x04dummy-zip-payload")
            digest = hashlib.sha256(zip_file.read_bytes()).hexdigest()
            sha_file = d / "RHODES_NAV_v1.3.1-beta_win64.zip.sha256"
            sha_file.write_text(f"{digest}  {zip_file.name}\n", encoding="utf-8")

            info = rdp.verify_local_package_pair(zip_file, sha_file)
            self.assertEqual(info["zip_sha256"], digest)
            self.assertEqual(info["zip_size"], len(b"PK\x03\x04dummy-zip-payload"))

            # Tamper with ZIP -> must raise
            zip_file.write_bytes(b"PK\x03\x04tampered")
            with self.assertRaises(rdp.ReleaseSyncError):
                rdp.verify_local_package_pair(zip_file, sha_file)

    def test_redact_secrets_masks_tokens_and_query_params(self) -> None:
        tok = "super_secret_gitee_token_987654"
        msg = f"Failed https://gitee.com/api/v5/test?access_token={tok}&foo=1 token={tok}"
        redacted = rdp.redact_secrets(msg, [tok])
        self.assertNotIn(tok, redacted)
        self.assertIn("***REDACTED***", redacted)

    def test_git_push_non_force_rejects_force_or_delete_or_url_creds(self) -> None:
        with self.assertRaises(rdp.ReleaseSyncError):
            rdp.git_push_non_force(remote_or_url="gitee", refspecs=["+refs/heads/main:refs/heads/main"], dry_run=True)
        with self.assertRaises(rdp.ReleaseSyncError):
            rdp.git_push_non_force(remote_or_url="gitee", refspecs=[":refs/heads/main"], dry_run=True)
        with self.assertRaises(rdp.ReleaseSyncError):
            rdp.git_push_non_force(
                remote_or_url="https://user:secret@gitee.com/Shimakazer233/RHODES-NAV.git",
                refspecs=["refs/heads/main:refs/heads/main"],
                https_username="user",
                https_token="secret",
                dry_run=True,
            )
        cmd = rdp.git_push_non_force(
            remote_or_url="gitee",
            refspecs=["refs/heads/main:refs/heads/main", "refs/tags/v1.3.1-beta:refs/tags/v1.3.1-beta"],
            dry_run=True,
        )
        self.assertNotIn("--force", cmd)
        self.assertNotIn("-f", cmd)

    def test_gitee_upsert_release_idempotent_create_and_update(self) -> None:
        client = rdp.GiteeClient("Shimakazer233", "RHODES-NAV", token="dummy_token_123456")

        # Case 0: Gitee returns HTTP 200 with null/empty body when tag has no release yet
        with mock.patch.object(rdp, "_http_json", return_value=(200, None)):
            self.assertIsNone(client.get_release_by_tag("v1.3.2-beta"))
            self.assertEqual(client.list_attach_files(42), [])

        # Case 1: Release does not exist -> POST create
        with mock.patch.object(client, "get_release_by_tag", return_value=None), mock.patch.object(
            rdp, "_http_json", return_value=(201, {"id": 42, "tag_name": "v1.3.1-beta"})
        ) as m_http:
            rel, action = client.upsert_release(
                tag_name="v1.3.1-beta",
                name="Title",
                body="Notes",
                target_commitish="main",
                prerelease=False,
            )
            self.assertEqual(action, "created")
            self.assertEqual(rel["id"], 42)
            self.assertEqual(m_http.call_args[0][0], "POST")

        # Case 2: Release already exists -> PATCH update (never duplicates)
        with mock.patch.object(
            client, "get_release_by_tag", return_value={"id": 42, "tag_name": "v1.3.1-beta"}
        ), mock.patch.object(
            rdp, "_http_json", return_value=(200, {"id": 42, "tag_name": "v1.3.1-beta"})
        ) as m_http:
            rel, action = client.upsert_release(
                tag_name="v1.3.1-beta",
                name="Title Updated",
                body="Notes Updated",
                target_commitish="main",
                prerelease=True,
            )
            self.assertEqual(action, "updated")
            self.assertEqual(rel["id"], 42)
            self.assertEqual(m_http.call_args[0][0], "PATCH")

    def test_gitee_sync_attachments_idempotent_skip_and_replace(self) -> None:
        client = rdp.GiteeClient("Shimakazer233", "RHODES-NAV", token="dummy_token_123456")
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            f_same = d / "same.sha256"
            f_same.write_bytes(b"1234567890")
            f_changed = d / "app.zip"
            f_changed.write_bytes(b"0123456789abcdef")

            existing = [
                {"id": 101, "name": "same.sha256", "size": 10},
                {"id": 102, "name": "app.zip", "size": 999},  # size mismatch
            ]
            with mock.patch.object(client, "list_attach_files", return_value=existing), mock.patch.object(
                client, "delete_attach_file"
            ) as m_del, mock.patch.object(
                client, "upload_attach_file", return_value={"id": 202, "name": "app.zip", "size": 16}
            ) as m_up:
                res = client.sync_attachments_idempotent(42, [f_same, f_changed])

            self.assertEqual(res[0]["action"], "skipped_identical_size")
            self.assertEqual(res[1]["action"], "replaced")
            m_del.assert_called_once_with(42, 102)
            m_up.assert_called_once_with(42, f_changed)


if __name__ == "__main__":
    unittest.main()
