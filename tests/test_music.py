import os
from pathlib import Path

import pytest

from control_freak.music import read_library


def test_native_music_folder_counts_tracks_without_legacy_profiles(tmp_path: Path) -> None:
    folder = tmp_path / "music"
    folder.mkdir()
    (folder / "Local.FLAC").touch()
    (folder / "favorites.m3u").write_text("#EXTM3U\nLocal.FLAC;Local favorite\n")
    library = read_library(tmp_path, tmp_path / "missing-proc", None)
    assert library.active == library.selected == ""
    assert library.profiles == ("",)
    assert library.tracks == ("Local.FLAC",)
    assert library.favorites == (("", "Local favorite"),)


def test_music_reader_ignores_unsafe_profile_aliases_and_playlist_files(tmp_path: Path) -> None:
    profiles = tmp_path / "music-profiles"
    real = profiles / "Real"
    real.mkdir(parents=True)
    outside = tmp_path / "other"
    outside.mkdir()
    (outside / "Private.mp3").touch()
    (profiles / "Outside").symlink_to(outside)
    (tmp_path / "music").symlink_to(profiles / "Outside")
    (real / "Shared").symlink_to(outside)
    os.mkfifo(real / "favorites.m3u")
    with pytest.raises(KeyError):
        read_library(tmp_path, tmp_path / "proc", "Outside")
    library = read_library(tmp_path, tmp_path / "proc", None)
    assert library.active is None
    assert library.profiles == ("Real",)
    assert library.tracks == library.favorites == ()


def test_music_includes_opus_and_distinguishes_duplicate_favorite_titles(tmp_path: Path) -> None:
    folder = tmp_path / "music"
    proc = tmp_path / "proc"
    (proc / "10" / "fd").mkdir(parents=True)
    (proc / "10" / "exe").symlink_to("/usr/bin/emulationstation")
    for name in ("Album one", "Album two"):
        (folder / name).mkdir(parents=True)
        (folder / name / "Track.opus").touch()
    (proc / "10" / "fd" / "3").symlink_to(folder / "Album one" / "Track.opus")
    (folder / "favorites.m3u").write_text(
        f"Album one/Track.opus;Same title\n{folder}/Album one/Track.opus;Duplicate listing\n"
        "Album two/Track.opus;Same title\n/usr/share/batocera/music/Factory.opus;Stock favorite\n"
    )
    library = read_library(tmp_path, proc, None)
    assert library.tracks == ("Album one/Track.opus", "Album two/Track.opus")
    assert library.playing == "Track"
    assert library.favorites == (
        ("", "Same title · Album one/Track.opus"), ("", "Same title · Album two/Track.opus"), ("", "Stock favorite"),
    )


def test_now_playing_recognizes_the_stock_fallback_without_a_user_music_folder(tmp_path: Path) -> None:
    proc = tmp_path / "proc"
    (proc / "10" / "fd").mkdir(parents=True)
    (proc / "10" / "exe").symlink_to("/usr/bin/emulationstation")
    (proc / "10" / "fd" / "3").symlink_to("/usr/share/batocera/music/Stock track.opus")
    assert read_library(tmp_path, proc, None).playing == "Stock track"


def test_hard_linked_playlist_is_not_read(tmp_path: Path) -> None:
    folder = tmp_path / "music"
    folder.mkdir()
    source = tmp_path / "other-file"
    source.write_text("Track.mp3;Not a native favorite\n")
    (folder / "favorites.m3u").hardlink_to(source)
    assert read_library(tmp_path, tmp_path / "proc", None).favorites == ()


def test_music_reader_reports_truncated_inventory_and_playlist(tmp_path: Path, monkeypatch) -> None:
    folder = tmp_path / "music"
    folder.mkdir()
    for name in ("One.mp3", "Two.mp3", "Three.mp3"):
        (folder / name).touch()
    (folder / "favorites.m3u").write_bytes(b"x" * 65537)
    monkeypatch.setattr("control_freak.music.MAX_ENTRIES", 1)
    library = read_library(tmp_path, tmp_path / "proc", None)
    assert library.limited
    assert len(library.tracks) <= 1
    assert library.favorites == ()
