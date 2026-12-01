from pathlib import Path

import pytest

from claude_gemini_mcp.config import load_settings


def test_load_settings_defaults(tmp_path, monkeypatch):
    monkeypatch.setenv("CGM_DATA_DIR", str(tmp_path))
    s = load_settings()
    assert s.data_dir == tmp_path
    assert s.agy_path == "agy"
    assert s.report_max_chars == 3000
    assert s.agy_timeout_s == 1200
    assert s.ac_shell == "bash"


def test_load_settings_reads_toml(tmp_path, monkeypatch):
    monkeypatch.setenv("CGM_DATA_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text('agy_timeout_s = 60\nac_shell = "powershell"\n', encoding="utf-8")
    s = load_settings()
    assert s.agy_timeout_s == 60
    assert s.ac_shell == "powershell"


def test_load_settings_explicit_path(tmp_path, monkeypatch):
    monkeypatch.setenv("CGM_DATA_DIR", str(tmp_path))
    cfg = tmp_path / "other.toml"
    cfg.write_text('model = "gemini-x"\n', encoding="utf-8")
    assert load_settings(cfg).model == "gemini-x"


def test_load_settings_unknown_key_raises(tmp_path, monkeypatch):
    monkeypatch.setenv("CGM_DATA_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text("nope = 1\n", encoding="utf-8")
    with pytest.raises(ValueError, match="nope"):
        load_settings()
