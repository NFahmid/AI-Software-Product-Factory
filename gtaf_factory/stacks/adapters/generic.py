"""The ``generic`` adapters: language rules that need no stack knowledge.

Patterns are deliberately narrow. They match an error handler whose body is empty or only logs the
error (for example ``} catch (e) { print(e.toString()); }`` wrapped around existing code to make
a test pass), never one that rethrows, returns, records or reports it.
"""

from __future__ import annotations

import re

from gtaf_factory.stacks.adapters.base import LanguageRules, StackAdapters

_M = re.MULTILINE

_DART = LanguageRules(
    name="dart",
    extensions=(".dart",),
    swallow_patterns=(
        re.compile(
            r"catch\s*\(\s*\w+(?:\s*,\s*\w+)?\s*\)\s*\{\s*"
            r"(?:(?:print|debugPrint|log|developer\.log)\s*\([^;{}]*\)\s*;\s*)?\}"
        ),
    ),
    test_declarations=(re.compile(r"^\s*(?:test|testWidgets)\s*\(", _M),),
)

_JS_TS = LanguageRules(
    name="javascript/typescript",
    extensions=(".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".vue", ".svelte"),
    swallow_patterns=(
        re.compile(
            r"catch\s*(?:\(\s*\w*\s*(?::\s*\w+)?\s*\))?\s*\{\s*"
            r"(?:console\.\w+\s*\([^;{}]*\)\s*;?\s*)?\}"
        ),
        re.compile(
            r"\.catch\(\s*(?:\(\s*\w*\s*\)|\w+)\s*=>\s*(?:\{\s*\}|null|undefined|void 0)\s*\)"
        ),
    ),
    test_declarations=(re.compile(r"^\s*(?:it|test)(?:\.only|\.skip)?\s*\(", _M),),
)

_PYTHON = LanguageRules(
    name="python",
    extensions=(".py",),
    swallow_patterns=(
        re.compile(
            r"except(?:\s+\(?\s*(?:Exception|BaseException)\s*\)?)?(?:\s+as\s+\w+)?\s*:[ \t]*\n"
            r"[ \t]*(?:pass|\.\.\.|print\([^\n]*\)|(?:logger|logging|log)\.\w+\([^\n]*\))[ \t]*"
            r"(?:\n(?![ \t]*raise\b)|$)"
        ),
    ),
    test_declarations=(re.compile(r"^\s*(?:async\s+)?def\s+test_\w*\s*\(", _M),),
    line_comment="#",
)

_JAVA = LanguageRules(
    name="java",
    extensions=(".java",),
    swallow_patterns=(
        re.compile(
            r"catch\s*\(\s*(?:final\s+)?(?:Exception|Throwable|RuntimeException)\s+\w+\s*\)\s*\{\s*"
            r"(?:\w+\.printStackTrace\(\)\s*;\s*|(?:log|logger|LOG|LOGGER)\.\w+\([^;{}]*\)\s*;\s*)?\}"
        ),
    ),
    test_declarations=(re.compile(r"^\s*@Test\b", _M),),
)

_KOTLIN = LanguageRules(
    name="kotlin",
    extensions=(".kt", ".kts"),
    swallow_patterns=(
        re.compile(
            r"catch\s*\(\s*\w+\s*:\s*(?:Exception|Throwable)\s*\)\s*\{\s*"
            r"(?:\w+\.printStackTrace\(\)\s*|(?:log|logger|Log)\.\w+\([^{}]*\)\s*|println\([^{}]*\)\s*)?\}"
        ),
    ),
    test_declarations=(re.compile(r"^\s*@Test\b", _M),),
)

_GO = LanguageRules(
    name="go",
    extensions=(".go",),
    swallow_patterns=(
        re.compile(r"if\s+err\s*!=\s*nil\s*\{\s*\}"),
        re.compile(r"^\s*_\s*=\s*err\s*$", _M),
    ),
    test_declarations=(re.compile(r"^\s*func\s+Test\w*\s*\(", _M),),
)

_CSHARP = LanguageRules(
    name="csharp",
    extensions=(".cs",),
    swallow_patterns=(re.compile(r"catch\s*(?:\(\s*Exception(?:\s+\w+)?\s*\))?\s*\{\s*\}"),),
    test_declarations=(re.compile(r"^\s*\[(?:Fact|Test|TestMethod|Theory)\b", _M),),
)

_SWIFT = LanguageRules(
    name="swift",
    extensions=(".swift",),
    swallow_patterns=(re.compile(r"catch\s*(?:let\s+\w+\s*)?\{\s*(?:print\([^{}]*\)\s*)?\}"),),
    test_declarations=(re.compile(r"^\s*func\s+test\w*\s*\(", _M),),
)

GENERIC = StackAdapters(
    name="generic",
    languages=(_DART, _JS_TS, _PYTHON, _JAVA, _KOTLIN, _GO, _CSHARP, _SWIFT),
)
