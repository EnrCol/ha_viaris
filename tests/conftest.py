"""Fixtures for the Viaris tests."""
from __future__ import annotations

from pathlib import Path

import custom_components
import pytest

# The test plugin ships its own ``custom_components`` package and imports it
# first; add ours to its search path so Home Assistant finds ``viaris``.
_OURS = str(Path(__file__).resolve().parents[1] / "custom_components")
if _OURS not in custom_components.__path__:
    custom_components.__path__.insert(0, _OURS)


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Load custom_components/viaris in every test."""
    yield
