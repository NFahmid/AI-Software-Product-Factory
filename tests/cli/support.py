"""Helpers to drive the CLI's real prompt_toolkit prompter with scripted keystrokes."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from prompt_toolkit.input import PipeInput, create_pipe_input
from prompt_toolkit.output import DummyOutput

from gtaf_factory.cli.ui.prompts import PromptToolkitPrompter

ENTER = "\r"
ESC_ENTER = "\x1b\r"
NO_FILES = ENTER  # the new-workflow screen's "attach a file" question, left empty
CTRL_C = "\x03"
CTRL_D = "\x04"
DOWN = "\x1b[B"
UP = "\x1b[A"
COMMANDS = [("/help", "show help"), ("/status", "status"), ("/quit", "quit")]


@contextmanager
def scripted(*keys: str) -> Iterator[tuple[PromptToolkitPrompter, PipeInput]]:
    """A real ``PromptToolkitPrompter`` reading ``keys`` from a pipe."""
    with create_pipe_input() as pipe:
        for key in keys:
            pipe.send_text(key)
        yield PromptToolkitPrompter(COMMANDS, input=pipe, output=DummyOutput()), pipe
