"""The shared fixture in tests/conftest.py keeps the law tests out of legalize-kr."""

import sys
from pathlib import Path

from core.config import LEGALIZE_KR_REPO


def test_law_modules_do_not_hold_the_workspace_repository():
    paths = {f"{name}.{key}": value
             for name, module in list(sys.modules.items()) if name.split(".")[0] == "laws"
             for key, value in vars(module).items() if isinstance(value, Path)}

    assert "laws.import_laws.KR_DIR" in paths
    assert [key for key, path in paths.items() if path.is_relative_to(LEGALIZE_KR_REPO)] == []
