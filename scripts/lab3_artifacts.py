"""Build or verify the frozen Lab 3 ML package without loading any model."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import BadZipFile, ZipFile, ZipInfo


ROOT = Path(__file__).resolve().parents[1]
INDEX = json.loads((ROOT / "ml" / "frozen_package.json").read_text(encoding="utf-8"))
FILES = INDEX["files"]


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify_files(directory: Path) -> None:
    for name, info in FILES.items():
        path = directory / name
        if not path.is_file() or path.stat().st_size != info["bytes"] or sha256(path) != info["sha256"]:
            raise RuntimeError(f"Missing or invalid frozen ML artifact: {name}")


def build_archive(directory: Path, archive: Path) -> None:
    verify_files(directory)
    with ZipFile(archive, "x") as package:
        for name in sorted(FILES):
            entry = ZipInfo(name)
            entry.create_system = 3
            entry.external_attr = 0o100644 << 16
            package.writestr(entry, (directory / name).read_bytes())


def verify_archive(archive: Path, destination: Path | None = None) -> None:
    if sha256(archive) != INDEX["archive_sha256"]:
        raise RuntimeError("Frozen ML package SHA-256 mismatch.")
    if destination is not None and destination.exists():
        raise RuntimeError("Destination already exists. Verify it in place or select an empty parent.")
    with ZipFile(archive) as package:
        if sorted(package.namelist()) != sorted(FILES):
            raise RuntimeError("Archive entries differ from the trusted allowlist.")
        for name, info in FILES.items():
            if package.getinfo(name).file_size != info["bytes"] or hashlib.sha256(package.read(name)).hexdigest() != info["sha256"]:
                raise RuntimeError(f"Archive entry does not match expected bytes: {name}")
        if destination is not None:
            if not destination.parent.is_dir():
                raise RuntimeError("Destination parent must already exist.")
            with TemporaryDirectory(dir=destination.parent) as work:
                staging = Path(work) / "artifacts"
                for name in FILES:
                    path = staging / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(package.read(name))
                staging.rename(destination)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("pack", "verify", "unpack", "verify-files"))
    parser.add_argument("path", type=Path)
    parser.add_argument("--directory", type=Path, default=ROOT / "ml" / "artifacts")
    args = parser.parse_args()
    try:
        if args.action == "verify-files":
            verify_files(args.path)
        elif args.action == "pack":
            build_archive(args.directory, args.path)
            print(f"SHA-256 {sha256(args.path)}")
        else:
            verify_archive(args.path, args.directory if args.action == "unpack" else None)
    except (OSError, RuntimeError, BadZipFile) as exc:
        parser.exit(1, f"{exc}\n")
    print(f"{len(FILES)} frozen ML files verified.")


if __name__ == "__main__":
    main()
