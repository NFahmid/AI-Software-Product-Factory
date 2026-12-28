"""Asking the person at the keyboard: menus, command palette, input, multiline editor, secrets.

``Prompter`` is the one interface the screens use. ``PromptToolkitPrompter`` is the real thing
(arrow-key menus with section headers, badges, number shortcuts, Esc/Backspace-to-go-back, inline
interactive ``/`` command palette, and a multiline editor submitted with Esc then Enter);
``PlainPrompter`` is the line-based form used when stdout is not a terminal or ``--plain`` was
given. Tests drive the real one through prompt_toolkit's pipe input.

Contract that the approval gates rely on: every method returns only what the person actually
entered. End of input (``EOFError``, Ctrl+D, a closed pipe) and Ctrl+C (``KeyboardInterrupt``)
are *raised*, never turned into a default answer, and no method has a "yes" default for a
question the caller marks as a decision.

``secret`` is the only way a token or key is read: the input is not echoed and never goes into
any history (not the history file, not the in-memory one), so it cannot be recalled with the up
arrow or found on disk afterwards.
"""

from __future__ import annotations

import getpass
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol, TextIO

from prompt_toolkit import PromptSession
from prompt_toolkit.application import Application
from prompt_toolkit.completion import Completer, Completion
from prompt_toolkit.document import Document
from prompt_toolkit.filters import Condition
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.history import DummyHistory, History, InMemoryHistory
from prompt_toolkit.input import Input
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import Layout, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.output import Output

FOOTER = "↑↓ navigate · Enter select · / command palette · Ctrl+C stop"
FOOTER_BACK = "↑↓ navigate · Enter select · Esc/← back · / command palette"
FOOTER_ASCII = "up/down navigate - Enter select - / commands - Ctrl+C stop"
FOOTER_BACK_ASCII = "up/down navigate - Enter select - Esc/left back - / commands"
PALETTE_HINT = "type to filter · ↑↓ choose · Tab fill · Enter run · Esc cancel"
PALETTE_HINT_ASCII = "type to filter - up/down choose - Tab fill - Enter run - Esc cancel"
MULTILINE_HINT = "Esc then Enter to submit · Ctrl+C to cancel"
MAX_NUMBER_SHORTCUTS = 9
MAX_PALETTE_SHOWN = 10
MAX_LABEL_PAD = 36
_BACK_KEYS = ("back", "list", "home")


@dataclass(frozen=True)
class Option:
    key: str  # what ``select`` returns; never starts with "/"
    label: str
    description: str = ""
    section: str = ""
    badge: str = ""
    badge_style: str = "fg:ansicyan"


class Prompter(Protocol):
    interactive: bool

    def select(
        self,
        title: str,
        options: Sequence[Option],
        *,
        default: int = 0,
        footer: bool = True,
        hotkeys: Mapping[str, str] | None = None,
        allow_space: bool = False,
        hint: str | None = None,
        long_numbers: bool = False,
    ) -> str:
        """The key of the chosen option, or a ``/command`` line the person picked instead.

        ``long_numbers``: in a list longer than nine rows, typed digits build a row number (for
        long lists such as the workflows); otherwise a digit picks one of the first nine at once.
        """

    def text(self, message: str, *, default: str = "", commands: bool = True) -> str: ...

    def multiline(self, message: str, *, hint: str = MULTILINE_HINT, initial: str = "") -> str: ...

    def confirm(self, message: str, *, default: bool = False) -> bool: ...

    def secret(self, message: str) -> str:
        """A hidden line (a token or key): not echoed, never kept in any history."""
        ...


class SlashCompleter(Completer):
    """Completes ``/command`` names (only the first word of a line that starts with ``/``)."""

    def __init__(self, commands: Iterable[tuple[str, str]]) -> None:
        self._commands = list(commands)

    def get_completions(self, document: Document, complete_event: Any) -> Iterable[Completion]:
        text = document.text_before_cursor
        if not text.startswith("/") or " " in text:
            return
        for name, description in self._commands:
            if name.startswith(text):
                yield Completion(name, start_position=-len(text), display_meta=description)


_YES = {"y", "yes"}
_NO = {"n", "no"}


def parse_yes_no(answer: str, default: bool) -> bool | None:
    """True/False for a clear answer, ``default`` for an empty one, None for anything else."""
    value = answer.strip().lower()
    if not value:
        return default
    if value in _YES:
        return True
    if value in _NO:
        return False
    return None


def filter_palette_commands(
    commands: Sequence[tuple[str, str]], query: str
) -> list[tuple[str, str]]:
    """Rank slash commands against ``query`` (prefix on command name first, then substring)."""
    cleaned = query.lstrip()
    if cleaned.startswith("/"):
        cleaned = cleaned[1:]
    token = cleaned.partition(" ")[0].lower()
    if not token:
        return list(commands)
    prefix: list[tuple[str, str]] = []
    in_name: list[tuple[str, str]] = []
    in_desc: list[tuple[str, str]] = []
    for name, desc in commands:
        bare = name.lstrip("/").lower()
        if bare.startswith(token):
            prefix.append((name, desc))
        elif token in bare:
            in_name.append((name, desc))
        elif token in desc.lower():
            in_desc.append((name, desc))
    return prefix + in_name + in_desc


def _back_option_key(options: Sequence[Option]) -> str | None:
    keys = {o.key for o in options}
    for candidate in _BACK_KEYS:
        if candidate in keys:
            return candidate
    return None


class PromptToolkitPrompter:
    interactive = True

    def __init__(
        self,
        commands: Iterable[tuple[str, str]] = (),
        *,
        input: Input | None = None,  # noqa: A002 - prompt_toolkit's own parameter name
        output: Output | None = None,
        history: History | None = None,
        unicode: bool = True,
    ) -> None:
        self._commands = list(commands)
        self._input = input
        self._output = output
        self._history = history if history is not None else InMemoryHistory()
        self._unicode = unicode
        self._footer = FOOTER if unicode else FOOTER_ASCII
        self._footer_back = FOOTER_BACK if unicode else FOOTER_BACK_ASCII
        self._palette_hint = PALETTE_HINT if unicode else PALETTE_HINT_ASCII
        self._pointer = "❯" if unicode else ">"

    # ----- menus & inline command palette ----------------------------------------------------

    def select(
        self,
        title: str,
        options: Sequence[Option],
        *,
        default: int = 0,
        footer: bool = True,
        hotkeys: Mapping[str, str] | None = None,
        allow_space: bool = False,
        hint: str | None = None,
        long_numbers: bool = False,
    ) -> str:
        if not options:
            raise ValueError("a menu needs at least one option")
        return self._run_menu(
            title,
            options,
            default,
            footer,
            hotkeys=hotkeys,
            allow_space=allow_space,
            hint=hint,
            long_numbers=long_numbers,
        )

    def _run_menu(
        self,
        title: str,
        options: Sequence[Option],
        default: int,
        footer: bool,
        *,
        hotkeys: Mapping[str, str] | None = None,
        allow_space: bool = False,
        hint: str | None = None,
        long_numbers: bool = False,
    ) -> str:
        index = min(max(default, 0), len(options) - 1)
        state: dict[str, Any] = {
            "mode": "menu",  # "menu" | "palette"
            "index": index,
            "query": "",
            "p_index": 0,
            "p_moved": False,
        }
        back_key = _back_option_key(options)
        in_menu = Condition(lambda: state["mode"] == "menu")
        in_palette = Condition(lambda: state["mode"] == "palette")

        def render() -> FormattedText:
            if state["mode"] == "palette":
                return self._render_palette(state)
            return self._render_menu(title, options, state, footer=footer, hint=hint)

        bindings = KeyBindings()

        # --- Shared interrupt & EOF ---
        @bindings.add("c-c")
        def _interrupt(event: Any) -> None:
            event.app.exit(exception=KeyboardInterrupt())

        @bindings.add("c-d")
        def _eof(event: Any) -> None:
            event.app.exit(exception=EOFError())

        # --- Menu mode bindings ---
        @bindings.add("up", filter=in_menu)
        @bindings.add("k", filter=in_menu)
        def _up(event: Any) -> None:
            state["digits"] = ""
            state["index"] = (state["index"] - 1) % len(options)

        @bindings.add("down", filter=in_menu)
        @bindings.add("j", filter=in_menu)
        def _down(event: Any) -> None:
            state["digits"] = ""
            state["index"] = (state["index"] + 1) % len(options)

        @bindings.add("enter", filter=in_menu)
        @bindings.add("right", filter=in_menu)
        def _enter(event: Any) -> None:
            event.app.exit(result=options[state["index"]].key)

        if allow_space:

            @bindings.add(" ", filter=in_menu)
            def _space(event: Any) -> None:
                event.app.exit(result=options[state["index"]].key)

        if back_key is not None:

            @bindings.add("escape", filter=in_menu)
            @bindings.add("left", filter=in_menu)
            @bindings.add("backspace", filter=in_menu)
            def _back(event: Any) -> None:
                event.app.exit(result=back_key)

        @bindings.add("/", filter=in_menu)
        def _open_palette(event: Any) -> None:
            state["mode"] = "palette"
            state["query"] = ""
            state["p_index"] = 0
            state["p_moved"] = False

        if not long_numbers or len(options) <= MAX_NUMBER_SHORTCUTS:
            for number in range(1, min(len(options), MAX_NUMBER_SHORTCUTS) + 1):

                def _make(n: int) -> Callable[[Any], None]:
                    def handler(event: Any) -> None:
                        event.app.exit(result=options[n - 1].key)

                    return handler

                bindings.add(str(number), filter=in_menu)(_make(number))
        else:
            # More rows than single digits: typed digits build the number, the cursor follows it,
            # and it is chosen as soon as no longer number could still match (Enter also chooses).
            state["digits"] = ""

            def _make_digit(d: str) -> Callable[[Any], None]:
                def handler(event: Any) -> None:
                    typed = state["digits"] + d
                    if not 1 <= int(typed) <= len(options):
                        typed = d if d != "0" else ""
                    if not typed:
                        state["digits"] = ""
                        return
                    state["digits"] = typed
                    state["index"] = int(typed) - 1
                    if int(typed) * 10 > len(options):
                        state["digits"] = ""
                        event.app.exit(result=options[int(typed) - 1].key)

                return handler

            for d in "0123456789":
                bindings.add(d, filter=in_menu)(_make_digit(d))

        for key_char, target in (hotkeys or {}).items():

            def _make_hotkey(dest: str) -> Callable[[Any], None]:
                def handler(event: Any) -> None:
                    event.app.exit(result=dest)

                return handler

            bindings.add(key_char, filter=in_menu)(_make_hotkey(target))

        self._bind_palette(bindings, state, in_palette)

        app: Application[str] = Application(
            layout=Layout(Window(FormattedTextControl(render), always_hide_cursor=True)),
            key_bindings=bindings,
            full_screen=False,
            erase_when_done=True,
            input=self._input,
            output=self._output,
        )
        app.ttimeoutlen = 0.05
        return app.run()

    def _render_menu(
        self,
        title: str,
        options: Sequence[Option],
        state: dict[str, Any],
        *,
        footer: bool,
        hint: str | None,
    ) -> FormattedText:
        """The menu rows: section headers, numbers, badges and descriptions."""
        back_key = _back_option_key(options)
        # Every row gets its number (a long workflow list used to stop numbering after 9).
        number_width = max(2, len(str(len(options))))
        has_descriptions = any(o.description for o in options)
        col_width = min(
            max(
                (len(o.label) + (len(o.badge) + 2 if o.badge else 0) for o in options),
                default=0,
            ),
            MAX_LABEL_PAD,
        )
        lines: list[tuple[str, str]] = []
        if title:
            lines.append(("bold", f"{title}\n"))
        last_section = ""
        for i, option in enumerate(options):
            if option.section and option.section != last_section:
                if i > 0 or title:
                    lines.append(("", "\n"))
                lines.append(("fg:ansibrightblack bold", f"  {option.section}\n"))
                last_section = option.section
            active = i == state["index"]
            number = f"{i + 1:<{number_width}} "
            if active:
                lines.append(("fg:ansicyan bold", f" {self._pointer} "))
                lines.append(("fg:ansicyan", number))
            else:
                lines.append(("", "   "))
                lines.append(("fg:ansibrightblack", number))
            used = len(option.label)
            if option.badge:
                badge_text = f"{option.badge}  "
                used += len(badge_text)
                lines.append((option.badge_style or "fg:ansicyan", badge_text))
            lines.append(("bold" if active else "", option.label))
            if option.description:
                pad = " " * max(2, col_width - used + 2) if has_descriptions else "  "
                lines.append(("fg:ansibrightblack", f"{pad}{option.description}"))
            lines.append(("", "\n"))
        if footer:
            bar = hint or (self._footer_back if back_key else self._footer)
            lines.append(("", "\n"))
            lines.append(("fg:ansibrightblack", f"  {bar}\n"))
        return FormattedText(lines)

    def _render_palette(self, state: dict[str, Any]) -> FormattedText:
        """The command palette: the typed query and the matching commands."""
        cmd_pad = min(max((len(name) for name, _ in self._commands), default=12), 20)
        found = filter_palette_commands(self._commands, state["query"])
        shown = found[:MAX_PALETTE_SHOWN]
        idx = min(state["p_index"], max(0, len(shown) - 1))
        q = state["query"]
        display_q = q[1:] if q.startswith("/") else q
        lines: list[tuple[str, str]] = [
            ("fg:ansicyan bold", "  / "),
            ("bold", display_q),
            ("fg:ansicyan", "▏\n"),
        ]
        if self._commands:
            lines.append(("fg:ansibrightblack", "  " + ("─" * 60) + "\n"))
            if not shown:
                lines.append(
                    ("fg:ansibrightblack", "    No matching command (Enter to run as typed)\n")
                )
            for i, (name, desc) in enumerate(shown):
                active = i == idx
                pad = " " * max(2, cmd_pad - len(name) + 2)
                if active:
                    lines.append(("fg:ansicyan bold", f"  {self._pointer} {name}"))
                else:
                    lines.append(("", f"    {name}"))
                lines.append(("fg:ansibrightblack", f"{pad}{desc}\n"))
            if len(found) > MAX_PALETTE_SHOWN:
                extra = len(found) - MAX_PALETTE_SHOWN
                lines.append(("fg:ansibrightblack", f"    … +{extra} more\n"))
        lines.append(("fg:ansibrightblack", f"  {self._palette_hint}\n"))
        return FormattedText(lines)

    def _bind_palette(
        self, bindings: KeyBindings, state: dict[str, Any], in_palette: Condition
    ) -> None:
        """Keys of the command palette (opened with ``/``): move, complete, edit, run."""
        known = {name.lower() for name, _ in self._commands}

        def palette_matches() -> list[tuple[str, str]]:
            return filter_palette_commands(self._commands, state["query"])

        @bindings.add("up", filter=in_palette)
        @bindings.add("c-p", filter=in_palette)
        def _p_up(event: Any) -> None:
            shown = palette_matches()[:MAX_PALETTE_SHOWN]
            if shown:
                state["p_index"] = (min(state["p_index"], len(shown) - 1) - 1) % len(shown)
                state["p_moved"] = True

        @bindings.add("down", filter=in_palette)
        @bindings.add("c-n", filter=in_palette)
        def _p_down(event: Any) -> None:
            shown = palette_matches()[:MAX_PALETTE_SHOWN]
            if shown:
                state["p_index"] = (min(state["p_index"], len(shown) - 1) + 1) % len(shown)
                state["p_moved"] = True

        @bindings.add("tab", filter=in_palette)
        def _p_tab(event: Any) -> None:
            shown = palette_matches()[:MAX_PALETTE_SHOWN]
            if shown:
                chosen_name = shown[min(state["p_index"], len(shown) - 1)][0]
                state["query"] = chosen_name + " "
                state["p_index"] = 0
                state["p_moved"] = False

        @bindings.add("backspace", filter=in_palette)
        @bindings.add("c-h", filter=in_palette)
        def _p_backspace(event: Any) -> None:
            if not state["query"]:
                state["mode"] = "menu"
                return
            state["query"] = state["query"][:-1]
            state["p_index"] = 0

        @bindings.add("c-u", filter=in_palette)
        def _p_clear(event: Any) -> None:
            state["query"] = ""
            state["p_index"] = 0
            state["p_moved"] = False

        @bindings.add("escape", filter=in_palette)
        def _p_cancel(event: Any) -> None:
            state["mode"] = "menu"
            state["query"] = ""
            state["p_index"] = 0
            state["p_moved"] = False

        @bindings.add("enter", filter=in_palette)
        def _p_submit(event: Any) -> None:
            raw = state["query"].strip()
            shown = palette_matches()[:MAX_PALETTE_SHOWN]
            if not raw:
                if state["p_moved"] and shown:
                    event.app.exit(result=shown[min(state["p_index"], len(shown) - 1)][0])
                else:
                    state["mode"] = "menu"
                return
            normalized = raw if raw.startswith("/") else "/" + raw
            cmd_word, sep, _ = normalized.partition(" ")
            if not self._commands or cmd_word.lower() in known or sep:
                event.app.exit(result=normalized)
                return
            if state["p_moved"] and shown:
                event.app.exit(result=shown[min(state["p_index"], len(shown) - 1)][0])
                return
            if not raw.startswith("/") and shown:
                event.app.exit(result=shown[min(state["p_index"], len(shown) - 1)][0])
                return
            event.app.exit(result=normalized)

        @bindings.add(Keys.BracketedPaste, filter=in_palette)
        def _p_paste(event: Any) -> None:
            pasted = event.data.replace("\r", "").replace("\n", "")
            state["query"] += pasted
            state["p_index"] = 0

        @bindings.add(Keys.Any, filter=in_palette)
        def _p_char(event: Any) -> None:
            if event.data and event.data.isprintable():
                state["query"] += event.data
                state["p_index"] = 0

    # ----- text ------------------------------------------------------------------------------

    def text(self, message: str, *, default: str = "", commands: bool = True) -> str:
        session: PromptSession[str] = PromptSession(
            history=self._history,
            completer=SlashCompleter(self._commands) if commands and self._commands else None,
            complete_while_typing=True,
            input=self._input,
            output=self._output,
        )
        return session.prompt(f"{message} ", default=default)

    def multiline(self, message: str, *, hint: str = MULTILINE_HINT, initial: str = "") -> str:
        bindings = KeyBindings()

        @bindings.add(Keys.Escape, Keys.Enter)
        def _submit(event: Any) -> None:
            event.current_buffer.validate_and_handle()

        session: PromptSession[str] = PromptSession(
            multiline=True,
            key_bindings=bindings,
            bottom_toolbar=hint,
            prompt_continuation=lambda width, line_number, wrap_count: "  ",
            input=self._input,
            output=self._output,
        )
        return session.prompt(f"{message}\n", default=initial)

    def secret(self, message: str) -> str:
        session: PromptSession[str] = PromptSession(
            history=DummyHistory(),
            is_password=True,
            enable_history_search=False,
            input=self._input,
            output=self._output,
        )
        return session.prompt(f"{message} ").strip()

    def confirm(self, message: str, *, default: bool = False) -> bool:
        suffix = "[Y/n]" if default else "[y/N]"
        while True:
            answer = self.text(f"{message} {suffix}", commands=False)
            parsed = parse_yes_no(answer, default)
            if parsed is not None:
                return parsed


class PlainPrompter:
    """Line-based input for ``--plain`` and for pipes; reads lines from ``stdin``."""

    interactive = False

    def __init__(self, stdin: TextIO, stdout: TextIO) -> None:
        self._in = stdin
        self._out = stdout

    def _read(self) -> str:
        line = self._in.readline()
        if line == "":
            raise EOFError
        return line.rstrip("\r\n")

    def select(
        self,
        title: str,
        options: Sequence[Option],
        *,
        default: int = 0,
        footer: bool = True,
        hotkeys: Mapping[str, str] | None = None,
        allow_space: bool = False,
        hint: str | None = None,
        long_numbers: bool = False,
    ) -> str:
        while True:
            if title:
                print(title, file=self._out)
            last_section = ""
            for i, option in enumerate(options, start=1):
                if option.section and option.section != last_section:
                    print(f"  [{option.section}]", file=self._out)
                    last_section = option.section
                badge = f"{option.badge} " if option.badge else ""
                extra = f"  ({option.description})" if option.description else ""
                print(f"  {i}. {badge}{option.label}{extra}", file=self._out)
            print("choice (number, or a /command): ", end="", file=self._out, flush=True)
            answer = self._read().strip()
            if answer.startswith("/"):
                return answer
            if hotkeys and answer in hotkeys:
                return hotkeys[answer]
            if answer.isdigit() and 1 <= int(answer) <= len(options):
                return options[int(answer) - 1].key
            print("Not a valid choice.", file=self._out)

    def text(self, message: str, *, default: str = "", commands: bool = True) -> str:
        suffix = f" [{default}]" if default else ""
        print(f"{message}{suffix}: ", end="", file=self._out, flush=True)
        return self._read() or default

    def multiline(self, message: str, *, hint: str = MULTILINE_HINT, initial: str = "") -> str:
        print(f"{message} (end with a line containing only '.')", file=self._out, flush=True)
        lines: list[str] = []
        while True:
            try:
                line = self._read()
            except EOFError:
                if lines:
                    break
                raise
            if line.strip() == ".":
                break
            lines.append(line)
        return "\n".join(lines)

    def secret(self, message: str) -> str:
        # A terminal (``--plain`` typed by a person): read without echo. A pipe never echoes.
        if self._in.isatty():
            return getpass.getpass(f"{message}: ", stream=self._out).strip()
        print(f"{message}: ", end="", file=self._out, flush=True)
        return self._read().strip()

    def confirm(self, message: str, *, default: bool = False) -> bool:
        suffix = "[Y/n]" if default else "[y/N]"
        while True:
            print(f"{message} {suffix}: ", end="", file=self._out, flush=True)
            parsed = parse_yes_no(self._read(), default)
            if parsed is not None:
                return parsed
