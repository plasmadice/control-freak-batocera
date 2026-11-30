"""Bounded, read-only observation of Batocera's native music library."""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import islice
import os
from pathlib import Path
import stat
from typing import Iterator

STOCK_MUSIC = Path("/usr/share/batocera/music")
AUDIO = {".mp3", ".ogg", ".opus", ".flac", ".wav", ".mod", ".s3m", ".stm", ".669", ".mtm", ".far", ".xm", ".it"}
PLAYLIST = {".m3u", ".m3u8", ".pls"}
MAX_ENTRIES = 8192
MAX_PROFILES = 64
MAX_FAVORITES = 512


@dataclass(frozen=True)
class Library:
    profiles: tuple[str, ...]
    active: str | None
    selected: str | None
    playing: str | None
    tracks: tuple[str, ...]
    playlists: tuple[str, ...]
    favorites: tuple[tuple[str, str], ...]
    limited: bool


@contextmanager
def _directory(path: Path | str, parent: int | None = None) -> Iterator[int]:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def _profile_names(root_fd: int) -> tuple[tuple[str, ...], bool]:
    try:
        with _directory("music-profiles", root_fd) as profiles, os.scandir(profiles) as entries:
            sampled = list(islice(entries, MAX_PROFILES + 1))
            names = [entry.name for entry in sampled[:MAX_PROFILES] if entry.is_dir(follow_symlinks=False) and entry.name.isprintable()]
            return tuple(sorted(names, key=lambda name: (name.casefold(), name))), len(sampled) > MAX_PROFILES
    except OSError:
        return (), False


def _active(root_fd: int, root: Path, profiles: tuple[str, ...]) -> str | None:
    try:
        with _directory("music", root_fd):
            return ""
    except OSError:
        pass
    try:
        link = Path(os.readlink("music", dir_fd=root_fd))
        if not link.is_absolute():
            link = root / link
        return link.name if link.parent == root / "music-profiles" and link.name in profiles else None
    except OSError:
        return None


@contextmanager
def _profile(root_fd: int, name: str) -> Iterator[int]:
    if name == "":
        with _directory("music", root_fd) as fd:
            yield fd
    else:
        with _directory("music-profiles", root_fd) as parent, _directory(name, parent) as fd:
            yield fd


def _inventory(fd: int) -> tuple[tuple[str, ...], tuple[str, ...], bool]:
    tracks: list[str] = []
    playlists: list[str] = []
    remaining = MAX_ENTRIES
    limited = False

    def visit(directory: int, parts: tuple[str, ...] = ()) -> None:
        nonlocal remaining, limited
        with os.scandir(directory) as entries:
            for entry in entries:
                if remaining == 0:
                    limited = True
                    return
                remaining -= 1
                if not entry.name.isprintable():
                    continue
                relative = (*parts, entry.name)
                if entry.is_dir(follow_symlinks=False):
                    if len(parts) >= 8:
                        limited = True
                    else:
                        try:
                            with _directory(entry.name, directory) as child:
                                visit(child, relative)
                        except OSError:
                            limited = True
                elif entry.is_file(follow_symlinks=False):
                    suffix = Path(entry.name).suffix.lower()
                    if suffix in AUDIO:
                        tracks.append("/".join(relative))
                    elif suffix in PLAYLIST and entry.name.lower() != "favorites.m3u":
                        playlists.append("/".join(relative))

    visit(fd)
    return tuple(sorted(tracks, key=str.casefold)), tuple(sorted(playlists, key=str.casefold)), limited


def _favorite_entries(fd: int, root: Path, name: str) -> tuple[tuple[str, ...], bool]:
    try:
        fd = os.open("favorites.m3u", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                return (), False
            data = handle.read(65537)
    except OSError:
        return (), False
    if len(data) > 65536:
        return (), True
    labels: dict[tuple[bool, Path], str] = {}
    limited = False
    for line in data.decode("utf-8-sig", errors="replace").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        reference, _, label = line.partition(";")
        path = Path(reference.strip().replace("\\", "/"))
        stock = path.is_relative_to(STOCK_MUSIC)
        if path.is_absolute():
            bases = (STOCK_MUSIC,) if stock else (root / "music", root / "music-profiles" / name) if name else (root / "music",)
            path = next((path.relative_to(base) for base in bases if path.is_relative_to(base)), Path())
        text = path.as_posix()
        if not path.parts or ".." in path.parts or ":" in text or len(text) > 1024 or not text.isprintable() or path.suffix.lower() not in AUDIO:
            continue
        identity = (stock, path)
        display = label.strip() or path.stem
        if identity in labels or not display.isprintable() or len(display) > 240:
            continue
        if len(labels) == MAX_FAVORITES:
            limited = True
            break
        labels[identity] = display
    counts = Counter(labels.values())
    return tuple(
        label if counts[label] == 1 else f"{label} · {'Stock music / ' if stock else ''}{path.as_posix()}"
        for (stock, path), label in labels.items()
    ), limited


def _playing(proc: Path, root: Path, active: str | None) -> str | None:
    bases = [STOCK_MUSIC]
    if active is not None:
        bases.append(root / "music")
        if active:
            bases.append(root / "music-profiles" / active)
    found: set[Path] = set()
    try:
        with os.scandir(proc) as processes:
            for item in islice(processes, 2048):
                if not item.name.isascii() or not item.name.isdecimal():
                    continue
                process = proc / item.name
                try:
                    if (process / "exe").readlink() != Path("/usr/bin/emulationstation"):
                        continue
                    with os.scandir(process / "fd") as descriptors:
                        for descriptor in islice(descriptors, 512):
                            try:
                                path = Path(os.readlink(descriptor.path))
                            except OSError:
                                continue
                            if path.suffix.lower() not in AUDIO or not path.name.isprintable() or ".." in path.parts:
                                continue
                            if any(path.is_relative_to(base) for base in bases):
                                found.add(path)
                    if (process / "exe").readlink() == Path("/usr/bin/emulationstation"):
                        break
                    found.clear()
                except OSError:
                    found.clear()
    except OSError:
        return None
    return next(iter(found)).stem if len(found) == 1 else None


def read_library(root: Path, proc: Path, requested: str | None) -> Library:
    with _directory(root) as root_fd:
        profiles, limited = _profile_names(root_fd)
        active = _active(root_fd, root, profiles)
        if active == "":
            profiles = ("", *profiles)
        if requested is not None and requested not in profiles:
            raise KeyError("Music profile not found")
        selected = requested if requested is not None else active if active is not None else next(iter(profiles), None)
        tracks: tuple[str, ...] = ()
        playlists: tuple[str, ...] = ()
        favorites: list[tuple[str, str]] = []
        for name in profiles:
            try:
                with _profile(root_fd, name) as fd:
                    if name == selected:
                        tracks, playlists, scan_limited = _inventory(fd)
                        limited |= scan_limited
                    if len(favorites) < MAX_FAVORITES:
                        items, playlist_limited = _favorite_entries(fd, root, name)
                        favorites.extend((name, item) for item in items[:MAX_FAVORITES - len(favorites)])
                        limited |= playlist_limited or len(favorites) >= MAX_FAVORITES
            except OSError:
                limited = True
        return Library(profiles, active, selected, _playing(proc, root, active), tracks, playlists, tuple(favorites), limited)
