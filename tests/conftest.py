"""Fixtures for testing."""

import pytest


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Enable custom integrations."""
    return


@pytest.fixture
def nordpool_resolved():
    """Let entry setup find a Nord Pool config entry for the prices sensor."""
    from unittest.mock import patch

    with patch(
        "custom_components.energyadvisor.sensor._resolve_nordpool_config_entry_id",
        return_value="nordpool_entry",
    ) as resolve:
        yield resolve
