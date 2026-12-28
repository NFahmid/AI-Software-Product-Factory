"""``factory``: an interactive terminal front-end for the AI Software Factory.

The CLI is a front-end only. Every action goes through the same application services the API
uses (``gtaf_factory.orchestrator.workflows``, ``gtaf_factory.orchestrator.pm``, ...); it owns no state transition, no
validation, no retry policy and no cost accounting of its own. See docs/architecture.md, the ``factory`` CLI.
"""

from importlib import metadata


def get_version() -> str:
    try:
        return metadata.version("gtaf-product-factory")
    except metadata.PackageNotFoundError:  # running from a checkout that was never installed
        return "0.1.0"


__version__ = get_version()
