"""Publisher-only storage. Never imported by the app, builder or sync workflow."""
from __future__ import annotations

import os
from pathlib import Path
import re
import stat

import ntsecuritycon
import pywintypes
import win32api
import win32con
import win32crypt
import win32file
import win32security as security
from win32com.shell import shell, shellcon
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat

NO_UI = 1  # CRYPTPROTECT_UI_FORBIDDEN, user scope (no LOCAL_MACHINE flag)


def current_sid():
    token = security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    try:
        return security.GetTokenInformation(token, security.TokenUser)[0]
    finally:
        token.Close()


def check_private(path, sid):
    if path.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError("签名目录或文件不能是链接")
    descriptor = security.GetNamedSecurityInfo(
        str(path), security.SE_FILE_OBJECT, security.DACL_SECURITY_INFORMATION
    )
    acl = descriptor.GetSecurityDescriptorDacl()
    if not acl or acl.GetAceCount() != 1 or acl.GetAce(0)[2] != sid:
        raise PermissionError("签名存储仅允许当前账户访问")


def store_path(key_id, *, create=False):
    if not re.fullmatch("[a-z0-9-]{1,64}", key_id):
        raise ValueError("密钥 ID 无效")
    base = Path(shell.SHGetFolderPath(0, shellcon.CSIDL_LOCAL_APPDATA, 0, 0))
    folder = base / "RHODES-NAV-Signing"
    if folder.resolve().is_relative_to(Path(__file__).resolve().parents[1]):
        raise ValueError("请将密钥保存在仓库之外")
    sid = current_sid()
    if create and not folder.exists():
        acl = security.ACL()
        inherit = security.OBJECT_INHERIT_ACE | security.CONTAINER_INHERIT_ACE
        acl.AddAccessAllowedAceEx(security.ACL_REVISION, inherit, ntsecuritycon.FILE_ALL_ACCESS, sid)
        descriptor = security.SECURITY_DESCRIPTOR()
        descriptor.SetSecurityDescriptorDacl(True, acl, False)
        protected = security.SE_DACL_PROTECTED
        descriptor.SetSecurityDescriptorControl(protected, protected)
        attrs = pywintypes.SECURITY_ATTRIBUTES()
        attrs.SECURITY_DESCRIPTOR = descriptor
        win32file.CreateDirectory(str(folder), attrs)
    check_private(folder, sid)
    return folder / (key_id + ".dpapi")


def load(key_id, *, recovery=False):
    path = store_path(key_id)
    if recovery:
        path = path.with_suffix(".recovery.dpapi")
    check_private(path, current_sid())
    description, raw = win32crypt.CryptUnprotectData(path.read_bytes(), None, None, None, NO_UI)
    if description != key_id:
        raise ValueError("本机密钥 ID 不匹配")
    return Ed25519PrivateKey.from_private_bytes(raw)


def store(key_id, key):
    path = store_path(key_id, create=True)
    backup = path.with_suffix(".recovery.dpapi")
    if path.exists() or backup.exists():
        raise FileExistsError("同名签名密钥或恢复副本已存在，禁止覆盖")
    raw = key.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
    for target in (path, backup):
        protected = win32crypt.CryptProtectData(raw, key_id, None, None, None, NO_UI)
        with target.open("xb") as stream:
            stream.write(protected)
            stream.flush()
            os.fsync(stream.fileno())
    for recovery in (False, True):
        loaded = load(key_id, recovery=recovery)
        if loaded.public_key() != key.public_key():
            raise ValueError("本机密钥回读校验失败")
