#!/usr/bin/env python3
"""Emit the canonical unsigned runtime-trust statement for external signing."""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
from pathlib import Path


def build_candidate(source: Path, output: Path) -> Path:
    source = source.resolve()
    package = source / "src/control_freak"
    if not package.is_dir() or package.is_symlink() or any(path.is_symlink() for path in package.rglob("*")):
        raise RuntimeError("runtime source is incomplete or contains a symlink")
    spec = importlib.util.spec_from_file_location("control_freak_candidate_installer", source / "deploy/install_batocera.py")
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load installer")
    installer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(installer)
    files = []
    for path in sorted(package.rglob("*")):
        if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc":
            data = path.read_bytes()
            files.append({
                "path": "control_freak/" + path.relative_to(package).as_posix(),
                "sha256": hashlib.sha256(data).hexdigest(),
                "mode": 0o644,
            })
    statement = installer._release_trust_candidate(source, files)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(statement)
    return output


def main() -> None:
    parser = argparse.ArgumentParser(description="Build canonical unsigned Control Freak runtime trust")
    parser.add_argument("--source", type=Path, default=Path("."))
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    candidate = build_candidate(args.source, args.output)
    print(candidate)
    print(hashlib.sha256(candidate.read_bytes()).hexdigest())


if __name__ == "__main__":
    main()
