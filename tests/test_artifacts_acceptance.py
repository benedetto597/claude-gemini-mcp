"""Aceptación: artefactos multimedia de punta a punta con fake_agy."""
from __future__ import annotations

import base64
import struct
import zlib
from pathlib import Path

import pytest

from claude_gemini_mcp.orchestrator import Orchestrator, ToolError
from claude_gemini_mcp.store import TaskStore
from conftest import git


def _png(w: int, h: int) -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))
    raw = b"".join(b"\x00" + b"\xff\x00\x00" * w for _ in range(h))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


PNG = _png(40, 30)
MP3 = b"ID3\x03\x00\x00\x00\x00\x00\x00" + bytes(range(256)) * 16
# Sin bytes NUL: git lo trataría como texto
MP3_TEXT = b"VOLCADO_DE_AUDIO\n" * 500


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


@pytest.fixture
def orch(fake_agy):
    settings, set_calls, _ = fake_agy
    o = Orchestrator(settings, TaskStore(settings.db_path))
    yield o, set_calls
    o.shutdown()


def _run(o, repo):
    tid = o.create_task(str(repo), "media", "spec", [
        {"id": "AC-1", "description": "d", "type": "command", "command": "test -s media/logo.png"},
    ]).split()[0]
    return tid, o.run_task(tid, wait_seconds=300)


def test_media_end_to_end(orch, git_repo):
    o, set_calls = orch
    set_calls([{
        "writes": {"src/new.py": "CODIGO = 1\n"},
        "writes_b64": {"media/logo.png": _b64(PNG), "media/tono.mp3": _b64(MP3),
                       "media/canción ñ.MP3": _b64(MP3_TEXT)},
    }])
    tid, rep = _run(o, git_repo)
    assert "checks_passed" in rep
    wt = Path(o.store.get(tid).worktree_path)
    assert "Artefactos multimedia:" in rep
    for rel in ("media/logo.png", "media/tono.mp3", "media/canción ñ.MP3"):
        assert rel in rep
        assert str(wt / rel) in rep
    assert "40x30" in rep
    assert "KB" in rep

    listing = o.list_artifacts(tid)
    for rel in ("media/logo.png", "media/tono.mp3", "media/canción ñ.MP3"):
        assert str(wt / rel) in listing
    assert "new.py" not in listing

    for d in (o.get_diff(tid), o.read_task_diff(tid)):
        assert "CODIGO = 1" in d
        assert "VOLCADO_DE_AUDIO" not in d
        assert "GIT binary patch" not in d
        assert "�" not in d
        assert d.count("[binario multimedia]") == 3
        assert "media/logo.png" in d
        assert "media/canción ñ.MP3" in d
    one = o.get_diff(tid, "media/tono.mp3")
    assert "[binario multimedia] media/tono.mp3" in one
    assert "logo.png" not in one

    o.submit_review(tid, "approve")
    assert "merged" in o.finish_task(tid, "merge")
    assert (git_repo / "media/logo.png").read_bytes() == PNG
    assert (git_repo / "media/tono.mp3").read_bytes() == MP3
    assert (git_repo / "media/canción ñ.MP3").read_bytes() == MP3_TEXT
    assert git(git_repo, "status", "--porcelain") == ""
    with pytest.raises(ToolError):
        o.list_artifacts(tid)


def test_corrupt_media_never_breaks_report(orch, git_repo):
    o, set_calls = orch
    set_calls([{"writes_b64": {
        "media/logo.png": _b64(b"\x89PNG\r\n\x1a\n\x00"), "a.jpg": _b64(b"\xff\xd8\xff"),
        "b.webp": _b64(b"RIFF"), "c.gif": _b64(b"GIF8"), "d.svg": _b64(b"<svg"), "e.mp4": "",
    }}])
    tid, rep = _run(o, git_repo)
    assert "checks_passed" in rep
    assert len(o.list_artifacts(tid).splitlines()) >= 6


def test_many_artifacts_respect_report_limit(orch, git_repo):
    o, set_calls = orch
    files = {f"media/imagen_{i:03d}.png": _b64(PNG) for i in range(60)}
    files["media/logo.png"] = _b64(PNG)
    set_calls([{"writes_b64": files}])
    tid, rep = _run(o, git_repo)
    assert len(rep) <= o.settings.report_max_chars
    assert "list_artifacts" in rep
    assert "Métricas:" in rep
    assert o.list_artifacts(tid).count(".png") >= 61


def test_no_media_no_section(orch, git_repo):
    o, set_calls = orch
    set_calls([{"writes": {"src/x.py": "X = 1\n"}}])
    tid = o.create_task(str(git_repo), "t", "s", [
        {"id": "AC-1", "description": "d", "type": "command", "command": "true"}]).split()[0]
    assert "Artefactos multimedia" not in o.run_task(tid, wait_seconds=300)
    assert "sin artefactos" in o.list_artifacts(tid)
