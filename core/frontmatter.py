"""Parse repeated YAML front matter once per process."""
import copy
from functools import lru_cache
import re

import yaml

# Update runs scan every work-tree document for each candidate. The limit
# covers the largest document tree and bounds the memory use.
_CACHE_SIZE = 65536


# libyaml accepts some texts that the Python parser rejects, such as "[a?b]" or a tab after a colon.
# Use it only for the lines that the collectors write: a key, a list mark, and a simple value on one line.
# Do not add a line shape without a comparison of the two parsers.
_QUOTED = r"'(?:''|[ -&(-~\xa0-\u1fff\u2010-\u2027\u2030-\ud7ff\uf900-\ufdff\uff00-\uffef])*'"
_PLAIN = r"[0-9A-Za-z\uac00-\ud7a3](?:[0-9A-Za-z\uac00-\ud7a3 ._/(),-]*[0-9A-Za-z\uac00-\ud7a3.)])?"
_VALUE = rf"(?:{_QUOTED}|{_PLAIN}|\[\]|\{{\}})"
_LINE = rf" {{0,8}}(?:- )?(?:[0-9A-Za-z_\uac00-\ud7a3]{{1,40}}:(?: {_VALUE})?|{_VALUE})"
_SIMPLE = re.compile(rf"{_LINE}(?:\n{_LINE})*\n?")
_C_LOADER = getattr(yaml, "CSafeLoader", None)


def load_yaml(text: str):
    """Return yaml.safe_load(text). Use libyaml when it is installed and the text has only simple lines."""
    if _C_LOADER is not None and _SIMPLE.fullmatch(text):
        return yaml.load(text, Loader=_C_LOADER)
    return yaml.safe_load(text)


@lru_cache(maxsize=_CACHE_SIZE)
def _load(text: str):
    return load_yaml(text)


def load_front_matter(text: str):
    """Return yaml.safe_load(text) as a private copy.

    The cache keeps the parse result of each exact text. YAML errors are
    not cached and raise again on each call.
    """
    return copy.deepcopy(_load(text))
