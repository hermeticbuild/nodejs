#!/usr/bin/env python3

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import json
import os
from pathlib import Path
import re
import tarfile
import tomllib
from urllib.request import Request, urlopen


_OUTPUT_PATH = "nodejs/private/overlays/crates/Cargo.lock"
_CRATES_IO_SOURCE = "registry+https://github.com/rust-lang/crates.io-index"
_CRATES_IO_SOURCE_LINE = f'source = "{_CRATES_IO_SOURCE}"'
_IGNORED_VENDOR_FILES = frozenset({".cargo-checksum.json", "OWNERS"})
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _sparse_index_url(name: str) -> str:
    lower = name.lower()
    if len(lower) <= 2:
        path = f"{len(lower)}/{lower}"
    elif len(lower) == 3:
        path = f"3/{lower[0]}/{lower}"
    else:
        path = f"{lower[:2]}/{lower[2:4]}/{lower}"
    return f"https://index.crates.io/{path}"


def _fetch(url: str) -> bytes:
    request = Request(url, headers={"User-Agent": "hermeticbuild-nodejs"})
    with urlopen(request, timeout=60) as response:
        return response.read()


def _index_vendor_crates(vendor_dir: Path) -> dict[tuple[str, str], Path]:
    vendored: dict[tuple[str, str], Path] = {}
    for manifest in sorted(vendor_dir.glob("*/Cargo.toml")):
        package = tomllib.loads(manifest.read_text(encoding="utf-8"))["package"]
        key = (package["name"], package["version"])
        if key in vendored:
            raise ValueError(f"Duplicate vendored crate {key}")
        vendored[key] = manifest.parent
    if not vendored:
        raise ValueError(f"No vendored crates found in {vendor_dir}")
    return vendored


def _read_vendor_files(crate_dir: Path) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    for path in crate_dir.rglob("*"):
        if path.is_dir():
            continue
        rel = path.relative_to(crate_dir).as_posix()
        if rel not in _IGNORED_VENDOR_FILES:
            files[rel] = path.read_bytes()
    return files


def _read_crate_files(name: str, version: str, archive: bytes) -> dict[str, bytes]:
    prefix = f"{name}-{version}/"
    files: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
        for member in tar.getmembers():
            if member.isdir():
                continue
            if not member.isfile() or not member.name.startswith(prefix):
                raise ValueError(
                    f"Unexpected entry in {name}-{version}.crate: {member.name}"
                )
            extracted = tar.extractfile(member)
            assert extracted is not None
            files[member.name.removeprefix(prefix)] = extracted.read()
    return files


def _verify_crate(
    name: str,
    version: str,
    vendor_dir: Path,
    existing_checksum: str | None,
) -> tuple[tuple[str, str], str]:
    cksum = None
    for line in _fetch(_sparse_index_url(name)).decode("utf-8").splitlines():
        if not line.strip():
            continue
        entry = json.loads(line)
        if entry.get("name") == name and entry.get("vers") == version:
            cksum = entry.get("cksum")
            break
    if not isinstance(cksum, str) or not _SHA256_RE.fullmatch(cksum):
        raise ValueError(f"Missing valid crates.io checksum for {name} {version}")
    if existing_checksum is not None and existing_checksum != cksum:
        raise ValueError(
            f"Checksum mismatch for {name} {version}: {existing_checksum} != {cksum}"
        )

    archive = _fetch(f"https://static.crates.io/crates/{name}/{name}-{version}.crate")
    if hashlib.sha256(archive).hexdigest() != cksum:
        raise ValueError(f"SHA-256 mismatch for {name}-{version}.crate")

    crate_files = _read_crate_files(name, version, archive)
    vendor_files = _read_vendor_files(vendor_dir)
    if crate_files != vendor_files:
        changed = sorted(
            (set(crate_files) ^ set(vendor_files))
            | {
                path
                for path in set(crate_files) & set(vendor_files)
                if crate_files[path] != vendor_files[path]
            }
        )
        raise ValueError(
            f"Vendored {name} {version} differs from crates.io: {changed[:5]}"
        )

    return (name, version), cksum


def _inject_checksums(
    upstream_text: str,
    checksums: dict[tuple[str, str], str],
) -> str:
    output: list[str] = []
    name = version = None
    skip_checksum = False
    for line in upstream_text.splitlines():
        if skip_checksum and line.startswith("checksum = "):
            skip_checksum = False
            continue
        skip_checksum = False
        if line == "[[package]]":
            name = version = None
        elif line.startswith("name = "):
            name = tomllib.loads(line)["name"]
        elif line.startswith("version = "):
            version = tomllib.loads(line)["version"]
        output.append(line)
        if line == _CRATES_IO_SOURCE_LINE:
            output.append(f'checksum = "{checksums[(name, version)]}"')
            skip_checksum = True
    return "\n".join(output) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cargo-lock", required=True, type=Path)
    arguments = parser.parse_args()

    vendor_dir = arguments.cargo_lock.parent / "vendor"
    if not vendor_dir.is_dir():
        vendor_dir = arguments.cargo_lock.resolve().parent / "vendor"
    vendored = _index_vendor_crates(vendor_dir)

    upstream_text = arguments.cargo_lock.read_text(encoding="utf-8")
    crates = []
    for package in tomllib.loads(upstream_text)["package"]:
        source = package.get("source")
        if source is None:
            continue
        if source != _CRATES_IO_SOURCE:
            raise ValueError(f"Unsupported crate source for {package['name']}: {source}")
        key = (package["name"], package["version"])
        if key not in vendored:
            raise ValueError(f"Missing vendored crate {key} in {vendor_dir}")
        crates.append(
            (package["name"], package["version"], vendored[key], package.get("checksum"))
        )

    with ThreadPoolExecutor(max_workers=8) as executor:
        futures = [executor.submit(_verify_crate, *crate) for crate in crates]
        checksums = dict(future.result() for future in futures)

    workspace = Path(os.environ.get("BUILD_WORKSPACE_DIRECTORY", "."))
    (workspace / _OUTPUT_PATH).write_text(
        _inject_checksums(upstream_text, checksums),
        encoding="utf-8",
        newline="\n",
    )


if __name__ == "__main__":
    main()
