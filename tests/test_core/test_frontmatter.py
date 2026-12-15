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
