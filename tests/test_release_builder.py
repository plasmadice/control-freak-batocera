import json
import hashlib
import os
from pathlib import Path
import subprocess
import tomllib
import zipfile

import pytest

import scripts.build_release as release_builder
from scripts.build_release import build_release
from scripts.build_runtime_trust import build_candidate
from control_freak import __version__

CURRENT_RELEASE = "0.1.18"
CURRENT_STABLE_SEQUENCE = 19


def test_project_and_runtime_versions_match_release() -> None:
    project = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())
    readme = (Path(__file__).parents[1] / "README.md").read_text()
    releasing = (Path(__file__).parents[1] / "RELEASING.md").read_text()

    assert project["project"]["version"] == CURRENT_RELEASE
    assert __version__ == CURRENT_RELEASE
    assert f"--release-id {CURRENT_RELEASE} --channel stable" in readme
    assert f"`{CURRENT_RELEASE}`, stable sequence `{CURRENT_STABLE_SEQUENCE}`" in releasing
    assert "`0.1.10`, sequence `11`, remains immutable predecessor evidence" in releasing


def release_source(tmp_path: Path, *, git: bool = True, version: str = "1.2.3", runtime_version: str | None = None) -> Path:
    source = tmp_path / "source"
    (source / "deploy").mkdir(parents=True)
    (source / "assets").mkdir()
    (source / "src/control_freak").mkdir(parents=True)
    required = {
        "deploy/control_freak": b"service",
        "deploy/control-freak.pygame": b"launcher",
        "deploy/install_batocera.py": b"installer",
        "deploy/release-public.pem": b"key",
        "deploy/release-trust.json": b"trust",
        "deploy/release-trust.sig": b"signature",
        "assets/control-freak-image.png": b"image",
        **{f"assets/control-freak-logo-{number}.png": b"logo" for number in range(1, 7)},
        **{f"src/control_freak/{name}.py": b"" for name in (
            "__init__", "app", "audio", "input", "model", "music", "preferences", "runtime",
            "service", "stateio", "tailscale", "text", "ui", "updates", "web",
        )},
        "src/control_freak/assets/fonts/DejaVuSans.ttf": b"font",
        "src/control_freak/assets/fonts/DejaVuSans-Bold.ttf": b"font",
        "src/control_freak/assets/fonts/LICENSE.txt": b"license",
    }
    for name, data in required.items():
        target = source / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    (source / "src/control_freak/tailscale.py").write_text(
        'PINNED_VERSION = "1.2.3"\n'
        f'PINNED_SHA256 = {{"amd64": {"a" * 64!r}, "arm64": {"b" * 64!r}, "arm": {"c" * 64!r}}}\n'
    )
    (source / "src/control_freak/__init__.py").write_text(f'__version__ = {runtime_version or version!r}\n')
    (source / "pyproject.toml").write_text(f'[project]\nname = "control-freak"\nversion = {version!r}\n')
    if git:
        (source / ".gitignore").write_text("__pycache__/\n*.pyc\n")
        subprocess.run(["git", "init", "-q", str(source)], check=True)
        subprocess.run(["git", "-C", str(source), "config", "user.email", "tests@example.invalid"], check=True)
        subprocess.run(["git", "-C", str(source), "config", "user.name", "Tests"], check=True)
        subprocess.run(["git", "-C", str(source), "add", "."], check=True)
        subprocess.run(["git", "-C", str(source), "commit", "-qm", "fixture"], check=True)
    return source


def test_release_builder_is_deterministic_and_emits_signable_canonical_metadata(tmp_path: Path) -> None:
    source = release_source(tmp_path, version=CURRENT_RELEASE)

    first = build_release(source, tmp_path / "one", CURRENT_RELEASE, "stable", ["43", "44"], CURRENT_STABLE_SEQUENCE, "Notes")
    second = build_release(source, tmp_path / "two", CURRENT_RELEASE, "stable", ["43", "44"], CURRENT_STABLE_SEQUENCE, "Notes")

    assert first[0].read_bytes() == second[0].read_bytes()
    assert first[1].read_bytes() == second[1].read_bytes()
    value = json.loads(first[1].read_text())
    assert value["version"] == 2
    assert value["release_id"] == CURRENT_RELEASE
    assert value["sequence"] == CURRENT_STABLE_SEQUENCE
    assert value["runtime"]["trust_sha256"]
    assert len(value["runtime"]["source_tree"]) == 40
    assert value["runtime"]["tailscale"] == {
        "policy": "signed-source-pinned-version-and-architecture-sha256",
        "version": "1.2.3",
        "archives": {"amd64": "a" * 64, "arm64": "b" * 64, "arm": "c" * 64},
    }
    canonical_inputs = (json.dumps({"files": value["files"]}, indent=2, sort_keys=True) + "\n").encode()
    assert value["runtime"]["inputs_sha256"] == __import__("hashlib").sha256(canonical_inputs).hexdigest()
    with zipfile.ZipFile(first[0]) as archive:
        assert set(archive.namelist()) == {item["path"] for item in value["files"]}
        assert "control-freak-release/deploy/control-freak.pygame" in archive.namelist()
        trust = archive.read("control-freak-release/deploy/release-trust.json")
        tailscale_source = archive.read("control-freak-release/src/control_freak/tailscale.py")
    assert value["runtime"]["trust_sha256"] == hashlib.sha256(trust).hexdigest()
    assert value["runtime"]["tailscale"] == release_builder._tailscale_provenance(tailscale_source)


def test_release_builder_requires_matching_outer_project_and_runtime_versions(tmp_path: Path) -> None:
    source = release_source(tmp_path / "outer")
    with pytest.raises(ValueError, match="release_id must match"):
        build_release(source, tmp_path / "outer-output", CURRENT_RELEASE, "stable", ["43"], CURRENT_STABLE_SEQUENCE, "Notes")

    inconsistent = release_source(tmp_path / "runtime", version=CURRENT_RELEASE, runtime_version="0.1.9")
    with pytest.raises(RuntimeError, match="do not agree"):
        build_release(inconsistent, tmp_path / "runtime-output", CURRENT_RELEASE, "stable", ["43"], CURRENT_STABLE_SEQUENCE, "Notes")


def test_release_builder_rejects_unexpected_package_file(tmp_path: Path) -> None:
    source = release_source(tmp_path)
    (source / "src/control_freak/credentials.pem").write_text("secret")

    with pytest.raises(RuntimeError, match="unexpected"):
        build_release(source, tmp_path / "output", "1.2.3", "stable", ["43"], 1, "Notes")


def test_release_builder_ignores_python_bytecode_cache(tmp_path: Path) -> None:
    source = release_source(tmp_path)
    cache = source / "src/control_freak/__pycache__"
    cache.mkdir()
    (cache / "app.cpython-314.pyc").write_bytes(b"local build cache")

    artifact, metadata = build_release(source, tmp_path / "output", "1.2.3", "stable", ["43"], 1, "Notes")

    assert artifact.is_file()
    assert metadata.is_file()


def test_release_builder_rejects_package_symlink(tmp_path: Path) -> None:
    source = release_source(tmp_path)
    (source / "src/control_freak/link.py").symlink_to(source / "src/control_freak/app.py")

    with pytest.raises(RuntimeError, match="unexpected"):
        build_release(source, tmp_path / "output", "1.2.3", "stable", ["43"], 1, "Notes")


def test_release_builder_rejects_non_git_and_dirty_sources(tmp_path: Path) -> None:
    non_git = release_source(tmp_path / "plain", git=False)
    with pytest.raises(RuntimeError, match="clean final Git tree"):
        build_release(non_git, tmp_path / "plain-output", "1.2.3", "stable", ["43"], 1, "Notes")

    dirty = release_source(tmp_path / "dirty")
    (dirty / "src/control_freak/app.py").write_text("dirty = True\n")
    with pytest.raises(RuntimeError, match="clean final Git tree"):
        build_release(dirty, tmp_path / "dirty-output", "1.2.3", "stable", ["43"], 1, "Notes")


def test_release_builder_rejects_index_tree_and_submodule_anomalies(tmp_path: Path) -> None:
    indexed = release_source(tmp_path / "indexed")
    (indexed / "src/control_freak/app.py").write_text("indexed = True\n")
    subprocess.run(["git", "-C", str(indexed), "add", "src/control_freak/app.py"], check=True)
    with pytest.raises(RuntimeError, match="clean final Git tree"):
        build_release(indexed, tmp_path / "indexed-output", "1.2.3", "stable", ["43"], 1, "Notes")

    submodule = release_source(tmp_path / "submodule")
    (submodule / ".gitmodules").write_text('[submodule "nested"]\n\tpath = nested\n\turl = ../nested.git\n')
    subprocess.run(["git", "-C", str(submodule), "add", ".gitmodules"], check=True)
    commit = subprocess.run(["git", "-C", str(submodule), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
    subprocess.run(["git", "-C", str(submodule), "update-index", "--add", "--cacheinfo", f"160000,{commit},nested"], check=True)
    subprocess.run(["git", "-C", str(submodule), "commit", "-qm", "submodule metadata"], check=True)
    with pytest.raises(RuntimeError, match="without submodules"):
        build_release(submodule, tmp_path / "submodule-output", "1.2.3", "stable", ["43"], 1, "Notes")


@pytest.mark.parametrize("relative", ["deploy/release-trust.json", "src/control_freak/tailscale.py"])
@pytest.mark.parametrize("checkpoint", [1, 2])
def test_release_builder_source_races_fail_or_use_immutable_tree_snapshot(tmp_path: Path, monkeypatch, relative: str, checkpoint: int) -> None:
    source = release_source(tmp_path)
    committed = subprocess.run(["git", "-C", str(source), "show", f"HEAD:{relative}"], check=True, capture_output=True).stdout
    source_tree = release_builder._source_tree
    calls = 0

    def race(path):
        nonlocal calls
        tree = source_tree(path)
        calls += 1
        if calls == checkpoint:
            target = source / relative
            if relative.endswith("tailscale.py"):
                target.write_text('PINNED_VERSION = "9.9.9"\nPINNED_SHA256 = {"amd64": "d" * 64, "arm64": "e" * 64, "arm": "f" * 64}\n')
            else:
                target.write_text('{"mutated": true}\n')
        return tree

    monkeypatch.setattr(release_builder, "_source_tree", race)
    output = tmp_path / "output"
    if checkpoint == 1:
        with pytest.raises(RuntimeError, match="clean final Git tree"):
            build_release(source, output, "1.2.3", "stable", ["43"], 1, "Notes")
        assert not output.exists()
        return

    artifact, metadata = build_release(source, output, "1.2.3", "stable", ["43"], 1, "Notes")
    value = json.loads(metadata.read_text())
    with zipfile.ZipFile(artifact) as archive:
        archived = archive.read(f"control-freak-release/{relative}")
        archived_trust = archive.read("control-freak-release/deploy/release-trust.json")
        archived_tailscale = archive.read("control-freak-release/src/control_freak/tailscale.py")
    assert archived == committed
    assert value["runtime"]["trust_sha256"] == hashlib.sha256(archived_trust).hexdigest()
    assert value["runtime"]["tailscale"] == release_builder._tailscale_provenance(archived_tailscale)


def test_release_builder_refuses_nonempty_output_without_mixing_snapshots(tmp_path: Path) -> None:
    source = release_source(tmp_path)
    output = tmp_path / "output"
    output.mkdir()
    prior = output / "control-freak-release.json"
    prior.write_text("prior")

    with pytest.raises(RuntimeError, match="absent or empty"):
        build_release(source, output, "1.2.3", "stable", ["43"], 1, "Notes")

    assert prior.read_text() == "prior"
    assert set(output.iterdir()) == {prior}


def test_release_builder_rejects_symlinked_output_parent_before_writing(tmp_path: Path) -> None:
    source = release_source(tmp_path)
    real_parent = tmp_path / "real-parent"
    real_parent.mkdir(mode=0o700)
    linked_parent = tmp_path / "linked-parent"
    linked_parent.symlink_to(real_parent, target_is_directory=True)

    with pytest.raises(RuntimeError, match="unsafe release output parent"):
        build_release(source, linked_parent / "release", "1.2.3", "stable", ["43"], 1, "Notes")

    assert list(real_parent.iterdir()) == []


def test_release_builder_detects_parent_replacement_and_cleans_anchored_staging(tmp_path: Path, monkeypatch) -> None:
    source = release_source(tmp_path)
    parent = tmp_path / "publish"
    parent.mkdir(mode=0o700)
    displaced = tmp_path / "displaced"
    validate = release_builder._validate_parent_identity
    calls = 0

    def replace(directory_fd, path, expected):
        nonlocal calls
        calls += 1
        if calls == 2:
            parent.rename(displaced)
            parent.mkdir(mode=0o700)
        return validate(directory_fd, path, expected)

    monkeypatch.setattr(release_builder, "_validate_parent_identity", replace)
    with pytest.raises(RuntimeError, match="parent changed"):
        build_release(source, parent / "release", "1.2.3", "stable", ["43"], 1, "Notes")

    assert list(parent.iterdir()) == []
    assert list(displaced.iterdir()) == []


@pytest.mark.parametrize("condition", ["group-write", "world-write", "sticky-world-write", "owner"])
def test_release_builder_rejects_unsafe_output_parent(tmp_path: Path, monkeypatch, condition: str) -> None:
    source = release_source(tmp_path)
    parent = tmp_path / "publish"
    parent.mkdir(mode=0o700)
    if condition == "group-write":
        parent.chmod(0o720)
    elif condition == "world-write":
        parent.chmod(0o702)
    elif condition == "sticky-world-write":
        parent.chmod(0o1777)
    else:
        uid = os.geteuid()
        monkeypatch.setattr(release_builder.os, "geteuid", lambda: uid + 1)

    with pytest.raises(RuntimeError, match="unsafe release output parent"):
        build_release(source, parent / "release", "1.2.3", "stable", ["43"], 1, "Notes")

    assert not (parent / "release").exists()


def test_release_builder_post_rename_fsync_failure_leaves_complete_committed_pair(tmp_path: Path, monkeypatch) -> None:
    source = release_source(tmp_path)
    parent = tmp_path / "publish"
    parent.mkdir(mode=0o700)
    output = parent / "release"
    monkeypatch.setattr(release_builder, "_fsync_published_parent", lambda _fd: (_ for _ in ()).throw(OSError("fsync failed")))

    with pytest.raises(OSError, match="fsync failed"):
        build_release(source, output, "1.2.3", "stable", ["43"], 1, "Notes")

    assert {path.name for path in output.iterdir()} == {release_builder.ARTIFACT, release_builder.METADATA}
    value = json.loads((output / release_builder.METADATA).read_text())
    artifact = (output / release_builder.ARTIFACT).read_bytes()
    assert value["artifact"]["sha256"] == hashlib.sha256(artifact).hexdigest()
    assert not any(path.name.startswith(".release-") for path in parent.iterdir())


def test_release_builder_precommit_failure_cleans_staging_and_empty_output_is_supported(tmp_path: Path, monkeypatch) -> None:
    source = release_source(tmp_path)
    parent = tmp_path / "publish"
    parent.mkdir(mode=0o700)
    output = parent / "release"
    output.mkdir(mode=0o700)
    write = release_builder._write_staged_file
    monkeypatch.setattr(release_builder, "_write_staged_file", lambda *_args: (_ for _ in ()).throw(OSError("write failed")))

    with pytest.raises(OSError, match="write failed"):
        build_release(source, output, "1.2.3", "stable", ["43"], 1, "Notes")
    assert output.is_dir() and list(output.iterdir()) == []
    assert not any(path.name.startswith(".release-") for path in parent.iterdir())

    monkeypatch.setattr(release_builder, "_write_staged_file", write)
    artifact, metadata = build_release(source, output, "1.2.3", "stable", ["43"], 1, "Notes")
    assert artifact.is_file() and metadata.is_file()
    assert not any(path.name.startswith(".release-") for path in parent.iterdir())


@pytest.mark.parametrize("batocera", [[], ["42"], ["45"], ["43", "43"], ["43", "44", "45"]])
def test_release_builder_rejects_invalid_batocera_compatibility(tmp_path: Path, batocera: list[str]) -> None:
    with pytest.raises(ValueError, match="metadata"):
        build_release(release_source(tmp_path), tmp_path / "output", "1.2.3", "stable", batocera, 1, "Notes")


@pytest.mark.parametrize("sequence", [0, -1, True])
def test_release_builder_requires_positive_sequence(tmp_path: Path, sequence: int) -> None:
    with pytest.raises(ValueError, match="metadata"):
        build_release(release_source(tmp_path), tmp_path / "output", "1.2.3", "stable", ["43"], sequence, "Notes")


def test_runtime_trust_candidate_is_canonical_and_covers_tailscale(tmp_path: Path) -> None:
    source = Path(__file__).parents[1]
    candidate = build_candidate(source, tmp_path / "release-trust.json")
    value = json.loads(candidate.read_text())

    assert candidate.read_bytes() == (json.dumps(value, indent=2, sort_keys=True) + "\n").encode()
    assert "control_freak/tailscale.py" in {item["path"] for item in value["files"]}
    assert value["service"]["mode"] == 0o755
