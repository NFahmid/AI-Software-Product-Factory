"""DEVELOPMENT ONLY: the demo workflow, whose agents can be re-run one at a time.

One workflow runs through the whole pipeline once (``factory demo init``); each agent's output is
saved as version 1. After a change to an agent (a prompt, a validator, a schema) you re-run just
that agent (``factory demo run design``): it receives the saved outputs of the agents before it,
runs alone, its output is shown and saved as the next version, and the agents after it are not
touched. See ``rewind`` for how that is done without changing the workflow in the database.

Removing it before production: delete this package's parent ``devtools/`` directory, the
``tests/devtools/`` directory, the marked block at the bottom of ``cli/app.py`` and the
``.demo_workflow/`` line of ``.gitignore``. Nothing else imports it, and it is not packaged
(``pyproject.toml`` does not list ``devtools``).
"""
