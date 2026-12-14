"""Run on the filesystem that holds pytest's tmp_path (APFS on macOS; XFS/Btrfs in CI on Linux).

Reflink tests skip when the filesystem cannot clone, unless SNAKEMOLT_REQUIRE_REFLINK=1 (CI sets
it on runners whose filesystem must support reflinks).
"""

import os

import pytest

from snakemolt import reuse

pytestmark = pytest.mark.fs


def test_reflink_is_independent_copy_on_write(tmp_path, reflinks):
    src, dst = tmp_path / "src.bin", tmp_path / "dst.bin"
    src.write_bytes(os.urandom(1 << 20))
    os.chmod(src, 0o640)
    reuse.clone(src, dst)
    assert dst.read_bytes() == src.read_bytes()
    assert os.stat(dst).st_ino != os.stat(src).st_ino
    assert oct(os.stat(dst).st_mode & 0o777) == "0o640"
    with open(dst, "r+b") as f:
        f.write(b"changed")
    assert src.read_bytes()[:7] != b"changed"


def test_hardlink_and_copy(tmp_path):
    src = tmp_path / "s"
    src.write_text("x")
    reuse.transfer("hardlink", src, tmp_path / "h")
    reuse.transfer("copy", src, tmp_path / "c")
    assert os.stat(tmp_path / "h").st_ino == os.stat(src).st_ino
    assert os.stat(tmp_path / "c").st_ino != os.stat(src).st_ino


def test_times_kept_for_files_and_links(tmp_path):
    src = tmp_path / "s"
    src.write_text("x")
    os.utime(src, ns=(1_000_000_000_000_000_000, 1_500_000_000_000_000_000))
    os.symlink("s", tmp_path / "l")
    os.utime(tmp_path / "l", ns=(1_200_000_000_000_000_000, 1_200_000_000_000_000_000), follow_symlinks=False)
    reuse.transfer("copy", src, tmp_path / "d")
    reuse.keep_times(src, tmp_path / "d")
    os.symlink("d", tmp_path / "m")
    reuse.keep_times(tmp_path / "l", tmp_path / "m", follow=False)
    assert os.stat(tmp_path / "d").st_mtime_ns == 1_500_000_000_000_000_000
    assert os.lstat(tmp_path / "m").st_mtime_ns == 1_200_000_000_000_000_000
