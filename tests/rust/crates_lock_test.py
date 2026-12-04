"""Validates @nodejs_crates_26_13_0 Cargo.lock and Cargo.toml."""

from pathlib import Path
import re
import sys
import tomllib

_CRATES_IO_SOURCE = "registry+https://github.com/rust-lang/crates.io-index"
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def main() -> None:
    crates_lock_path, crates_manifest_path, upstream_lock_path = (
        Path(arg) for arg in sys.argv[1:]
    )
    crates_lock = crates_lock_path.read_text(encoding="utf-8")
    upstream_lock = upstream_lock_path.read_text(encoding="utf-8")
    manifest = tomllib.loads(crates_manifest_path.read_text(encoding="utf-8"))

    stripped = [
        line for line in crates_lock.splitlines() if not line.startswith("checksum = ")
    ]
    assert stripped == upstream_lock.splitlines()
    assert "patch" not in manifest

    registry_packages = set()
    for package in tomllib.loads(crates_lock)["package"]:
        source = package.get("source")
        checksum = package.get("checksum")
        if source is None:
            assert checksum is None, package
            continue
        assert source == _CRATES_IO_SOURCE, package
        assert isinstance(checksum, str) and _SHA256_RE.fullmatch(checksum), package
        registry_packages.add(package["name"])

    assert {"temporal_capi", "temporal_rs"} <= registry_packages


if __name__ == "__main__":
    main()
