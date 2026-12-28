"""Design tokens of Flutter, Android view and Compose apps."""

from __future__ import annotations

from pathlib import Path

from gtaf_factory.agents.repo_profile.mobile_tokens import MAX_TOKENS, mobile_tokens
from gtaf_factory.agents.repo_profile.style import _read, collect_style_facts


def write(root: Path, files: dict[str, str]) -> list[str]:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return sorted(files)


FILES = {
    "app/src/main/res/values/colors.xml": (
        '<resources><color name="brand">#FF6750A4</color><color name="bg">#FFF</color></resources>'
    ),
    "app/src/main/res/values/dimens.xml": (
        '<resources><dimen name="screen_padding">16dp</dimen>'
        '<dimen name="card_corner_radius">12dp</dimen></resources>'
    ),
    "app/src/main/java/com/acme/ui/theme/Color.kt": (
        "val Purple80 = Color(0xFFD0BCFF)\nval Pink40 = Color(0xFF7D5260)\n"
    ),
    "app/src/main/java/com/acme/ui/theme/Shape.kt": (
        "val Shapes = Shapes(small = RoundedCornerShape(4.dp), large = RoundedCornerShape(16.dp))\n"
    ),
    "lib/theme/app_theme.dart": (
        "class AppColors { static const Color primary = Color(0xFF123456); }\n"
        "const double kPagePadding = 24.0;\nconst double kCardRadius = 8;\n"
        "final t = ThemeData(colorScheme: ColorScheme.fromSeed(seedColor: const Color(0xFF00FF88)));\n"
    ),
    "lib/other.dart": "const double kTimeout = 30;\n",
}


def test_each_platforms_tokens_are_read_with_their_file(tmp_path: Path) -> None:
    names = write(tmp_path, FILES)
    tokens = {(t.theme_key, t.name): t for t in mobile_tokens(tmp_path, names, _read)}
    assert tokens[("android:color", "brand")].value == "#FF6750A4"
    assert tokens[("android:dimen", "screen_padding")].category == "spacing"
    assert tokens[("android:dimen", "card_corner_radius")].category == "radius"
    assert tokens[("compose:color", "Purple80")].value == "0xFFD0BCFF"
    assert tokens[("compose:shape", "shapes.small")].value == "4dp"
    assert tokens[("flutter:color", "primary")].value == "0xFF123456"
    assert tokens[("flutter:colorScheme", "seedColor")].value == "0xFF00FF88"
    assert tokens[("flutter:spacing", "kPagePadding")].value == "24.0"
    assert tokens[("flutter:radius", "kCardRadius")].category == "radius"
    assert ("flutter:spacing", "kTimeout") not in tokens  # not a spacing name
    assert tokens[("compose:color", "Purple80")].source_path.endswith("ui/theme/Color.kt")


def test_build_output_and_tests_are_never_read(tmp_path: Path) -> None:
    names = write(
        tmp_path,
        {
            "build/generated/colors.xml": '<resources><color name="x">#FFF</color></resources>',
            "app/src/test/theme.dart": "const Color a = Color(0xFF000000);\n",
        },
    )
    assert mobile_tokens(tmp_path, names, _read) == []


def test_the_list_is_bounded(tmp_path: Path) -> None:
    many = "".join(f'<color name="c{i}">#FFF</color>' for i in range(200))
    names = write(tmp_path, {"res/values/colors.xml": f"<resources>{many}</resources>"})
    assert len(mobile_tokens(tmp_path, names, _read)) == MAX_TOKENS


def test_the_profile_carries_them(tmp_path: Path) -> None:
    write(tmp_path, FILES)
    facts = collect_style_facts(tmp_path)
    assert any(t.theme_key == "flutter:colorScheme" for t in facts.defined_tokens)
