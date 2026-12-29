import pytest

from core.markdown import escape_accidental_markdown_links


def test_escape_accidental_markdown_links_escapes_relative_targets():
    assert (
        escape_accidental_markdown_links("[별표 3](일반직등)을 적용한다.")
        == "\\[별표 3](일반직등)을 적용한다."
    )


def test_escape_accidental_markdown_links_preserves_real_links_and_images():
    assert (
        escape_accidental_markdown_links("[법령](https://example.test)을 본다.")
        == "[법령](https://example.test)을 본다."
    )
    assert (
        escape_accidental_markdown_links("[조문](#제1조)을 본다.")
        == "[조문](#제1조)을 본다."
    )
    assert (
        escape_accidental_markdown_links("![대체텍스트](image.png)")
        == "![대체텍스트](image.png)"
    )


def test_escape_accidental_markdown_links_preserves_already_escaped_text():
    assert (
        escape_accidental_markdown_links("\\[별표 3](일반직등)")
        == "\\[별표 3](일반직등)"
    )


# The git-writer tests in the compiler repository contain the same cases.
@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("[](가)", "\\[](가)"),
        ("[가]()", "\\[가]()"),
        ("[]()", "\\[]()"),
        ("[가](\n나)", "\\[가](\n나)"),
        ("[가](나\n)", "\\[가](나\n)"),
        ("[가](\n)", "\\[가](\n)"),
        ("[가](#b [나](다)", "[가](#b \\[나](다)"),
        ("[가](http://x[나](다)", "[가](http://x\\[나](다)"),
        ("[가](https://x[나](다)", "[가](https://x\\[나](다)"),
        ("[가](mailto:x[나](다)", "[가](mailto:x\\[나](다)"),
        ("[가](tel:1[나](다)", "[가](tel:1\\[나](다)"),
        ("[가](나)", "\\[가](나)"),
        ("[가](나)[다](라)", "\\[가](나)\\[다](라)"),
        ("[가](나 [다](라)", "\\[가](나 [다](라)"),
        ("[가 [나](다)", "\\[가 [나](다)"),
        ("[가\n[나](다)", "[가\n\\[나](다)"),
        ("[가](\x1c#b)", "\\[가](\x1c#b)"),
    ],
)
def test_escape_accidental_markdown_links_escapes_every_rendered_link_form(source, expected):
    assert escape_accidental_markdown_links(source) == expected


@pytest.mark.parametrize(
    "source",
    [
        "[가](나\n다)",
        "[가\n나](다)",
        "[가](나",
        "[가] (나)",
        "[가]( \n#b)",
        "[가]( http://x)",
        "[가](\nhttps://x)",
        "[가](\u3000mailto:x)",
        "[가](\u00a0tel:1)",
        "![](가)",
        "\\[]()",
    ],
)
def test_escape_accidental_markdown_links_keeps_other_forms(source):
    assert escape_accidental_markdown_links(source) == source


@pytest.mark.parametrize("space", [" ", "\n", " \n", "가 "])
def test_escape_accidental_markdown_links_finishes_on_long_unclosed_target(space):
    # A pattern that backtracks through the spaces does not finish at this size.
    source = "[가](" + space * 100_000 + "나"
    assert escape_accidental_markdown_links(source) == source
