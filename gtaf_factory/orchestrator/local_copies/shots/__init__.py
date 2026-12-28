"""Before/after screenshots of the pages an iteration changed (local preview, phase 3).

For each pushed iteration whose changed files touch UI, every affected page is rendered at the
baseline ("before") and at the iteration's commit ("after") in a disposable workspace, in the
preview image with no network; a difference image and the share of changed pixels are computed
in the same image. Everything is stored with the workflow's version and shown by the review
viewer. It never affects CI, never raises into the workflow, and makes no model call unless
``describe`` is set.
"""
