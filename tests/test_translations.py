"""The shipped translations must match strings.json."""

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_en_json_is_built_from_strings_json() -> None:
    """translations/en.json is strings.json with references resolved."""
    spec = importlib.util.spec_from_file_location(
        "build_translations", ROOT / "script" / "translations.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    built = module.build()
    assert "[%key:" not in built
    shipped = (ROOT / "custom_components/onkyo/translations/en.json").read_text(
        encoding="utf-8"
    )
    assert shipped == built, "run: python script/translations.py"
