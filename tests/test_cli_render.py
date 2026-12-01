"""CLI rendering of answer text.

Rich reads square brackets as markup. Printed raw, every
``[[concept/x|自注意力]]`` in an answer collapsed to a bare ``[]`` — the
reader could see the prose but not which page it was citing, in the one place
where the citation is the point.
"""

from __future__ import annotations

from rich.console import Console

from iwiki.cli import _render_wikilinks


def _plain(text: str) -> str:
    console = Console(width=200, no_color=True, markup=True)
    with console.capture() as capture:
        console.print(_render_wikilinks(text), end="")
    return capture.get()


def test_wikilink_with_display_shows_both() -> None:
    assert _plain("见 [[concept/self-attention|自注意力]]。") == (
        "见 自注意力(concept/self-attention)。"
    )


def test_bare_wikilink_is_not_duplicated() -> None:
    assert _plain("见 [[concept/transformer]]。") == "见 concept/transformer。"


def test_stray_brackets_survive() -> None:
    """A footnote marker in page prose must not swallow the following words."""
    assert _plain("消融实验 [1] 显示单头更差。") == "消融实验 [1] 显示单头更差。"


def test_markup_lookalikes_are_escaped() -> None:
    assert "[bold]" in _plain("源里写了 [bold] 这个字面量。")


def test_multiple_links_in_one_line() -> None:
    rendered = _plain("[[concept/a|甲]] 与 [[concept/b|乙]] 的差异")
    assert "甲(concept/a)" in rendered
    assert "乙(concept/b)" in rendered
