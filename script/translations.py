"""Build translations/en.json from strings.json.

Home Assistant core resolves ``[%key:...%]`` references when it builds its
translations; at runtime it reads translations/en.json as is. A custom
integration therefore has to ship en.json with every reference already
resolved, or the UI shows the raw reference.

    python script/translations.py          # write en.json
    python script/translations.py --check  # exit 1 if en.json is stale
"""

from functools import cache
import json
from pathlib import Path
import re
import sys
from typing import Any

import homeassistant

ROOT = Path(__file__).resolve().parents[1]
COMPONENT = ROOT / "custom_components" / "onkyo"
DOMAIN = COMPONENT.name
HA = Path(homeassistant.__file__).parent
REFERENCE = re.compile(r"\[%key:([^%]+)%\]")


@cache
def _load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _lookup(key: str) -> str:
    """Return the string a ``[%key:...%]`` reference points at."""
    parts = key.split("::")
    if parts[0] == "common":
        tree: Any = _load(HA / "strings.json")
    elif parts[0] == "component" and parts[1] == DOMAIN:
        tree, parts = _load(COMPONENT / "strings.json"), parts[2:]
    elif parts[0] == "component":
        tree, parts = _load(HA / "components" / parts[1] / "strings.json"), parts[2:]
    else:
        raise KeyError(key)
    for part in parts:
        tree = tree[part]
    if not isinstance(tree, str):
        raise KeyError(f"{key} is not a string")
    return _resolve(tree)


def _resolve(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _resolve(item) for key, item in value.items()}
    if isinstance(value, str):
        return REFERENCE.sub(lambda match: _lookup(match.group(1)), value)
    return value


def build() -> str:
    """Return the en.json text for the current strings.json."""
    strings = _load(COMPONENT / "strings.json")
    return json.dumps(_resolve(strings), indent=2, ensure_ascii=False) + "\n"


def main() -> int:
    """Write or check en.json."""
    target = COMPONENT / "translations" / "en.json"
    text = build()
    if "--check" in sys.argv[1:]:
        if target.read_text(encoding="utf-8") != text:
            print(f"{target} is stale; run python script/translations.py")
            return 1
        return 0
    target.write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
