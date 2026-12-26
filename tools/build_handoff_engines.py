"""Build two archive-pinned Linux engines for the offline process test."""

import argparse
import hashlib
import json
import os
import re
import subprocess
import tarfile
import tempfile
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
RELEASE = (
    "https://github.com/daniei-chen/zhihui-gateway/releases/download/upstream-src/"
)
# Last deployed source before provider receipts. Keep a stable rollback fixture.
BASELINE = (
    "workbuddy2api-src-v1.6.38-9c760f18.tar.gz",
    7449068,
    "9c760f18373b11baf5b34e3bd39d6c4812de5606d4a66f4e6a6536a8f15d9fcc",
)


def candidate_pin():
    values = {}
    for line in (
        (ROOT / "dev/upstream-source.lock").read_text(encoding="utf8").splitlines()
    ):
        if not line.strip() or line.startswith("#"):
            continue
        key, value = line.split("=", 1)
        if key in values:
            raise ValueError("duplicate source pin")
        values[key] = value
    if (
        values.keys() != {"release", "asset", "bytes", "sha256"}
        or values["release"] != "upstream-src"
        or not re.fullmatch(
            r"workbuddy2api-src[A-Za-z0-9._-]*\.tar\.gz", values["asset"]
        )
        or not re.fullmatch(r"[0-9a-f]{64}", values["sha256"])
        or not re.fullmatch(r"[1-9][0-9]{0,7}", values["bytes"])
    ):
        raise ValueError("invalid upstream source pin")
    return values["asset"], int(values["bytes"]), values["sha256"]


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def unpack(archive, target, size, expected):
    if archive.stat().st_size != size or digest(archive) != expected:
        raise ValueError("upstream archive size or digest mismatch")
    seen = set()
    total = 0
    with tarfile.open(archive, "r:gz") as bundle:
        for entry in bundle:
            name = PurePosixPath(entry.name)
            total += entry.size
            if (
                not entry.isfile()
                or len(name.parts) < 2
                or name.parts[0] != "workbuddy2api"
                or ".." in name.parts
                or "\\" in entry.name
                or ":" in entry.name
                or name in seen
                or len(seen) >= 10000
                or total > 256 << 20
            ):
                raise ValueError("unexpected source archive entry")
            seen.add(name)
        bundle.extractall(target, filter="data")
    return target / "workbuddy2api"


def build(output, archives=None):
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    builds = {}
    for name, (asset, size, sha) in [("old", BASELINE), ("new", candidate_pin())]:
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            archive = (archives or directory) / asset
            if archives is None:
                subprocess.run(
                    [
                        "curl",
                        "--disable",
                        "--fail",
                        "--location",
                        "--silent",
                        "--show-error",
                        "--proto",
                        "=https",
                        "--proto-redir",
                        "=https",
                        "--max-filesize",
                        str(size),
                        "--retry",
                        "3",
                        "--max-time",
                        "90",
                        "--output",
                        str(archive),
                        RELEASE + asset,
                    ],
                    check=True,
                    timeout=390,
                )
            source = unpack(archive, directory, size, sha)
            if name == "new":
                patches = {
                    p.name: digest(p)
                    for p in (ROOT / "dev/upstream-patches").glob("*.patch")
                }
                if not patches or patches != json.loads(
                    (source / ".wb2a-patches.json").read_bytes()
                ):
                    raise ValueError("source patch manifest mismatch")
            binary = output / name
            env = dict(
                os.environ,
                GOOS="linux",
                GOARCH="amd64",
                CGO_ENABLED="0",
                GOTOOLCHAIN="local",
                GOWORK="off",
            )
            subprocess.run(
                [
                    "go",
                    "build",
                    "-mod=readonly",
                    "-buildvcs=false",
                    "-trimpath",
                    "-ldflags=-s -w",
                    "-o",
                    str(binary),
                    "./cmd/server",
                ],
                cwd=source,
                env=env,
                check=True,
                timeout=240,
            )
            builds[name] = {
                "asset": asset,
                "source_sha256": sha,
                "binary_sha256": digest(binary),
            }
    (output / "builds.json").write_text(
        json.dumps(builds, indent=2) + "\n", encoding="utf8"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument(
        "--archives",
        type=Path,
        help="Use previously downloaded archives from this directory",
    )
    args = parser.parse_args()
    build(args.output.resolve(), args.archives)
