"""Text a terminal may mis-measure, made safe to show in a live panel.

Some scripts (Bengali, for one) are shaped by the terminal: several code points make one glyph of
a width the terminal decides, so Rich's width arithmetic and the terminal disagree, a line wraps in
the terminal but not in Rich, and a live panel is redrawn at the wrong height (its top border is
left behind on every refresh). Text that can come from the repository or the request is therefore
shown with such characters replaced by ``?`` while a live panel runs.
"""

from __future__ import annotations

import unicodedata

# Scripts that need shaping (several code points make one glyph of a width the terminal decides).
_SHAPED = ((0x0900, 0x109F), (0x1700, 0x18AF))


def display_safe(text: str) -> str:
    """``text`` with what a terminal may mis-measure replaced by ``?`` (runs collapsed)."""
    out: list[str] = []
    for ch in text:
        code = ord(ch)
        if ch == "\n":
            out.append(ch)
        elif ch == "\t":
            out.append(" ")
        elif code < 32 or code == 127 or 0x80 <= code < 0xA0:
            continue
        elif unicodedata.category(ch) in ("Mn", "Mc", "Me", "Cf") or any(
            lo <= code <= hi for lo, hi in _SHAPED
        ):
            if not out or out[-1] != "?":
                out.append("?")
        else:
            out.append(ch)
    return "".join(out)
