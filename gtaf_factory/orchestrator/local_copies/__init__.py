"""Local copies: a persistent, factory-managed clone of a repository's base branch, with one saved
version per workflow (``docs/CODEBASE_GUIDE.md``, local copies).

The factory only ever *fetches into* a local copy (read token) and checks out detached commits. It
never pushes from it and never changes the remote. Everything in this package fails open: a problem
here is reported and the workflow carries on exactly as it would without the feature.
"""
