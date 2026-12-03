"""Validates the checksummed Cargo.lock and Cargo.toml exposed by @nodejs_crates_26_13_0."""

from __future__ import annotations

import argparse
from pathlib import Path
import re
import tomllib

_CRATES_IO_SOURCE = "registry+https://github.com/rust-lang/crates.io-index"
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--crates-lock", required=True, type=Path)
    parser.add_argument("--crates-manifest", required=True, type=Path)
    parser.add_argument("--upstream-lock", required=True, type=Path)
    arguments = parser.parse_args()

    crates_lock_text = arguments.crates_lock.read_text(encoding="utf-8")
    upstream_lock_text = arguments.upstream_lock.read_text(encoding="utf-8")
    manifest_text = arguments.crates_manifest.read_text(encoding="utf-8")

    # Stripping checksum lines from the exposed Cargo.lock must reproduce upstream verbatim.
    stripped_lines = [
        line
        for line in crates_lock_text.splitlines()
        if not line.startswith("checksum = ")
    ]
    assert stripped_lines == upstream_lock_text.splitlines(), (
        "Exposed Cargo.lock differs from upstream deps/crates/Cargo.lock after stripping checksums"
    )

    lockfile = tomllib.loads(crates_lock_text)
    packages = lockfile.get("package", [])
    assert packages, "Cargo.lock must contain [[package]] entries"

    registry_packages: set[str] = set()
    for package in packages:
        name = package["name"]
        version = package["version"]
        source = package.get("source")
        checksum = package.get("checksum")
        if source is None:
            assert checksum is None, f"Local package {name} {version} unexpectedly has checksum"
            continue
        assert source == _CRATES_IO_SOURCE, f"Unexpected source for {name} {version}: {source}"
        assert isinstance(checksum, str) and _SHA256_RE.match(checksum), (
            f"Missing or invalid SHA-256 checksum for {name} {version}: {checksum!r}"
        )
        registry_packages.add(name)

    assert "temporal_capi" in registry_packages, "Expected temporal_capi in crates.io packages"
    assert "temporal_rs" in registry_packages, "Expected temporal_rs in crates.io packages"

    manifest = tomllib.loads(manifest_text)
    assert "patch" not in manifest, (
        "Exposed Cargo.toml must not inject [patch.crates-io] local vendor patches"
    )


if __name__ == "__main__":
    main()
