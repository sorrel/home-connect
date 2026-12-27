"""The package must be importable and expose its version."""
import tomllib
from pathlib import Path

import homeconnect


def test_version_is_the_one_in_pyproject():
    # Read, not pinned: every upgrade raises the patch version.
    pyproject = Path(__file__).resolve().parent.parent / "pyproject.toml"
    declared = tomllib.loads(pyproject.read_text())["project"]["version"]
    assert homeconnect.__version__ == declared


def test_src_layout():
    """The shippable package lives under src/, per the workspace convention."""
    root = Path(__file__).resolve().parent.parent
    assert (root / "src" / "homeconnect" / "__init__.py").is_file()
