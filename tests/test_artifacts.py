"""Unit and integration tests for multimedia artifacts, diffs, reports, and MCP endpoints."""
from __future__ import annotations

import base64
import os
import struct
import subprocess
import sys
import time
import types
import zlib
from pathlib import Path

import anyio
import pytest
from mcp.shared.exceptions import McpError
from mcp.shared.memory import create_connected_server_and_client_session
from pydantic import AnyUrl

from claude_gemini_mcp import artifacts as art_mod
from claude_gemini_mcp import git_ops as g
from claude_gemini_mcp.artifacts import (
    MEDIA_EXTENSIONS,
    Artifact,
    collect_artifacts,
    format_artifact,
    format_size,
    image_dimensions,
)
from claude_gemini_mcp.models import AcceptanceCriterion, Task, TaskStatus
from claude_gemini_mcp.orchestrator import Orchestrator, ToolError
from claude_gemini_mcp.report import build_report
from claude_gemini_mcp.server import build_server
from claude_gemini_mcp.store import TaskStore
from conftest import git


def _make_png(w: int, h: int) -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
        + chunk(b"IEND", b"")
    )


def _make_gif(w: int, h: int, version: bytes = b"GIF89a") -> bytes:
    return version + struct.pack("<HH", w, h) + b"\x00\x00\x00;"


def _make_jpeg(w: int, h: int, sof_marker: int = 0xC0, with_exif: bool = False) -> bytes:
    out = bytearray(b"\xff\xd8")
    if with_exif:
        exif_payload = b"Exif\x00\x00" + b"X" * 128
        out += b"\xff\xe1" + struct.pack(">H", len(exif_payload) + 2) + exif_payload
    # Add fill FF bytes before SOF marker
    sof_payload = struct.pack(">BHHB", 8, h, w, 3) + b"\x01\x11\x00\x02\x11\x00\x03\x11\x00"
    out += b"\xff\xff" + bytes([sof_marker]) + struct.pack(">H", len(sof_payload) + 2) + sof_payload
    out += b"\xff\xd9"
    return bytes(out)


def _make_webp_vp8(w: int, h: int) -> bytes:
    # 3-byte frame tag + 3-byte start code + 2-byte w + 2-byte h
    payload = b"\x00\x00\x00\x9d\x01\x2a" + struct.pack("<HH", w & 0x3FFF, h & 0x3FFF)
    riff_body = b"WEBP" + b"VP8 " + struct.pack("<I", len(payload)) + payload
    return b"RIFF" + struct.pack("<I", len(riff_body)) + riff_body


def _make_webp_vp8l(w: int, h: int) -> bytes:
    bits = ((w - 1) & 0x3FFF) | (((h - 1) & 0x3FFF) << 14)
    payload = b"\x2f" + struct.pack("<I", bits)
    riff_body = b"WEBP" + b"VP8L" + struct.pack("<I", len(payload)) + payload
    return b"RIFF" + struct.pack("<I", len(riff_body)) + riff_body


def _make_webp_vp8x(w: int, h: int) -> bytes:
    payload = (
        b"\x00\x00\x00\x00"
        + (w - 1).to_bytes(3, "little")
        + (h - 1).to_bytes(3, "little")
    )
    riff_body = b"WEBP" + b"VP8X" + struct.pack("<I", len(payload)) + payload
    return b"RIFF" + struct.pack("<I", len(riff_body)) + riff_body


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _tool_text(res) -> str:
    return "".join(c.text for c in res.content if getattr(c, "type", "") == "text")


def _res_text(res) -> str:
    return "".join(c.text for c in res.contents)


# ---------- format_size & extensions ----------


def test_format_size_kb_and_mb():
    assert format_size(0) == "0.0 KB"
    assert format_size(512) == "0.5 KB"
    assert format_size(1024) == "1.0 KB"
    assert format_size(1024 * 1024 - 1) == "1024.0 KB"
    assert format_size(1024 * 1024) == "1.0 MB"
    assert format_size(int(2.5 * 1024 * 1024)) == "2.5 MB"


def test_media_extensions_complete():
    expected = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg", ".mp4", ".webm", ".mp3", ".wav", ".ogg"}
    assert expected == set(MEDIA_EXTENSIONS)


# ---------- image_dimensions: every format + corrupt/truncated ----------


def test_image_dimensions_all_formats(tmp_path):
    cases = [
        ("a.png", _make_png(320, 240), (320, 240)),
        ("b.gif", _make_gif(64, 48, b"GIF87a"), (64, 48)),
        ("c.GIF", _make_gif(128, 96, b"GIF89a"), (128, 96)),
        ("d.jpg", _make_jpeg(800, 600, sof_marker=0xC0, with_exif=True), (800, 600)),
        ("e.jpeg", _make_jpeg(1920, 1080, sof_marker=0xC2, with_exif=False), (1920, 1080)),
        ("f.webp", _make_webp_vp8(512, 384), (512, 384)),
        ("g.webp", _make_webp_vp8l(1024, 768), (1024, 768)),
        ("h.webp", _make_webp_vp8x(4000, 3000), (4000, 3000)),
        ("i.svg", b'<svg xmlns="http://www.w3.org/2000/svg" width="150px" height="90px"></svg>', (150, 90)),
        ("j.svg", b'<!-- <svg width="999" height="999"> -->\n<svg viewBox="0 0 640 480"></svg>', (640, 480)),
        ("k.svg", b'<svg width="100%" height="100%" stroke-width="5" viewBox="0, 0, 200.4, 100.6"></svg>', (200, 101)),
    ]
    for name, raw, expected in cases:
        p = tmp_path / name
        p.write_bytes(raw)
        assert image_dimensions(p) == expected, f"failed for {name}"


def test_image_dimensions_corrupt_and_truncated_never_raise(tmp_path):
    corrupt_cases = [
        ("empty.png", b""),
        ("trunc.png", b"\x89PNG\r\n\x1a\n\x00\x00"),
        ("zero.png", _make_png(0, 10)),
        ("badchunk.png", b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\x0dXXXX" + b"\x00" * 16),
        ("trunc.gif", b"GIF89a\x01"),
        ("zero.gif", _make_gif(0, 0)),
        ("trunc.jpg", b"\xff\xd8\xff"),
        ("badseg.jpg", b"\xff\xd8\xff\xe1\x00\x01"),
        ("eof_sof.jpg", b"\xff\xd8\xff\xc0\x00\x09\x08\x00"),
        ("sos_only.jpg", b"\xff\xd8\xff\xda\x00\x00"),
        ("garbage.jpg", b"not a jpeg at all"),
        ("trunc.webp", b"RIFF\x00\x00\x00\x00WEBP"),
        ("bad_vp8.webp", b"RIFF\x20\x00\x00\x00WEBPVP8 \x0a\x00\x00\x00" + b"\x00" * 10),
        ("bad_vp8l.webp", b"RIFF\x20\x00\x00\x00WEBPVP8L\x05\x00\x00\x00\x00\x00\x00\x00\x00"),
        ("bad_vp8x.webp", b"RIFF\x10\x00\x00\x00WEBPVP8X\x04\x00\x00\x00\x00\x00\x00\x00"),
        ("trunc.svg", b"<svg width='10'"),
        ("pct_only.svg", b'<svg width="100%" height="100%"></svg>'),
        ("neg_vb.svg", b'<svg viewBox="0 0 -10 20"></svg>'),
        ("huge_prefix.svg", b" " * (70 * 1024) + b'<svg width="50" height="50"></svg>'),
    ]
    for name, raw in corrupt_cases:
        p = tmp_path / name
        p.write_bytes(raw)
        assert image_dimensions(p) is None, f"expected None for {name}"

    assert image_dimensions(tmp_path / "does_not_exist.png") is None


def test_parse_svg_linear_on_repeated_unclosed_tokens(tmp_path):
    cases = [
        ("unclosed_comments.svg", b"<!--" * 16384),
        ("unclosed_svg_tags.svg", b"<svg " * 13107),
    ]
    for name, raw in cases:
        p = tmp_path / name
        p.write_bytes(raw)
        t0 = time.perf_counter()
        assert image_dimensions(p) is None
        assert time.perf_counter() - t0 < 1.0, f"parsing {name} was too slow"

    valid_many_comments = tmp_path / "many_comments.svg"
    valid_many_comments.write_bytes(b"<!--c-->" * 2000 + b'<svg width="40" height="30"></svg>')
    t0 = time.perf_counter()
    assert image_dimensions(valid_many_comments) == (40, 30)
    assert time.perf_counter() - t0 < 1.0


def test_image_dimensions_pillow_fallback(tmp_path, monkeypatch):
    # A valid PNG saved under a .jpg extension fails the JPEG header parser,
    # so the deferred Pillow fallback (if installed) can still return dimensions.
    p = tmp_path / "misnamed.jpg"
    p.write_bytes(_make_png(77, 55))

    class _FakeImg:
        size = (77, 55)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    fake_image = types.SimpleNamespace(open=lambda path: _FakeImg())
    fake_pil = types.ModuleType("PIL")
    fake_pil.Image = fake_image
    monkeypatch.setitem(sys.modules, "PIL", fake_pil)
    monkeypatch.setitem(sys.modules, "PIL.Image", fake_image)

    assert image_dimensions(p) == (77, 55)


# ---------- collect_artifacts ----------


@pytest.fixture
def wt(git_repo, tmp_path):
    path = tmp_path / "wt dir" / "T-0001"
    g.create_worktree(git_repo, path, "gemini/T-0001", g.head_commit(git_repo))
    return path


def test_collect_artifacts_tildes_spaces_uppercase_deleted_modified_ignored(wt):
    # Seed initial media files in base commit so we can test modified and deleted
    (wt / "media").mkdir()
    (wt / "media" / "keep.png").write_bytes(_make_png(10, 10))
    (wt / "media" / "old.wav").write_bytes(b"RIFF" + b"\x00" * 40)
    (wt / ".gitignore").write_text("ignored/\n", encoding="utf-8")
    base = g.commit_all(wt, "base media")
    assert base is not None

    # Modify keep.png, delete old.wav, add files with spaces/accents/uppercase, and create ignored file
    (wt / "media" / "keep.png").write_bytes(_make_png(25, 35))
    (wt / "media" / "old.wav").unlink()
    accented = wt / "carpeta con espacios" / "canción ñ.MP3"
    accented.parent.mkdir(parents=True, exist_ok=True)
    accented.write_bytes(b"ID3" + b"\x01" * 100)
    upper_img = wt / "media" / "FOTO.PNG"
    upper_img.write_bytes(_make_png(12, 14))
    (wt / "media" / "clip.WEBM").write_bytes(b"\x1a\x45\xdf\xa3" + b"\x00" * 50)
    (wt / "media" / "code.py").write_text("X = 1\n", encoding="utf-8")
    (wt / "ignored").mkdir()
    (wt / "ignored" / "secret.png").write_bytes(_make_png(9, 9))
    g.commit_all(wt, "media updates")

    items = collect_artifacts(wt, base)
    paths = [a.path for a in items]
    assert paths == sorted(paths)
    assert paths == [
        "carpeta con espacios/canción ñ.MP3",
        "media/FOTO.PNG",
        "media/clip.WEBM",
        "media/keep.png",
    ]
    by_path = {a.path: a for a in items}
    assert by_path["media/keep.png"].width == 25 and by_path["media/keep.png"].height == 35
    assert by_path["media/keep.png"].kind == "image"
    assert by_path["media/FOTO.PNG"].width == 12 and by_path["media/FOTO.PNG"].height == 14
    assert by_path["carpeta con espacios/canción ñ.MP3"].kind == "audio"
    assert by_path["carpeta con espacios/canción ñ.MP3"].width is None
    assert by_path["media/clip.WEBM"].kind == "video"
    assert by_path["carpeta con espacios/canción ñ.MP3"].abs_path == str(wt / "carpeta con espacios/canción ñ.MP3")


def test_collect_artifacts_skips_symlinks_inside_and_outside_worktree(wt, tmp_path):
    base = g.head_commit(wt)
    real_img = wt / "real.png"
    real_img.write_bytes(_make_png(20, 20))
    outside_img = tmp_path / "outside.png"
    outside_img.write_bytes(_make_png(30, 30))

    inside_link = wt / "link_in.png"
    outside_link = wt / "link_out.png"
    try:
        os.symlink(real_img, inside_link)
        os.symlink(outside_img, outside_link)
    except OSError:
        pytest.skip("la plataforma/permisos no permiten crear symlinks")

    g.commit_all(wt, "add real and symlinks")
    items = collect_artifacts(wt, base)
    assert [a.path for a in items] == ["real.png"]


# ---------- report caps ----------


def _sample_task() -> Task:
    return Task(
        id="T-0009",
        repo_path="r",
        base_branch="main",
        base_commit="abc",
        branch="gemini/T-0009",
        worktree_path="w",
        title="t",
        spec="s",
        acceptance_criteria=[AcceptanceCriterion(id="AC-1", description="check", type="command", command="true", status="pass")],
        status=TaskStatus.CHECKS_PASSED,
        outer_round=1,
    )


def test_report_artifact_caps_never_cut_abs_path_and_keep_metrics():
    long_dir = "C:\\worktrees\\" + ("carpeta_larga\\" * 6)
    arts = [
        Artifact(
            path=f"media/img_{i:02d}.png",
            abs_path=f"{long_dir}media\\img_{i:02d}.png",
            size_bytes=2048,
            width=100,
            height=50,
            kind="image",
        )
        for i in range(15)
    ]
    task = _sample_task()

    # Plenty of budget: shows level 0 cap (10) + "+5 más (usa list_artifacts)" with full abs paths
    rep = build_report(task, [], 3000, artifacts=arts)
    assert len(rep) <= 3000
    assert "Artefactos multimedia:" in rep
    assert "+5 más (usa list_artifacts)" in rep
    assert "Métricas:" in rep
    for line in rep.splitlines():
        if "media/img_" in line:
            assert line.endswith(".png")

    # Tight budget that forces max_artifacts=0 level: count-only line with list_artifacts, no cut paths
    rep_tight = build_report(task, [], 360, artifacts=arts)
    assert len(rep_tight) <= 360
    assert "Artefactos multimedia: 15 (usa list_artifacts)" in rep_tight
    assert "Métricas:" in rep_tight
    assert long_dir not in rep_tight


def test_orchestrator_report_survives_collect_artifacts_error(fake_agy, git_repo, monkeypatch):
    settings, set_calls, _ = fake_agy
    set_calls([{"writes": {"src/x.py": "X = 1\n"}}])
    orch = Orchestrator(settings, TaskStore(settings.db_path))
    try:
        tid = orch.create_task(
            str(git_repo), "resilient", "spec",
            [{"id": "AC-1", "description": "ok", "type": "command", "command": "true"}],
        ).split()[0]

        def boom(*args, **kwargs):
            raise RuntimeError("boom")

        monkeypatch.setattr("claude_gemini_mcp.orchestrator.collect_artifacts", boom)
        rep = orch.run_task(tid, wait_seconds=60)
        assert "checks_passed" in rep
        assert "Artefactos multimedia" not in rep
        assert "Métricas:" in rep
    finally:
        orch.shutdown()


# ---------- get_diff & full_diff ----------


def test_diff_and_full_diff_media_rules_gitattributes_svg_brackets_and_blob_sizes(wt):
    # Force git to treat .mp3 as diffable text via .gitattributes!
    (wt / ".gitattributes").write_text("*.mp3 diff\n*.png diff\n", encoding="utf-8")
    (wt / "media" / "[draft]").mkdir(parents=True)
    (wt / "media" / "[draft]" / "edit.png").write_bytes(b"OLD_PNG_TEXT\n" * 10)
    (wt / "media" / "[draft]" / "gone.ogg").write_bytes(b"GONE_OGG_TEXT\n" * 5)
    base = g.commit_all(wt, "base")
    assert base is not None

    # Modify edit.png, delete gone.ogg, add fake-text mp3, svg, normal bin, and text code
    (wt / "media" / "[draft]" / "edit.png").write_bytes(b"NEW_PNG_TEXT\n" * 40)
    (wt / "media" / "[draft]" / "gone.ogg").unlink()
    (wt / "media" / "[draft]" / "canción ñ.MP3").write_bytes(b"AUDIO_SIN_NUL\n" * 100)
    (wt / "media" / "[draft]" / "icon.svg").write_text('<svg width="10" height="10"></svg>\n', encoding="utf-8")
    (wt / "media" / "[draft]" / "code.py").write_text("HELLO = 1\n", encoding="utf-8")
    (wt / "other.bin").write_bytes(b"\x00\x01\x02\xff" * 20)
    g.commit_all(wt, "changes")

    # Overwrite working tree file on disk (uncommitted) to prove blob sizes come from git, not disk
    (wt / "media" / "[draft]" / "edit.png").write_bytes(b"X" * (2 * 1024 * 1024))

    full = g.full_diff(wt, base)
    assert "AUDIO_SIN_NUL" not in full
    assert "NEW_PNG_TEXT" not in full
    assert "OLD_PNG_TEXT" not in full
    assert "GONE_OGG_TEXT" not in full
    assert "HELLO = 1" in full
    assert '<svg width="10" height="10"></svg>' in full
    assert "Binary files" in full and "other.bin" in full
    assert "[binario multimedia] media/[draft]/canción ñ.MP3 (añadido, 0.0 KB → 1.4 KB)" in full
    assert "[binario multimedia] media/[draft]/edit.png (modificado, 0.1 KB → 0.5 KB)" in full
    assert "[binario multimedia] media/[draft]/gone.ogg (eliminado, 0.1 KB → 0.0 KB)" in full
    assert "2.0 MB" not in full  # must NOT come from uncommitted disk file

    # get_diff on single multimedia file with brackets, spaces, accents
    single = g.diff(wt, base, "media/[draft]/canción ñ.MP3", 50)
    assert single == "[binario multimedia] media/[draft]/canción ñ.MP3 (añadido, 0.0 KB → 1.4 KB)"

    # get_diff on directory with brackets includes text/svg + multimedia summaries in that dir, excludes other.bin
    dir_diff = g.diff(wt, base, "media/[draft]", 200)
    assert "HELLO = 1" in dir_diff
    assert '<svg width="10" height="10"></svg>' in dir_diff
    assert "other.bin" not in dir_diff
    assert dir_diff.count("[binario multimedia]") == 3

    # max_lines counts media summaries too
    capped = g.diff(wt, base, "media/[draft]", 2)
    assert len(capped.splitlines()) == 3
    assert "truncado" in capped


def test_diff_glob_fallback_and_literal_brackets(wt):
    base = g.head_commit(wt)
    (wt / "media").mkdir()
    (wt / "media" / "a.png").write_bytes(_make_png(10, 10))
    (wt / "media" / "b.png").write_bytes(_make_png(20, 20))
    (wt / "media" / "clip.mp4").write_bytes(b"FAKE_MP4_TEXT\n" * 5)
    (wt / "media" / "note.txt").write_text("MEDIA_NOTE = 1\n", encoding="utf-8")
    (wt / "src" / "app.py").write_text("def add(a, b):\n    return a + b + 42\n", encoding="utf-8")
    (wt / "src" / "extra.py").write_text("EXTRA = True\n", encoding="utf-8")
    # Both a literal '[draft]' dir and a 'd' dir that a glob '[draft]' would match
    (wt / "media" / "[draft]").mkdir()
    (wt / "media" / "[draft]" / "one.png").write_bytes(_make_png(5, 5))
    (wt / "media" / "[draft]" / "info.txt").write_text("BRACKET_LITERAL\n", encoding="utf-8")
    (wt / "media" / "d").mkdir()
    (wt / "media" / "d" / "other.png").write_bytes(_make_png(6, 6))
    (wt / "media" / "d" / "other.txt").write_text("GLOB_CHARCLASS\n", encoding="utf-8")
    g.commit_all(wt, "glob and brackets")

    # Glob 'media/*.png' summarizes only PNGs under media/ (no mp4, no text)
    png_glob = g.diff(wt, base, "media/*.png", 100)
    png_lines = png_glob.splitlines()
    assert len(png_lines) == 4
    assert all(line.startswith("[binario multimedia] ") and line.split()[2].endswith(".png") for line in png_lines)
    assert "media/a.png" in png_glob
    assert "media/b.png" in png_glob
    assert "clip.mp4" not in png_glob
    assert "MEDIA_NOTE" not in png_glob

    # Glob 'src/*.py' returns text diff for Python files in src/
    src_glob = g.diff(wt, base, "src/*.py", 100)
    assert "return a + b + 42" in src_glob
    assert "EXTRA = True" in src_glob
    assert "[binario multimedia]" not in src_glob
    assert "MEDIA_NOTE" not in src_glob

    # Mixed glob 'media/*' includes text diff and binary media summaries, never raw media bytes
    mixed_glob = g.diff(wt, base, "media/*", 200)
    assert "MEDIA_NOTE = 1" in mixed_glob
    assert "FAKE_MP4_TEXT" not in mixed_glob
    assert "[binario multimedia] media/clip.mp4" in mixed_glob
    assert "[binario multimedia] media/a.png" in mixed_glob

    # Literal path with brackets matches 'media/[draft]' only, NOT 'media/d'
    bracket_dir = g.diff(wt, base, "media/[draft]", 100)
    assert "BRACKET_LITERAL" in bracket_dir
    assert "[binario multimedia] media/[draft]/one.png" in bracket_dir
    assert "GLOB_CHARCLASS" not in bracket_dir
    assert "media/d/other.png" not in bracket_dir

    bracket_file = g.diff(wt, base, "media/[draft]/one.png", 100)
    assert bracket_file.startswith("[binario multimedia] media/[draft]/one.png ")
    assert "media/d/other.png" not in bracket_file


def test_full_diff_without_media_is_byte_identical_to_git(wt):
    base = g.head_commit(wt)
    (wt / "src" / "app.py").write_text("def add(a, b):\n    return a + b + 1\n", encoding="utf-8")
    (wt / "icon.svg").write_text('<svg width="20" height="20"></svg>\n', encoding="utf-8")
    g.commit_all(wt, "text and svg only")

    raw = subprocess.run(
        ["git", "diff", "--no-color", base, "HEAD"],
        cwd=str(wt), capture_output=True, check=True,
    ).stdout.decode("utf-8", errors="replace")
    assert g.full_diff(wt, base) == raw


# ---------- MCP tool & resource for artifacts ----------


def test_mcp_list_artifacts_tool_and_resource(fake_agy, git_repo):
    settings, set_calls, _ = fake_agy
    png = _make_png(64, 32)
    set_calls([{"writes_b64": {"assets/banner.png": _b64(png)}}])
    orch = Orchestrator(settings, TaskStore(settings.db_path))
    server = build_server(orch)

    async def flow():
        async with create_connected_server_and_client_session(server._mcp_server) as client:
            created = _tool_text(await client.call_tool("create_task", {
                "repo_path": str(git_repo),
                "title": "mcp artifacts",
                "spec": "create banner",
                "acceptance_criteria": [
                    {"id": "AC-1", "description": "ok", "type": "command", "command": "test -s assets/banner.png"},
                ],
            }))
            tid = created.split()[0]
            await client.call_tool("run_task", {"task_id": tid, "wait_seconds": 60})

            tool_out = _tool_text(await client.call_tool("list_artifacts", {"task_id": tid}))
            res = await client.read_resource(AnyUrl(f"cgm://tasks/{tid}/artifacts"))
            res_out = _res_text(res)
            mime = getattr(res.contents[0], "mimeType", None)

            # Invalid ID raises error
            bad_tool = await client.call_tool("list_artifacts", {"task_id": "../evil"})
            assert bad_tool.isError
            with pytest.raises(McpError):
                await client.read_resource(AnyUrl("cgm://tasks/T-9999/artifacts"))

            # After closing worktree, both tool and resource fail cleanly
            await client.call_tool("finish_task", {"task_id": tid, "action": "keep"})
            closed_tool = await client.call_tool("list_artifacts", {"task_id": tid})
            assert closed_tool.isError and "worktree" in _tool_text(closed_tool)
            with pytest.raises(McpError):
                await client.read_resource(AnyUrl(f"cgm://tasks/{tid}/artifacts"))

            return tid, tool_out, res_out, mime

    try:
        tid, tool_out, res_out, mime = anyio.run(flow)
        wt_path = Path(orch.store.get(tid).worktree_path)
        assert tool_out == res_out
        assert mime == "text/plain"
        assert "assets/banner.png" in tool_out
        assert "64x32" in tool_out
        assert str(wt_path / "assets/banner.png") in tool_out
    finally:
        orch.shutdown()
