#!/usr/bin/env python3
"""Build and sign the static ``web/out`` closure with Ed25519."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile


def digest(path: Path) -> str:
    value = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            value.update(chunk)
    return value.hexdigest()


def prepare_build_directory(root: Path) -> str:
    """Retain the immutable publisher's build directory for current Next exports.

    The publisher checks both _next/<build> and _next/static/<build>. Next's
    static export supplies the latter, so prepare the empty identity directory
    before signing. Conflicting builds and linked directories are refused.
    """
    next_dir = root / '_next'
    static = next_dir / 'static'
    if any(path.is_symlink() or not path.is_dir() for path in (next_dir, static)):
        raise ValueError('static build directories are missing or unsafe')
    candidates = set()
    for parent in (next_dir, static):
        for path in parent.iterdir():
            if path.name in {'static', 'chunks', 'css', 'media'}:
                continue
            if path.is_symlink():
                raise ValueError('linked static build directory')
            if path.is_dir() and re.fullmatch(r'[A-Za-z0-9_-]{8,64}', path.name):
                candidates.add(path.name)
    if len(candidates) != 1:
        raise ValueError('one immutable static build identity required')
    build = candidates.pop()
    if not (static / build).is_dir():
        raise ValueError('static build payload directory missing')
    (next_dir / build).mkdir(mode=0o755, exist_ok=True)
    return build


def main(argv: list[str]) -> int:
    if len(argv) not in (1, 2):
        raise SystemExit("usage: create-web-manifest.py WEB_OUT [SIGNING_KEY]")
    root = Path(argv[0]).absolute()
    key = Path(argv[1]) if len(argv) == 2 else Path("/opt/zhihui-release/keys/release-priv.pem")
    if not root.is_dir() or root.is_symlink() or not key.is_file():
        raise ValueError("web output and signing key are required")
    prepare_build_directory(root)
    assets = []
    for path in sorted(root.rglob("*")):
        if path.name in {"manifest.sha256", "manifest.sig"}:
            continue
        if path.is_symlink():
            raise ValueError("unsafe web output entry: " + str(path))
        if path.is_dir():
            continue
        if not path.is_file():
            raise ValueError("unsafe web output entry: " + str(path))
        assets.append(path)
    names = [path.relative_to(root).as_posix() for path in assets]
    if not {"index.html", "login/index.html"}.issubset(names):
        raise ValueError("required signed web entries are missing")
    content = "".join("%s  %d  %s\n" % (digest(path), path.stat().st_size,
                                          path.relative_to(root).as_posix())
                       for path in assets).encode()
    with tempfile.TemporaryDirectory(prefix=".web-sign-", dir=root.parent) as name:
        stage = Path(name)
        manifest = stage / "manifest.sha256"
        signature = stage / "manifest.sig"
        manifest.write_bytes(content)
        subprocess.run(["openssl", "pkeyutl", "-sign", "-inkey", str(key), "-rawin",
                        "-in", str(manifest), "-out", str(signature)], check=True,
                       capture_output=True, timeout=60)
        subprocess.run(["openssl", "pkeyutl", "-verify", "-pubin", "-inkey",
                        "/opt/workbuddy-manager/release-trust-ed25519.pem", "-rawin",
                        "-in", str(manifest), "-sigfile", str(signature)], check=True,
                       capture_output=True, timeout=30)
        signature.chmod(0o644)
        for source, target in ((manifest, root / "manifest.sha256"),
                              (signature, root / "manifest.sig")):
            os.replace(source, target)
    print("signed web files=%d root=%s" % (len(assets), root))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
