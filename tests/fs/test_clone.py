"""Run on the filesystem that holds pytest's tmp_path (APFS on macOS; XFS/Btrfs in CI on Linux).

Reflink tests skip when the filesystem cannot clone, unless SNAKEMOLT_REQUIRE_REFLINK=1 (CI sets
it on runners whose filesystem must support reflinks).
"""

import os

import pytest

from snakemolt import reuse

pytestmark = pytest.mark.fs


def test_reflink_is_independent_copy_on_write(tmp_path, reflinks):
    source_path, clone_path = tmp_path / "src.bin", tmp_path / "dst.bin"
    source_path.write_bytes(os.urandom(1 << 20))
    os.chmod(source_path, 0o640)
    reuse.clone(source_path, clone_path)
    assert clone_path.read_bytes() == source_path.read_bytes()
    assert os.stat(clone_path).st_ino != os.stat(source_path).st_ino
    assert oct(os.stat(clone_path).st_mode & 0o777) == "0o640"
    with open(clone_path, "r+b") as clone_stream:
        clone_stream.write(b"changed")
    assert source_path.read_bytes()[:7] != b"changed"


def test_hardlink_and_copy(tmp_path):
    source_path = tmp_path / "s"
    source_path.write_text("x")
    reuse.transfer("hardlink", source_path, tmp_path / "h")
    reuse.transfer("copy", source_path, tmp_path / "c")
    assert os.stat(tmp_path / "h").st_ino == os.stat(source_path).st_ino
    assert os.stat(tmp_path / "c").st_ino != os.stat(source_path).st_ino


def test_times_kept_for_files_and_links(tmp_path):
    source_path = tmp_path / "s"
    source_path.write_text("x")
    os.utime(source_path, ns=(1_000_000_000_000_000_000, 1_500_000_000_000_000_000))
    os.symlink("s", tmp_path / "l")
    os.utime(tmp_path / "l", ns=(1_200_000_000_000_000_000, 1_200_000_000_000_000_000), follow_symlinks=False)
    reuse.transfer("copy", source_path, tmp_path / "d")
    reuse.keep_times(source_path, tmp_path / "d")
    os.symlink("d", tmp_path / "m")
    reuse.keep_times(tmp_path / "l", tmp_path / "m", follow=False)
    assert os.stat(tmp_path / "d").st_mtime_ns == 1_500_000_000_000_000_000
    assert os.lstat(tmp_path / "m").st_mtime_ns == 1_200_000_000_000_000_000
