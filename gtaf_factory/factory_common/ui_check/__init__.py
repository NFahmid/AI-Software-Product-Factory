"""The UI consistency check: does a change look like the rest of the project?

Standard library only, by design: the same package judges a change on the host (the CI gate, with
the pinned profile) and inside the coding sandbox (the Engineer's self-check, copied into
``.git/ai-factory/``), so both always agree. Modules use relative imports only, so the package works
under any name on ``sys.path``.

* ``classes``: reading utility classes and sorting them into kinds.
* ``jsx``: a forgiving JSX element scanner (classes, nesting, a page's shell).
* ``tokens``: which theme entry a class draws on.
* ``changes``: what a change touched, from ``git``.
* ``vocab``: the project's measured look as one JSON document.
* ``core``: the rules (``check``).
* ``cli``: the command the Engineer runs.
"""
