"""Defaults that more than one component needs, named once."""

#: Where run workspaces live unless ``FACTORY_WORKSPACE_ROOT`` says otherwise.
DEFAULT_WORKSPACE_ROOT = "/tmp/ai-factory-workspaces"

#: Where persistent local copies of target repositories live (``gtaf_factory.orchestrator.local_copies``):
#: a folder inside the factory folder, git-ignored. A relative ``FACTORY_LOCAL_COPY_ROOT`` is
#: resolved against the factory folder, not the current directory.
DEFAULT_LOCAL_COPY_ROOT = "local_copies"
