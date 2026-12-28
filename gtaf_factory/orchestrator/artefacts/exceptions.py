"""Domain exceptions for the artefact service."""

import uuid


class WorkflowNotFoundError(Exception):
    """Raised when an artefact operation references a nonexistent workflow."""

    def __init__(self, workflow_id: uuid.UUID) -> None:
        self.workflow_id = workflow_id
        super().__init__(f"Workflow not found: {workflow_id}")


class ArtefactNotFoundError(Exception):
    """Raised when a referenced artefact (lineage or specific version) does not exist."""

    def __init__(self, artefact_id: uuid.UUID, version: int | None = None) -> None:
        self.artefact_id = artefact_id
        self.version = version
        if version is None:
            message = f"Artefact not found: {artefact_id}"
        else:
            message = f"Artefact version not found: {artefact_id} v{version}"
        super().__init__(message)


class InvalidParentArtefactError(Exception):
    """Raised when a parent-link request is invalid (missing, cross-workflow, or self-reference)."""

    def __init__(self, message: str, artefact_id: uuid.UUID, parent_id: uuid.UUID) -> None:
        self.artefact_id = artefact_id
        self.parent_id = parent_id
        super().__init__(message)
