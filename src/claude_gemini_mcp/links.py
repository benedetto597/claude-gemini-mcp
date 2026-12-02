"""Cross-platform directory links (NTFS junctions on Windows, symlinks elsewhere)."""
from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

_MOUNT_POINT_TAG = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", None)
_SYMLINK_TAG = getattr(stat, "IO_REPARSE_TAG_SYMLINK", None)
_ATTR_DIR = getattr(stat, "FILE_ATTRIBUTE_DIRECTORY", 0)


def _is_junction_stat(st: os.stat_result) -> bool:
    if _MOUNT_POINT_TAG is None:
        return False
    return getattr(st, "st_reparse_tag", 0) == _MOUNT_POINT_TAG


def _is_symlink_stat(st: os.stat_result) -> bool:
    if stat.S_ISLNK(st.st_mode):
        return True
    if _SYMLINK_TAG is not None and getattr(st, "st_reparse_tag", 0) == _SYMLINK_TAG:
        return True
    return False


def create_dir_link(src: Path, dst: Path) -> None:
    """Create a directory link at dst pointing to src.

    Uses NTFS junctions on Windows (no admin privileges or shell quoting needed)
    and directory symlinks on POSIX systems.
    """
    src_path = Path(src).resolve()
    dst_path = Path(dst)
    if sys.platform == "win32":
        import _winapi
        _winapi.CreateJunction(str(src_path), str(dst_path))
    else:
        os.symlink(str(src_path), str(dst_path), target_is_directory=True)


def is_dir_link(path: Path) -> bool:
    """Return True if path is a symlink or Windows NTFS junction (Python 3.11+ safe)."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return _is_symlink_stat(st) or _is_junction_stat(st)


def remove_dir_link(path: Path) -> None:
    """Remove ONLY a symlink or NTFS junction.

    No-op if path does not exist or is a real directory/file. Never calls rmtree.
    """
    p = Path(path)
    try:
        st = os.lstat(p)
    except (FileNotFoundError, NotADirectoryError):
        return
    if _is_junction_stat(st):
        os.rmdir(p)
    elif _is_symlink_stat(st):
        if sys.platform == "win32" and (getattr(st, "st_file_attributes", 0) & _ATTR_DIR):
            os.rmdir(p)
        else:
            os.unlink(p)
