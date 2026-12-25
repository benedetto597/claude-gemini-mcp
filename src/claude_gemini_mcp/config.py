"""Settings loaded from env + optional TOML file."""
from __future__ import annotations

import dataclasses
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .models import ShellName

DEFAULT_AGY_ARGS = [
    "-p",
    "Lee y ejecuta las instrucciones de .cgm/prompt.md. Trabaja solo en este directorio.",
]


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    agy_path: str = "agy"
    agy_args: list[str] = field(default_factory=lambda: list(DEFAULT_AGY_ARGS))
    model: str | None = None
    agy_timeout_s: int = 1200
    ac_shell: ShellName = "bash"
    bash_path: str | None = None
    report_max_chars: int = 3000
    prompt_template: Path | None = None
    link_dirs: list[str] = field(default_factory=list)
    config_path: Path | None = None
    # Extra env vars for the agy process (internal: set per call, e.g. GIT_EDITOR during rebases).
    agent_env: dict[str, str] = field(default_factory=dict)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "state.db"

    @property
    def runs_dir(self) -> Path:
        return self.data_dir / "runs"

    @property
    def worktrees_dir(self) -> Path:
        return self.data_dir / "worktrees"


def default_data_dir() -> Path:
    env = os.environ.get("CGM_DATA_DIR")
    return Path(env) if env else Path.home() / ".claude-gemini-mcp"


def load_settings(config_path: Path | None = None) -> Settings:
    data_dir = default_data_dir()
    path = config_path or Path(os.environ.get("CGM_CONFIG", data_dir / "config.toml"))
    values: dict = {}
    if path.is_file():
        with path.open("rb") as fh:
            values = tomllib.load(fh)
    allowed = {f.name for f in dataclasses.fields(Settings)} - {"data_dir", "config_path", "agent_env"}
    unknown = sorted(set(values) - allowed)
    if unknown:
        raise ValueError(f"Claves desconocidas en {path}: {', '.join(unknown)}")
    if "prompt_template" in values:
        values["prompt_template"] = Path(values["prompt_template"])
    if "link_dirs" in values:
        raw_links = values["link_dirs"]
        if not isinstance(raw_links, list) or not all(isinstance(item, str) for item in raw_links):
            raise ValueError(f"link_dirs en {path} debe ser una lista de strings")
    return Settings(data_dir=data_dir, config_path=path, **values)
