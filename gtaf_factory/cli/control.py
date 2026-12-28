"""Control flow between screens, as exceptions the main loop catches."""

from __future__ import annotations

import uuid


class QuitApp(Exception):
    """The person asked to leave (``/quit``, or Quit in the main menu)."""


class OpenWorkflow(Exception):
    """Continue this workflow now (``/resume <id>``)."""

    def __init__(self, workflow_id: uuid.UUID) -> None:
        self.workflow_id = workflow_id
        super().__init__(str(workflow_id))
