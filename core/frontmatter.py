"""Parse repeated YAML front matter once per process."""
import copy
from functools import lru_cache
import re

import yaml

# Update runs scan every work-tree document for each candidate. The limit
# covers the largest document tree and bounds the memory use.
_CACHE_SIZE = 65536


# libyaml and the Python parser accept different texts when a text has a tab, an escape or a control character.
_PYTHON_ONLY = re.compile(r"[^\n -~\xa0-\u1fff\u2010-\u2027\u2030-\ud7ff\uf900-\ufdff\uff00-\uffef]|\\")
_C_LOADER = getattr(yaml, "CSafeLoader", None)


def load_yaml(text: str):
    """Return yaml.safe_load(text). Use libyaml when it is installed and gives the same result.

    The Python parser reads again each text that libyaml rejects, so the errors stay the same.
    """
    if _C_LOADER is not None and not _PYTHON_ONLY.search(text):
        try:
            return yaml.load(text, Loader=_C_LOADER)
        except (yaml.YAMLError, ValueError):
            pass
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
