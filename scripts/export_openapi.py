"""Writes Ark's OpenAPI document to openapi/openapi.json, or checks that it is current.

Usage: python scripts/export_openapi.py [--check]
"""

import json
import sys
import tempfile
from pathlib import Path

from ark.api.app import build_services
from ark.api.app import create_app
from ark.settings import load_settings

TARGET = Path(__file__).resolve().parent.parent / "openapi" / "openapi.json"


def render() -> str:
    with tempfile.TemporaryDirectory() as tmp:
        settings = load_settings(
            {
                "ARK_TOKEN": "x" * 32,
                "ARK_SECRET_KEY": "y" * 32,
                "ARK_STATE_DIR": f"{tmp}/state",
                "ARK_BACKUP_DIR": f"{tmp}/backups",
            }
        )
        app = create_app(build_services(settings), scheduler=False)
        document = app.openapi()
    return json.dumps(document, indent=2, sort_keys=True) + "\n"


def main() -> int:
    text = render()
    if "--check" in sys.argv[1:]:
        if not TARGET.exists() or TARGET.read_text() != text:
            print("openapi/openapi.json is stale; run make api.", file=sys.stderr)
            return 1
        print("openapi/openapi.json is current.")
        return 0
    TARGET.parent.mkdir(parents=True, exist_ok=True)
    TARGET.write_text(text)
    print(f"Wrote {TARGET.relative_to(TARGET.parent.parent)}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
