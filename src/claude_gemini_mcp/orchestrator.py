"""Task lifecycle: create → run (background inner loop) → review → finish. Each stage lives in `stages/`."""
from __future__ import annotations

import os

from .stages.core import ToolError
from .stages.create import CreateStage
from .stages.finish import FinishStage
from .stages.inspection import InspectStage
from .stages.review import ReviewStage

__all__ = ["Orchestrator", "ToolError"]


class Orchestrator(CreateStage, ReviewStage, FinishStage, InspectStage):
    """Everything the MCP tools call."""

    def shutdown(self) -> None:
        for stop, group in list(self._merges.values()):
            stop.set()
            group.terminate()
        for task_id in list(self._threads):
            if self._alive(task_id):
                self._stop_task(task_id)
        self.store.mark_interrupted(include_pid=os.getpid())
