"""Regenerate docs/openapi.json (the machine-readable API contract used to generate clients in any language).

    python scripts/export_openapi.py
"""
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "tests"))
from service_helpers import make_env  # noqa: E402

spec = make_env().app.openapi()
out = pathlib.Path(__file__).parent.parent / "docs" / "openapi.json"
out.write_text(json.dumps(spec, indent=2, sort_keys=True) + "\n")
print(f"wrote {out} ({len(spec['paths'])} paths)")
