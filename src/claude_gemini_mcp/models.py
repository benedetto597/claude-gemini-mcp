"""Domain models (Pydantic v2)."""
from __future__ import annotations

from datetime import datetime, timezone
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

ShellName = Literal["bash", "powershell", "cmd"]
ACStatus = Literal["pending", "pass", "fail"]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class AcceptanceCriterion(BaseModel):
    id: str = Field(pattern=r"^AC-\d+$")
    description: str
    type: Literal["command", "review"]
    command: str | None = None
    shell: ShellName | None = None
    timeout_s: int = 300
    status: ACStatus = "pending"
    last_output: str = ""

    @model_validator(mode="after")
    def _command_iff_command_type(self):
        if self.type == "command" and not self.command:
            raise ValueError(f"{self.id}: type 'command' requiere 'command'")
        if self.type == "review" and self.command:
            raise ValueError(f"{self.id}: type 'review' no admite 'command'")
        return self


class TaskStatus(StrEnum):
    CREATED = "created"
    SETUP_ERROR = "setup_error"
    RUNNING = "running"
    CHECKS_PASSED = "checks_passed"
    CHECKS_FAILED = "checks_failed"
    AGENT_ERROR = "agent_error"
    INTERRUPTED = "interrupted"
    CONFLICT = "conflict"
    APPROVED = "approved"
    REJECTED = "rejected"
    MERGED = "merged"
    KEPT = "kept"
    DISCARDED = "discarded"


class Feedback(BaseModel):
    ac_id: str | None = None
    comment: str


class IterationRecord(BaseModel):
    round: int
    iteration: int
    commit: str | None
    agent_ok: bool
    summary: str = ""
    failed_acs: list[str] = Field(default_factory=list)
    protected_violations: list[str] = Field(default_factory=list)
    open_questions: list[str] = Field(default_factory=list)
    model_used: str | None = None
    started_at: str | None = None
    finished_at: str | None = None
    duration_s: float | None = None
    files_changed_count: int = 0
    lines_added: int = 0
    lines_deleted: int = 0


class TaskMetrics(BaseModel):
    started_at: str | None = None
    finished_at: str | None = None
    duration_s: float = 0.0
    iterations_used: int = 0
    rounds_used: int = 0
    files_changed_count: int = 0
    lines_added: int = 0
    lines_deleted: int = 0


class Task(BaseModel):
    id: str
    repo_path: str
    base_branch: str
    base_commit: str
    branch: str
    worktree_path: str
    title: str
    spec: str
    acceptance_criteria: list[AcceptanceCriterion]
    context_files: list[str] = Field(default_factory=list)
    protected_paths: list[str] = Field(default_factory=list)
    local_only_paths: list[str] = Field(default_factory=list)
    link_dirs: list[str] = Field(default_factory=list)
    work_base: str = ""
    conflict_files: list[str] = Field(default_factory=list)
    max_inner_iterations: int = Field(default=3, ge=1)
    max_outer_rounds: int = Field(default=3, ge=1)
    outer_round: int = 0
    iteration_offset: int = Field(default=0, ge=0)
    model: str | None = None
    fallback_model: str | None = None
    model_used: str | None = None
    status: TaskStatus = TaskStatus.CREATED
    feedback: list[Feedback] = Field(default_factory=list)
    history: list[IterationRecord] = Field(default_factory=list)
    metrics: TaskMetrics = Field(default_factory=TaskMetrics)
    last_error: str = ""
    owner_pid: int | None = None
    created_at: str = Field(default_factory=_now)
    updated_at: str = Field(default_factory=_now)

    @field_validator("model", "fallback_model")
    @classmethod
    def _validate_model_name(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        if not v:
            return None
        if v.startswith("-"):
            raise ValueError("el nombre de modelo no puede empezar por '-'")
        return v

    @field_validator("acceptance_criteria")
    @classmethod
    def _unique_ids(cls, v: list[AcceptanceCriterion]):
        ids = [ac.id for ac in v]
        dupes = sorted({i for i in ids if ids.count(i) > 1})
        if dupes:
            raise ValueError(f"IDs de AC duplicados: {', '.join(dupes)}")
        if not v:
            raise ValueError("Se requiere al menos un criterio de aceptación")
        return v

    def ac(self, ac_id: str) -> AcceptanceCriterion:
        for ac in self.acceptance_criteria:
            if ac.id == ac_id:
                return ac
        raise KeyError(ac_id)

    def touch(self) -> None:
        self.updated_at = _now()
