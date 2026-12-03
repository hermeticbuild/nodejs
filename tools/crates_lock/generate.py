#!/usr/bin/env python3
"""Generate a checksummed Cargo.lock overlay for Node.js's bundled Rust crates.

Node.js vendors Rust crates under deps/crates/vendor and ships a Cargo.lock
without crates.io checksums. This tool fetches each crates.io package's
official checksum and .crate archive, verifies byte-for-byte equivalence
against Node.js's vendored sources (ignoring only .cargo-checksum.json and
Chromium's top-level OWNERS file), and writes a checksummed Cargo.lock overlay
so rules_rs can fetch reproducible crate repositories directly from crates.io.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import difflib
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sys
import tarfile
import tomllib
from urllib.request import Request, urlopen

_CRATES_IO_SOURCE = "registry+https://github.com/rust-lang/crates.io-index"
_CRATES_IO_SOURCE_LINE = f'source = "{_CRATES_IO_SOURCE}"'
_IGNORED_VENDOR_FILES = frozenset({".cargo-checksum.json", "OWNERS"})
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_USER_AGENT = "hermeticbuild-nodejs-crates-lock/1"


def _sparse_index_url(name: str) -> str:
    lower = name.lower()
    if len(lower) == 1:
        rel = f"1/{lower}"
    elif len(lower) == 2:
        rel = f"2/{lower}"
    elif len(lower) == 3:
        rel = f"3/{lower[0]}/{lower}"
    else:
        rel = f"{lower[:2]}/{lower[2:4]}/{lower}"
    return f"https://index.crates.io/{rel}"


def _fetch_bytes(url: str) -> bytes:
    request = Request(url, headers={"User-Agent": _USER_AGENT})
    with urlopen(request, timeout=60) as response:
        return response.read()


def _index_vendor_crates(vendor_dir: Path) -> dict[tuple[str, str], Path]:
    if not vendor_dir.is_dir():
        raise ValueError(f"Vendored crates directory does not exist: {vendor_dir}")

    vendored: dict[tuple[str, str], Path] = {}
    for entry in sorted(vendor_dir.iterdir()):
        if not entry.is_dir():
            continue
        manifest_path = entry / "Cargo.toml"
        if not manifest_path.is_file():
            raise ValueError(f"Vendored crate directory is missing Cargo.toml: {entry}")
        manifest = tomllib.loads(manifest_path.read_text(encoding="utf-8"))
        package = manifest.get("package")
        if not isinstance(package, dict):
            raise ValueError(f"{manifest_path} is missing [package]")
        name = package.get("name")
        version = package.get("version")
        if not isinstance(name, str) or not isinstance(version, str):
            raise ValueError(f"{manifest_path} must define package name and version")
        key = (name, version)
        if key in vendored:
            raise ValueError(
                f"Duplicate vendored crate {name} {version}: {vendored[key]} and {entry}"
            )
        vendored[key] = entry
    return vendored


def _read_vendor_files(crate_dir: Path) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    for root, dirs, filenames in os.walk(crate_dir):
        dirs.sort()
        filenames.sort()
        root_path = Path(root)
        for filename in filenames:
            full_path = root_path / filename
            if not full_path.is_file():
                raise ValueError(f"Unexpected non-file entry in vendored crate: {full_path}")
            rel_path = full_path.relative_to(crate_dir).as_posix()
            if rel_path in _IGNORED_VENDOR_FILES:
                continue
            files[rel_path] = full_path.read_bytes()
    return files


def _read_crate_archive_files(name: str, version: str, archive_bytes: bytes) -> dict[str, bytes]:
    prefix = f"{name}-{version}/"
    files: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as archive:
        for member in archive.getmembers():
            if member.isdir():
                continue
            if not member.isfile():
                raise ValueError(
                    f"Unsupported non-file tar entry in {name}-{version}.crate: {member.name}"
                )
            if not member.name.startswith(prefix):
                raise ValueError(
                    f"Unexpected tar entry prefix in {name}-{version}.crate: {member.name}"
                )
            rel_path = member.name[len(prefix) :]
            if not rel_path or rel_path.startswith("/") or ".." in Path(rel_path).parts:
                raise ValueError(
                    f"Invalid tar entry path in {name}-{version}.crate: {member.name}"
                )
            extracted = archive.extractfile(member)
            if extracted is None:
                raise ValueError(f"Could not extract {member.name} from {name}-{version}.crate")
            files[rel_path] = extracted.read()
    return files


def _verify_crate(
    name: str,
    version: str,
    vendor_dir: Path,
    existing_checksum: str | None,
) -> tuple[tuple[str, str], str]:
    index_bytes = _fetch_bytes(_sparse_index_url(name))
    cksum: str | None = None
    for raw_line in index_bytes.decode("utf-8").splitlines():
        if not raw_line.strip():
            continue
        entry = json.loads(raw_line)
        if entry.get("name") == name and entry.get("vers") == version:
            cksum = entry.get("cksum")
            break

    if not isinstance(cksum, str) or not _SHA256_RE.match(cksum):
        raise ValueError(f"Could not find valid crates.io checksum for {name} {version}")

    if existing_checksum is not None and existing_checksum != cksum:
        raise ValueError(
            f"Upstream Cargo.lock checksum for {name} {version} ({existing_checksum}) "
            f"does not match crates.io ({cksum})"
        )

    crate_url = f"https://static.crates.io/crates/{name}/{name}-{version}.crate"
    archive_bytes = _fetch_bytes(crate_url)
    actual_sha256 = hashlib.sha256(archive_bytes).hexdigest()
    if actual_sha256 != cksum:
        raise ValueError(
            f"Downloaded {crate_url} has sha256 {actual_sha256}, expected {cksum}"
        )

    crate_files = _read_crate_archive_files(name, version, archive_bytes)
    vendor_files = _read_vendor_files(vendor_dir)

    missing_in_vendor = sorted(set(crate_files) - set(vendor_files))
    extra_in_vendor = sorted(set(vendor_files) - set(crate_files))
    modified = sorted(
        path
        for path in set(crate_files) & set(vendor_files)
        if crate_files[path] != vendor_files[path]
    )
    if missing_in_vendor or extra_in_vendor or modified:
        details = []
        if missing_in_vendor:
            details.append(f"missing in vendor: {missing_in_vendor[:5]}")
        if extra_in_vendor:
            details.append(f"extra in vendor: {extra_in_vendor[:5]}")
        if modified:
            details.append(f"modified: {modified[:5]}")
        raise ValueError(
            f"Vendored {name} {version} ({vendor_dir}) differs from crates.io: "
            + "; ".join(details)
        )

    return (name, version), cksum


def _inject_checksums(
    upstream_text: str,
    checksums: dict[tuple[str, str], str],
) -> str:
    upstream_lines = upstream_text.splitlines()
    output_lines: list[str] = []
    current_name: str | None = None
    current_version: str | None = None
    in_package = False

    index = 0
    while index < len(upstream_lines):
        line = upstream_lines[index]
        if line == "[[package]]":
            in_package = True
            current_name = None
            current_version = None
            output_lines.append(line)
            index += 1
            continue

        if in_package:
            if line.startswith("name = "):
                current_name = tomllib.loads(line)["name"]
            elif line.startswith("version = "):
                current_version = tomllib.loads(line)["version"]
            elif line == _CRATES_IO_SOURCE_LINE:
                if current_name is None or current_version is None:
                    raise ValueError(
                        f"Encountered crates.io source before name/version at line {index + 1}"
                    )
                key = (current_name, current_version)
                if key not in checksums:
                    raise ValueError(f"Missing verified checksum for {current_name} {current_version}")
                output_lines.append(line)
                next_line = upstream_lines[index + 1] if index + 1 < len(upstream_lines) else ""
                expected_checksum_line = f'checksum = "{checksums[key]}"'
                if next_line.startswith("checksum = "):
                    if next_line != expected_checksum_line:
                        raise ValueError(
                            f"Mismatched existing checksum line for {current_name} {current_version}"
                        )
                    output_lines.append(next_line)
                    index += 2
                    continue
                output_lines.append(expected_checksum_line)
                index += 1
                continue

        output_lines.append(line)
        index += 1

    output_text = "\n".join(output_lines) + "\n"

    # Sanity-check the generated lockfile parses cleanly and preserves all packages.
    parsed = tomllib.loads(output_text)
    packages = parsed.get("package", [])
    for package in packages:
        source = package.get("source")
        if source == _CRATES_IO_SOURCE:
            key = (package["name"], package["version"])
            if package.get("checksum") != checksums[key]:
                raise ValueError(f"Generated lockfile has wrong checksum for {key}")

    return output_text


def _resolve_output_path(output: Path) -> Path:
    if output.is_absolute():
        return output
    workspace = os.environ.get("BUILD_WORKSPACE_DIRECTORY")
    if workspace:
        return Path(workspace) / output
    return output


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Generate or verify a checksummed Cargo.lock for Node.js crates.",
    )
    parser.add_argument("--cargo-lock", required=True, type=Path)
    parser.add_argument("--vendor-dir", type=Path)
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("nodejs/private/overlays/crates/Cargo.lock"),
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify that --output matches the generated lockfile without modifying it.",
    )
    arguments = parser.parse_args()

    vendor_dir = arguments.vendor_dir or (arguments.cargo_lock.parent / "vendor")
    upstream_text = arguments.cargo_lock.read_text(encoding="utf-8").replace("\r\n", "\n")
    lockfile = tomllib.loads(upstream_text)
    packages = lockfile.get("package")
    if not isinstance(packages, list) or not packages:
        raise ValueError(f"{arguments.cargo_lock} contains no [[package]] entries")

    vendored_crates = _index_vendor_crates(vendor_dir)

    crates_to_verify: list[tuple[str, str, Path, str | None]] = []
    seen_crates: set[tuple[str, str]] = set()
    for package in packages:
        name = package.get("name")
        version = package.get("version")
        source = package.get("source")
        checksum = package.get("checksum")
        if not isinstance(name, str) or not isinstance(version, str):
            raise ValueError(f"Invalid package entry in {arguments.cargo_lock}: {package}")
        if source is None:
            if checksum is not None:
                raise ValueError(f"Local package {name} {version} unexpectedly has a checksum")
            continue
        if source != _CRATES_IO_SOURCE:
            raise ValueError(f"Unsupported crate source for {name} {version}: {source}")
        key = (name, version)
        if key in seen_crates:
            raise ValueError(f"Duplicate crates.io package in {arguments.cargo_lock}: {key}")
        seen_crates.add(key)
        if key not in vendored_crates:
            raise ValueError(
                f"Package {name} {version} in {arguments.cargo_lock} is missing from {vendor_dir}"
            )
        crates_to_verify.append((name, version, vendored_crates[key], checksum))

    if not crates_to_verify:
        raise ValueError(f"{arguments.cargo_lock} contains no crates.io packages")

    checksums: dict[tuple[str, str], str] = {}
    with ThreadPoolExecutor(max_workers=8) as executor:
        futures = [
            executor.submit(_verify_crate, name, version, crate_dir, existing_checksum)
            for name, version, crate_dir, existing_checksum in crates_to_verify
        ]
        for future in futures:
            key, cksum = future.result()
            checksums[key] = cksum

    output_text = _inject_checksums(upstream_text, checksums)
    output_path = _resolve_output_path(arguments.output)

    if arguments.check:
        if not output_path.is_file():
            print(f"Missing checksummed lockfile: {output_path}", file=sys.stderr)
            sys.exit(1)
        existing_text = output_path.read_text(encoding="utf-8").replace("\r\n", "\n")
        if existing_text != output_text:
            diff = difflib.unified_diff(
                existing_text.splitlines(keepends=True),
                output_text.splitlines(keepends=True),
                fromfile=str(output_path),
                tofile="generated",
            )
            sys.stderr.writelines(diff)
            print(
                "Checksummed Cargo.lock is out of date; regenerate with: "
                "bazel run //tools/crates_lock:generate",
                file=sys.stderr,
            )
            sys.exit(1)
        print(f"Verified {len(checksums)} crates.io checksums in {output_path}")
        return

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(output_text)
    print(f"Verified and wrote {len(checksums)} crates.io checksums to {output_path}")


if __name__ == "__main__":
    main()
