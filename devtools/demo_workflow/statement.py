"""The problem statement the demo workflow is built on.

Written for a Next.js book-reading site; change it to suit the repository you connect:

* a visible UI change on an existing page, so the Design agent has real components, classes and
  tokens to stay consistent with (its ``ui_consistency`` section is exercised);
* small and self-contained: one page plus one pure helper, no authentication, payments, secrets,
  or configuration, so Engineering stays cheap and low-risk;
* has logic that can be tested without a browser (picking the neighbouring events), so CI
  (``node --test``) has something to judge, and the Reviewer has acceptance criteria that are
  genuinely checkable against the diff;
* has edge cases (first / last / only event of a chapter) for the Reviewer to find missing.
"""

from __future__ import annotations

DEMO_TITLE = "Previous and next event links on the event page"

DEMO_STATEMENT = """\
On the event page of a book chapter, a reader can only reach another event through the sidebar \
list. After reading an event they have to go back to the sidebar to continue, which is easy to \
lose on a small screen.

Add "Previous event" and "Next event" links below the event content. They go to the neighbouring \
events of the same chapter, in the order the sidebar lists them. The first event of a chapter has \
no "Previous" link and the last one has no "Next" link; a chapter with a single event shows \
neither. The sidebar stays as it is.

Picking the neighbouring events should be a small pure function that has tests, so the edge cases \
(first, last, only event, unknown event) are covered without opening a browser.\
"""
