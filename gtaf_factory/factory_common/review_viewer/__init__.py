"""The review viewer: a local, read-only browser page that shows a workflow's changes side by side.

Part of the local copies feature (``docs/CODEBASE_GUIDE.md``, local copies). The package has no
dependency on the rest of the factory: the server asks a ``ViewerBackend`` (``backend.py``) for
JSON-ready data, so everything it serves is data the backend chose to expose, and it has no write
endpoint of any kind.
"""
