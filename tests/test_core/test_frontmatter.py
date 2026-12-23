import pytest
import yaml

from core import frontmatter, publication


def test_cached_parse_returns_private_copies():
    text = "법령ID: '000001'\n소관부처:\n- 법무부\n공포일자: 2024-01-02\n"
    first = frontmatter.load_front_matter(text)
    assert first == yaml.safe_load(text)
    first["소관부처"].append("변경")
    first["법령ID"] = "x"
    assert frontmatter.load_front_matter(text) == yaml.safe_load(text)


def test_cached_parse_raises_each_time():
    for _ in range(2):
        with pytest.raises(yaml.YAMLError):
            frontmatter.load_front_matter("a: [\n")


def test_history_read_does_not_fill_cache():
    raw = "---\n법령ID: '987654'\n---\n본문\n".encode()
    frontmatter._load.cache_clear()
    assert publication.document_fields(raw, cached=False) == {"법령ID": "987654"}
    assert frontmatter._load.cache_info().currsize == 0
    assert publication.document_fields(raw) == {"법령ID": "987654"}
    assert publication.document_fields(raw) == {"법령ID": "987654"}
    assert frontmatter._load.cache_info().hits == 1


def outcome(load, text):
    try:
        return repr(load(text))
    except Exception as error:
        return type(error)


@pytest.mark.parametrize("text", [
    "행정규칙ID: '000123'\n발령일자: 2024-01-02\n첨부파일: []\n",
    "행정규칙ID: \t123",  # Only the Python parser rejects it.
    "x: \t[",  # The parsers give different errors.
    'x: "\\U00110000"',  # The Python parser gives a ValueError.
    'x: "\\x41\\t"',
    "a: [",
    "a: b: c",
    "발령일자: 2025-02-30",  # The constructor gives a ValueError.
    "a: \x07",
    "a: 1\r\nb: 2",
    "a: \u2028b",
    "\ufeffa: 1",
    "a: 1\na: 2",
    "a: 017\nb: 1:30\nc: .nan\nd: yes\ne: ~\nf: 1_000",
    "",
    # libyaml accepts these or gives another value.
    "행정규칙ID: '123'\n링크: [a?b]",
    "a: [왜?, 무엇]",
    "a: |#1\n  x",
    "a: !",
    "a: " + "[" * 1000 + "]" * 1000,
    # The lines are simple, but the indentation is wrong.
    "a: 1\n  b: 2",
    "a: 1\n- 2",
    "- 1\na: 2",
    "  a: 1\nb: 2",
])
def test_fast_parser_gives_the_same_result(text, monkeypatch):
    """The value, its type, the acceptance and the error are those of the Python parser (#201)."""
    expected = outcome(yaml.safe_load, text)
    assert outcome(frontmatter.load_yaml, text) == expected
    assert outcome(frontmatter.load_front_matter, text) == expected
    monkeypatch.setattr(frontmatter, "_C_LOADER", None)  # An installation without libyaml.
    assert outcome(frontmatter.load_yaml, text) == expected


def test_plain_text_uses_the_c_parser(monkeypatch):
    if not yaml.__with_libyaml__:
        pytest.skip("PyYAML has no libyaml")
    monkeypatch.setattr(yaml, "safe_load", lambda text: pytest.fail("used the Python parser"))
    assert frontmatter.load_yaml("행정규칙명: '가나 규정'\n") == {"행정규칙명": "가나 규정"}
