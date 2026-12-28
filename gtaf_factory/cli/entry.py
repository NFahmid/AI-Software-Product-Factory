"""The ``factory`` console script.

The settings objects (``database.config.settings`` and the others) read the environment when their
module is imported, and importing ``cli.app`` imports them. The settings files must therefore be
loaded into ``os.environ`` first, which is the main job of this module.

It also turns git's terminal prompts off for every process the CLI starts. Git runs from background
threads while a menu waits for keys; a git that asked for a password on the terminal would take
those keys instead of the menu.
"""

from __future__ import annotations


def main() -> None:
    import os

    os.environ.setdefault("GIT_TERMINAL_PROMPT", "0")
    os.environ.setdefault("GCM_INTERACTIVE", "never")
    from gtaf_factory.factory_common.home import load_environment

    load_environment()
    from gtaf_factory.cli.app import main as run

    run()
