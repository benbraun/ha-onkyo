"""Run the adapted Core tests and network player tests against this fork.

Some tests import and patch ``homeassistant.components.onkyo``,
which would otherwise be the built-in integration that ships in the
homeassistant wheel. Aliasing every module of that package to the
corresponding ``custom_components.onkyo`` module makes those imports and
patches act on the fork instead, and Home Assistant's loader picks the custom
integration over the built-in one because it shadows the same domain.
"""

import importlib
import pkgutil
import sys

import custom_components.onkyo as fork

sys.modules["homeassistant.components.onkyo"] = fork
for module_info in pkgutil.iter_modules(fork.__path__):
    module = importlib.import_module(f"{fork.__name__}.{module_info.name}")
    sys.modules[f"homeassistant.components.onkyo.{module_info.name}"] = module

from .translations_check import (  # noqa: E402, F401
    check_translations,
    ignore_missing_translations,
    ignore_translations_for_mock_domains,
)
