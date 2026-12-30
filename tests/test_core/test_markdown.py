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
        ("[가](HTTP://x)", "\\[가](HTTP://x)"),
        ("[가](http:x)", "\\[가](http:x)"),
    ],
)
def test_escape_accidental_markdown_links_escapes_the_same_forms_as_the_compiler(source, expected):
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
def test_escape_accidental_markdown_links_keeps_the_same_forms_as_the_compiler(source):
    assert escape_accidental_markdown_links(source) == source


@pytest.mark.parametrize(
    "source",
    [
        "[가](" + " " * 100_000 + "나",
        "[가](" + "\n" * 100_000 + "나",
        "[가](가" + " " * 100_000 + "\n나",
        "[" * 100_000,
        "[" * 100_000 + "\n](가)",
        "[가](" * 100_000,
        "[가](#" * 100_000,
        "[](" * 100_000 + "가\n나)",
        "[가](#" + "[" * 100_000 + "]x)",
    ],
    ids=[
        "spaces", "line breaks", "spaces after text", "openings", "openings before a line break",
        "unclosed links", "unclosed kept links", "empty labels before a line break", "openings in a kept link",
    ],
)
def test_escape_accidental_markdown_links_finishes_on_long_input(source):
    # A scan that reads the remaining text again for each candidate takes minutes at this size.
    assert escape_accidental_markdown_links(source) == source
