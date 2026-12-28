"""Full automation: the factory takes ClickUp backlog tasks one by one and runs each to a Draft MR.

A person turns it on in the main menu (``switch``). While it is on, the automation service
(``service``, started as ``factory automation serve``) takes the tasks marked ready in each
enabled repository's ClickUp "Backlog" list, creates a workflow for each and drives it with the
same loop a person uses (``gtaf_factory.cli.driver``), but every question is answered by
``decider.AutomationDecider`` on behalf of the person who turned automation on, and every answer
is written to the audit trail with its evidence (``AUTOMATIC_DECISION``).

Walls that stay in place whatever automation decides: the factory never merges or un-drafts an
MR, never pushes to an existing branch, the bot is never above Developer, and the limits in
``limits`` end a task as failed instead of asking a person.
"""
