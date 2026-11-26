import json
import pathlib

import pytest

pytest.importorskip("fastapi")


def test_committed_openapi_spec_is_current(env):
    """docs/openapi.json is the contract other-language developers generate clients from."""
    committed = json.loads((pathlib.Path(__file__).parent.parent / "docs" / "openapi.json").read_text())
    assert env.app.openapi() == committed, "API changed: run `python scripts/export_openapi.py` and commit docs/openapi.json"
