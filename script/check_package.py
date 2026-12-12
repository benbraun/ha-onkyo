"""Check the HACS layout and the exact aioonkyo sources included in the release."""

from hashlib import sha256
import json
from pathlib import Path
import struct
import tomllib

ROOT = Path(__file__).resolve().parents[1]
# benbraun/aioonkyo at 90a8cd487bef29ec623187493b3de8cc2498be6e, including LICENCE
VENDOR_HASH = "3e1e9b7ab7b181db3aa6600d997d4ad3c5e6ba325c2000629ae492ab1854525d"


def main() -> None:
    """Fail before publishing a package with missing files or mismatched versions."""
    (manifest_file,) = (ROOT / "custom_components").glob("*/manifest.json")
    component = manifest_file.parent
    manifest = json.loads(manifest_file.read_text())
    hacs = json.loads((ROOT / "hacs.json").read_text())
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    assert manifest["version"] == project["version"]
    assert manifest["domain"] == component.name
    assert manifest["name"] == hacs["name"]
    assert not manifest.get("requirements")
    for file, size in (("icon.png", 256), ("icon@2x.png", 512)):
        icon = (component / "brand" / file).read_bytes()
        assert struct.unpack(">II", icon[16:24]) == (size, size)
    vendor = component / "_vendor" / "aioonkyo"
    digest = sha256()
    for path in sorted(vendor.rglob("*"), key=lambda p: p.as_posix()):
        if not path.is_file() or "__pycache__" in path.parts:
            continue
        checksum = sha256(path.read_bytes()).hexdigest()
        digest.update(f"{checksum}  ./{path.relative_to(vendor).as_posix()}\n".encode())
    assert digest.hexdigest() == VENDOR_HASH, "Check the bundled aioonkyo source"
    print(f"Verified {manifest['domain']} {manifest['version']} and aioonkyo")


if __name__ == "__main__":
    main()
