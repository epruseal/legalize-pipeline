"""Parse repeated YAML front matter once per process."""
import copy
from functools import lru_cache

import yaml

# Update runs scan every work-tree document for each candidate. The limit
# covers the largest document tree and bounds the memory use.
_CACHE_SIZE = 65536


@lru_cache(maxsize=_CACHE_SIZE)
def _load(text: str):
    return yaml.safe_load(text)


def load_front_matter(text: str):
    """Return yaml.safe_load(text) as a private copy.

    The cache keeps the parse result of each exact text. YAML errors are
    not cached and raise again on each call.
    """
    return copy.deepcopy(_load(text))
