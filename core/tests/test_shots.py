"""clear_shots, only ever on a temp folder."""
from __future__ import annotations

from pathlib import Path

from timmy_core.tools.shots import clear_shots


def _touch(p: Path) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"x")
    return p


def test_deletes_images_here_and_in_session_folders_only(tmp_path):
    shots = tmp_path / "shots"
    gone = [_touch(shots / n) for n in ("a.png", "b.jpg", "C.PNG", ".hidden.png", "s1/d.png", "s2/e.jpg")]
    kept = [_touch(shots / n) for n in ("notes.txt", "a.png.txt", "png", "s1/log.json", "s1/deep/f.png")]
    kept.append(_touch(tmp_path / "outside.png"))
    (shots / "folder.png").mkdir()
    assert clear_shots(shots) == len(gone)
    assert not any(p.exists() for p in gone) and all(p.exists() for p in kept)
    assert (shots / "folder.png").is_dir() and (shots / "s2").is_dir()
    assert clear_shots(shots) == 0


def test_never_follows_symlinks(tmp_path):
    shots, other = tmp_path / "shots", tmp_path / "other"
    photo = _touch(other / "photo.png")
    shots.mkdir()
    (shots / "link.png").symlink_to(photo)
    (shots / "session").symlink_to(other, target_is_directory=True)
    assert clear_shots(str(shots)) == 0
    assert photo.exists() and (shots / "link.png").is_symlink() and (shots / "session").is_symlink()
    (tmp_path / "shots-link").symlink_to(other, target_is_directory=True)
    assert clear_shots(tmp_path / "shots-link") == 0
    assert photo.exists()


def test_missing_folder_or_a_file(tmp_path):
    assert clear_shots(tmp_path / "nope") == 0
    f = _touch(tmp_path / "file.png")
    assert clear_shots(f) == 0 and f.exists()


def test_core_clears_screenshots_unless_told_to_keep_them(tmp_path):
    from types import SimpleNamespace

    from timmy_core.cli import _clear_shots
    shots = tmp_path / "shots"
    shots.mkdir()
    for persist, left in ((True, 1), (False, 0)):
        (shots / "a.png").write_bytes(b"x")
        cfg = SimpleNamespace(run_dir=tmp_path, data={"safety": {"screenshots": {"persist": persist}}})
        _clear_shots(cfg)
        assert len(list(shots.iterdir())) == left
