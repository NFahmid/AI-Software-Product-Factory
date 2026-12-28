"""ClickUpLink ORM model: which ClickUp list / task the factory made for which repository / workflow.

The ClickUp integration (``gtaf_factory.integrations.clickup``) writes only to ids recorded here, so
it can never touch a list or task it did not create. Not an artefact and not part of the workflow's
own record: it is a pointer to a copy of the workflow's status kept in ClickUp. No secret is stored.

* ``kind`` ``FOLDER``: ``key`` is the repository, ``clickup_id`` the sub-folder inside the root
  folder named after it (folder mode only).
* ``kind`` ``LIST``: ``key`` is the repository (``<gitlab host>/<project path>``), ``clickup_id`` the
  ClickUp list inside the root folder that holds that repository's workflows.
* ``kind`` ``TASK``: ``key`` is the workflow id, ``clickup_id`` the ClickUp task, ``parent_id`` its list.
"""

from datetime import datetime

from sqlalchemy import String, Text, func
from sqlalchemy.dialects.postgresql import TIMESTAMP
from sqlalchemy.orm import Mapped, mapped_column

from gtaf_factory.database.session import Base

KIND_FOLDER = "FOLDER"
KIND_LIST = "LIST"
KIND_TASK = "TASK"


class ClickUpLink(Base):
    __tablename__ = "clickup_links"
    kind: Mapped[str] = mapped_column(String(8), primary_key=True)
    key: Mapped[str] = mapped_column(String(600), primary_key=True)
    clickup_id: Mapped[str] = mapped_column(String(64), nullable=False)
    parent_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    # A hash of what was last sent, so an unchanged workflow is not sent again.
    content_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_synced_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
