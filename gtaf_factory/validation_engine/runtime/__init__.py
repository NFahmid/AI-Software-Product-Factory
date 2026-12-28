"""Runtime checks: start the change's program and run the story's scenarios (WS4, Phase 2).

Every factory MR in the bookreader-flutter audit passed its unit and widget tests, yet a reading view
hung, a bookmark opened an endless spinner and a note was lost: nothing ever ran the program.
This package runs scenarios (the design's ``runtime_steps``) against the program in the sandbox,
on the head *and* the base code, and reports crashes, hangs, error log lines, unmet expectations
and behaviour differences the story did not declare.

Drivers: ``http`` (start a server, send requests) and ``cli`` (run commands), both in the default
sandbox image with no network. Web pages (Playwright) and mobile apps need their own drivers; until
then a configured repository without a matching driver gets an explicit "not verified" note.
"""
