"""Versioned agent prompts: one sub-package per agent, one module per version (``vN.py``).

How the versions work:

* **A released version never changes.** Every artefact records the ``prompt_version`` that produced
  it, and the self-improvement replay renders any stored version again, so each ``vN`` must keep
  rendering exactly what it rendered when it was used. To change a prompt, add ``vN+1``.
* **Newer versions build on older ones.** A version usually imports the text of the one before it
  and changes a rule or adds a section (for example ``engineer/v14`` is ``v11``'s attachments
  section on top of ``v13``). Old modules are therefore kept; deleting one breaks the newer ones.
* **Each agent package names the versions in use** in its ``__init__.py``:
  ``CURRENT_PROMPT_VERSION`` (``CURRENT_TEMPLATE_VERSION`` for the engineer) is the default, and
  situational variants have their own constant: ``ATTACHMENTS_*`` when the request has attached
  files, ``MR_COMMENTS_*`` for a round that answers review comments on the Draft MR, and the visual
  review's ``APP_*`` / ``MOCKUP_*``. The agent picks the constant; ``render_system_prompt(version)``
  looks the version up in the package's ``_VERSIONS`` table (the engineer's task templates are
  imported directly by ``agents/engineer/context/render.py``).

Adding a version: write ``vN+1.py`` (import from the previous version rather than copying it),
register it in the package's ``_VERSIONS`` table, point the right constant at it, and add a test
that renders it.
"""
