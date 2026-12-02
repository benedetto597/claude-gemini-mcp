"""Multimedia artifact discovery, header-only dimension parsing, and formatting.

Git-ignored files are never committed or integrated into the task branch, so
``collect_artifacts`` only inspects tracked/committed changes between ``from_ref``
and ``HEAD`` and does not list ignored files.
"""
from __future__ import annotations

import math
import os
import re
import stat
import struct
import subprocess
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import BinaryIO, Literal

ArtifactKind = Literal["image", "video", "audio"]

IMAGE_EXTENSIONS: frozenset[str] = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg"})
VIDEO_EXTENSIONS: frozenset[str] = frozenset({".mp4", ".webm"})
AUDIO_EXTENSIONS: frozenset[str] = frozenset({".mp3", ".wav", ".ogg"})
MEDIA_EXTENSIONS: frozenset[str] = IMAGE_EXTENSIONS | VIDEO_EXTENSIONS | AUDIO_EXTENSIONS
BINARY_MEDIA_EXTENSIONS: frozenset[str] = MEDIA_EXTENSIONS - {".svg"}

_EXT_KIND: dict[str, ArtifactKind] = {
    **{ext: "image" for ext in IMAGE_EXTENSIONS},
    **{ext: "video" for ext in VIDEO_EXTENSIONS},
    **{ext: "audio" for ext in AUDIO_EXTENSIONS},
}

_SVG_MAX_BYTES = 64 * 1024
_JPEG_MAX_MARKERS = 4096
_JPEG_MAX_FILL = 64
_JPEG_SOF_MARKERS = frozenset({
    0xC0, 0xC1, 0xC2, 0xC3,
    0xC5, 0xC6, 0xC7,
    0xC9, 0xCA, 0xCB,
    0xCD, 0xCE, 0xCF,
})
_JPEG_STANDALONE_MARKERS = frozenset({0x01, 0xD0, 0xD1, 0xD2, 0xD3, 0xD4, 0xD5, 0xD6, 0xD7, 0xD8})

_SVG_OPEN_RE = re.compile(r"<svg(?![A-Za-z0-9_-])", re.IGNORECASE)
_SVG_WIDTH_RE = re.compile(r"""(?:^|\s)width\s*=\s*(?:"([^"]*)"|'([^']*)')""", re.IGNORECASE)
_SVG_HEIGHT_RE = re.compile(r"""(?:^|\s)height\s*=\s*(?:"([^"]*)"|'([^']*)')""", re.IGNORECASE)
_SVG_VIEWBOX_RE = re.compile(r"""(?:^|\s)viewBox\s*=\s*(?:"([^"]*)"|'([^']*)')""", re.IGNORECASE)
_SVG_NUM_RE = re.compile(r"^\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*(?:px)?\s*$", re.IGNORECASE)


@dataclass(frozen=True)
class Artifact:
    path: str
    abs_path: str
    size_bytes: int
    width: int | None
    height: int | None
    kind: ArtifactKind


def media_kind(path: str) -> ArtifactKind | None:
    """Return 'image' | 'video' | 'audio' for a multimedia path, else None."""
    ext = PurePosixPath(path.replace("\\", "/")).suffix.lower()
    return _EXT_KIND.get(ext)


def is_media_path(path: str) -> bool:
    return media_kind(path) is not None


def is_binary_media_path(path: str) -> bool:
    ext = PurePosixPath(path.replace("\\", "/")).suffix.lower()
    return ext in BINARY_MEDIA_EXTENSIONS


def format_size(size_bytes: int) -> str:
    """Format byte count as 'N.N KB' below 1 MB, otherwise 'N.N MB'."""
    size = max(0, int(size_bytes))
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


def format_artifact(artifact: Artifact) -> str:
    """Single-line human-readable representation shared by reports and list_artifacts."""
    if artifact.width is not None and artifact.height is not None:
        meta = f"{format_size(artifact.size_bytes)}, {artifact.width}x{artifact.height}"
    else:
        meta = format_size(artifact.size_bytes)
    return f"{artifact.path} ({meta}) · {artifact.abs_path}"


def _valid_dims(w: int, h: int) -> tuple[int, int] | None:
    return (w, h) if w > 0 and h > 0 else None


def _parse_png(fh: BinaryIO) -> tuple[int, int] | None:
    hdr = fh.read(24)
    if len(hdr) < 24 or hdr[:8] != b"\x89PNG\r\n\x1a\n" or hdr[12:16] != b"IHDR":
        return None
    w, h = struct.unpack(">II", hdr[16:24])
    return _valid_dims(w, h)


def _parse_gif(fh: BinaryIO) -> tuple[int, int] | None:
    hdr = fh.read(10)
    if len(hdr) < 10 or hdr[:6] not in (b"GIF87a", b"GIF89a"):
        return None
    w, h = struct.unpack("<HH", hdr[6:10])
    return _valid_dims(w, h)


def _parse_webp(fh: BinaryIO) -> tuple[int, int] | None:
    hdr = fh.read(30)
    if len(hdr) < 25 or hdr[:4] != b"RIFF" or hdr[8:12] != b"WEBP":
        return None
    chunk = hdr[12:16]
    if chunk == b"VP8 ":
        if len(hdr) < 30 or hdr[23:26] != b"\x9d\x01\x2a":
            return None
        w = struct.unpack("<H", hdr[26:28])[0] & 0x3FFF
        h = struct.unpack("<H", hdr[28:30])[0] & 0x3FFF
        return _valid_dims(w, h)
    if chunk == b"VP8L":
        if hdr[20] != 0x2F:
            return None
        bits = struct.unpack("<I", hdr[21:25])[0]
        w = (bits & 0x3FFF) + 1
        h = ((bits >> 14) & 0x3FFF) + 1
        return _valid_dims(w, h)
    if chunk == b"VP8X":
        if len(hdr) < 30:
            return None
        w = int.from_bytes(hdr[24:27], "little") + 1
        h = int.from_bytes(hdr[27:30], "little") + 1
        return _valid_dims(w, h)
    return None


def _parse_jpeg(fh: BinaryIO) -> tuple[int, int] | None:
    if fh.read(2) != b"\xff\xd8":
        return None
    for _ in range(_JPEG_MAX_MARKERS):
        prefix = fh.read(1)
        if not prefix or prefix[0] != 0xFF:
            return None
        marker = 0xFF
        for _ in range(_JPEG_MAX_FILL):
            nxt = fh.read(1)
            if not nxt:
                return None
            marker = nxt[0]
            if marker != 0xFF:
                break
        else:
            return None
        if marker in (0x00, 0xD9, 0xDA):
            return None
        if marker in _JPEG_STANDALONE_MARKERS:
            continue
        len_raw = fh.read(2)
        if len(len_raw) < 2:
            return None
        seg_len = struct.unpack(">H", len_raw)[0]
        if seg_len < 2:
            return None
        if marker in _JPEG_SOF_MARKERS:
            if seg_len < 7:
                return None
            data = fh.read(5)
            if len(data) < 5:
                return None
            h, w = struct.unpack(">HH", data[1:5])
            return _valid_dims(w, h)
        fh.seek(seg_len - 2, os.SEEK_CUR)
    return None


def _svg_positive_int(raw: str | None) -> int | None:
    if not raw:
        return None
    m = _SVG_NUM_RE.match(raw)
    if not m:
        return None
    try:
        val = float(m.group(1))
    except ValueError:
        return None
    if not math.isfinite(val) or val <= 0:
        return None
    rounded = int(round(val))
    return rounded if rounded > 0 else None


def _svg_attr(pattern: re.Pattern[str], attrs: str) -> str | None:
    m = pattern.search(attrs)
    if not m:
        return None
    return m.group(1) if m.group(1) is not None else m.group(2)


def _strip_svg_comments(text: str) -> str:
    """Remove XML comments in linear time; an unclosed '<!--' omits the remainder."""
    out: list[str] = []
    pos = 0
    n = len(text)
    while pos < n:
        start = text.find("<!--", pos)
        if start == -1:
            out.append(text[pos:])
            break
        out.append(text[pos:start])
        end = text.find("-->", start + 4)
        if end == -1:
            break
        pos = end + 3
    return "".join(out)


def _extract_svg_attrs(text: str) -> str | None:
    """Find the first <svg ...> opening tag attributes in linear time."""
    m = _SVG_OPEN_RE.search(text)
    if not m:
        return None
    end = text.find(">", m.end())
    if end == -1:
        return None
    return text[m.end():end]


def _parse_svg(fh: BinaryIO) -> tuple[int, int] | None:
    raw = fh.read(_SVG_MAX_BYTES)
    if not raw:
        return None
    text = _strip_svg_comments(raw.decode("utf-8", errors="ignore"))
    attrs = _extract_svg_attrs(text)
    if attrs is None:
        return None
    w = _svg_positive_int(_svg_attr(_SVG_WIDTH_RE, attrs))
    h = _svg_positive_int(_svg_attr(_SVG_HEIGHT_RE, attrs))
    if w is not None and h is not None:
        return (w, h)
    vb = _svg_attr(_SVG_VIEWBOX_RE, attrs)
    if vb:
        parts = [p for p in re.split(r"[\s,]+", vb.strip()) if p]
        if len(parts) == 4:
            try:
                vb_w = float(parts[2])
                vb_h = float(parts[3])
            except ValueError:
                return None
            if math.isfinite(vb_w) and math.isfinite(vb_h) and vb_w > 0 and vb_h > 0:
                rw, rh = int(round(vb_w)), int(round(vb_h))
                return _valid_dims(w or rw, h or rh)
    return None


def _pillow_dimensions(path: Path) -> tuple[int, int] | None:
    try:
        from PIL import Image  # type: ignore[import-not-found]
    except Exception:
        return None
    try:
        with Image.open(path) as img:
            w, h = img.size
            if isinstance(w, int) and isinstance(h, int):
                return _valid_dims(w, h)
    except Exception:
        return None
    return None


def image_dimensions(path: Path, ext: str | None = None) -> tuple[int, int] | None:
    """Read image dimensions from file headers using bounded stdlib reads.

    Uses Pillow as an optional deferred fallback if installed. Never raises:
    corrupt, fictitious, truncated, or unreadable files return None.
    """
    try:
        suffix = (ext if ext is not None else Path(path).suffix).lower()
        parser = {
            ".png": _parse_png,
            ".gif": _parse_gif,
            ".webp": _parse_webp,
            ".jpg": _parse_jpeg,
            ".jpeg": _parse_jpeg,
            ".svg": _parse_svg,
        }.get(suffix)
        if parser is not None:
            with Path(path).open("rb") as fh:
                dims = parser(fh)
            if dims is not None:
                return dims
        if suffix != ".svg":
            return _pillow_dimensions(Path(path))
    except Exception:
        return None
    return None


def _has_symlink_component(root: Path, parts: tuple[str, ...]) -> bool:
    cur = root
    for part in parts:
        cur = cur / part
        try:
            if cur.is_symlink():
                return True
        except OSError:
            return True
    return False


def collect_artifacts(worktree: Path, from_ref: str, to_ref: str = "HEAD") -> list[Artifact]:
    """Return multimedia artifacts added or modified between ``from_ref`` and ``to_ref``.

    Sorted by relative POSIX path. Deleted files, git-ignored files, symlinks,
    non-regular files, and any path resolving outside ``worktree`` are omitted.
    """
    from .git_ops import GitError

    wt = Path(worktree)
    if not wt.is_dir():
        return []

    proc = subprocess.run(
        ["git", "diff", "--name-only", "-z", "--no-renames", "--diff-filter=d", from_ref, to_ref],
        cwd=str(wt),
        capture_output=True,
        stdin=subprocess.DEVNULL,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).decode("utf-8", errors="replace").strip()
        raise GitError(f"git diff --name-only -z {from_ref} {to_ref}: {err}")

    wt_resolved = wt.resolve()
    wt_abs = wt if wt.is_absolute() else wt_resolved

    artifacts: list[Artifact] = []
    for raw_bytes in proc.stdout.split(b"\x00"):
        if not raw_bytes:
            continue
        rel = raw_bytes.decode("utf-8", errors="replace").replace("\\", "/")
        kind = media_kind(rel)
        if kind is None:
            continue
        posix = PurePosixPath(rel)
        if posix.is_absolute() or not posix.parts or ".." in posix.parts:
            continue
        if _has_symlink_component(wt_abs, posix.parts):
            continue
        candidate = wt_abs / posix
        try:
            st = candidate.lstat()
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        try:
            resolved = candidate.resolve(strict=True)
        except OSError:
            continue
        if not resolved.is_relative_to(wt_resolved):
            continue

        width: int | None = None
        height: int | None = None
        if kind == "image":
            dims = image_dimensions(candidate, posix.suffix.lower())
            if dims is not None:
                width, height = dims

        artifacts.append(Artifact(
            path=rel,
            abs_path=str(candidate),
            size_bytes=st.st_size,
            width=width,
            height=height,
            kind=kind,
        ))

    artifacts.sort(key=lambda a: a.path)
    return artifacts
