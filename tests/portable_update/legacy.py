"""Explicit online acceptance of a historical, unsigned Gitee release. No execution."""
import sys
import tempfile
import time
from pathlib import Path
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from ets2_greenlight.update_client import Client, DOWNLOAD, attachments, select
from ets2_greenlight.update_release import IntegrityError, MAX_ZIP, digest, filename, version

client = Client()
local = "v1.3.3-beta"
row = select(local, client.listing("releases"), client.listing("tags"))
tag = row["tag_name"]
assert version(tag) > version(local)
print(local, "->", tag)
try:
    attachments(row)
except IntegrityError as exc:
    assert "缺少可信签名" in str(exc)
    print("installation refused:", exc)
else:
    raise AssertionError("Expected a historical unsigned release")
folder = Path(tempfile.mkdtemp(dir=sys.argv[1], prefix="historical-"))
archive = folder / filename(tag)
url = DOWNLOAD + tag + "/" + archive.name
check = client.get(url + ".sha256", 4096, "checksum")
start = time.monotonic()
with archive.open("xb") as out:
    client.get(url, MAX_ZIP, "zip", out)
print(archive.name, archive.stat().st_size, digest(archive), round(time.monotonic() - start, 3))
assert check.split() == [digest(archive).upper().encode(), archive.name.encode()]
assert digest(archive) == "e1c00408f4a3fa30517525ac10bae653e4a0599333c6491fbc957056f234ff9e"
with zipfile.ZipFile(archive) as package:
    assert package.testzip() is None
    print("CRC OK", len(package.namelist()))
