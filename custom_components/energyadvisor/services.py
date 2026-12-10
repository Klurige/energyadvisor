"""Services for the Energy Advisor integration."""

from __future__ import annotations

from datetime import timedelta
import logging

from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import ServiceValidationError, Unauthorized, UnknownUser
from homeassistant.helpers import config_validation as cv
from homeassistant.util import dt as dt_util
import voluptuous as vol

from .const import DOMAIN
from .coordinators.elpris_debug_coordinator import (
    VALID_AREAS,
    ElprisDebugCoordinator,
)
from .coordinators.grid_resale_coordinator import GridResaleCoordinator

_LOGGER = logging.getLogger(__name__)


def _resolve_resale(hass: HomeAssistant, entry_id: str | None) -> GridResaleCoordinator:
    matches = [
        coordinator
        for key, data in hass.data.get(DOMAIN, {}).items()
        if (entry_id is None or key == entry_id)
        and (coordinator := getattr(data, "grid_resale_coordinator", None)) is not None
    ]
    if len(matches) != 1:
        raise ServiceValidationError(
            "Select an entry_id with a loaded tax ledger; specify entry_id if multiple entries are loaded."
        )
    return matches[0]


async def _async_require_admin(hass: HomeAssistant, call: ServiceCall) -> None:
    """Allow the tax ledger services only to admins and to automations.

    The same check as Home Assistant's admin services, which cannot return a
    response in this version.
    """
    if not call.context.user_id:
        return
    user = await hass.auth.async_get_user(call.context.user_id)
    if user is None:
        raise UnknownUser(context=call.context)
    if not user.is_admin:
        raise Unauthorized(context=call.context)


@callback
def async_setup_resale_services(hass: HomeAssistant) -> None:
    """Register export and explicit, resumable history import actions."""
    if hass.services.has_service(DOMAIN, "export_grid_resale"):
        return

    async def export_resale(call: ServiceCall) -> ServiceResponse:
        await _async_require_admin(hass, call)
        return await _resolve_resale(hass, call.data.get("entry_id")).async_export()

    async def import_history(call: ServiceCall) -> ServiceResponse:
        await _async_require_admin(hass, call)
        coordinator = _resolve_resale(hass, call.data.get("entry_id"))
        start = dt_util.parse_datetime(call.data["start"])
        end = dt_util.parse_datetime(call.data["end"])
        if start is None or end is None or start.tzinfo is None or end.tzinfo is None:
            raise ServiceValidationError(
                "Provide start and end with explicit UTC offsets."
            )
        try:
            return await coordinator.async_import_history(
                start, end, call.data["source"]
            )
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err

    hass.services.async_register(
        DOMAIN,
        "export_grid_resale",
        export_resale,
        schema=vol.Schema({vol.Optional("entry_id"): cv.string}),
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        "import_grid_resale_history",
        import_history,
        schema=vol.Schema(
            {
                vol.Optional("entry_id"): cv.string,
                vol.Required("start"): cv.string,
                vol.Required("end"): cv.string,
                vol.Optional("source", default="raw"): vol.In(
                    ["raw", "hourly_estimate"]
                ),
            }
        ),
        supports_response=SupportsResponse.ONLY,
    )


ATTR_ENTITY_ID = "entity_id"
ATTR_LEVEL_LENGTH = "level_length"
ATTR_DATE = "date"
ATTR_AREA = "area"
SERVICE_GET_LEVELS = "get_levels"
SERVICE_DEBUG_SELECT_DATE = "debug_select_date"
SERVICE_GET_LEVELS_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_ENTITY_ID): cv.entity_id,
        vol.Optional(ATTR_LEVEL_LENGTH, default=0): vol.All(
            cv.positive_int, vol.Coerce(int)
        ),
    }
)
SERVICE_DEBUG_SELECT_DATE_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_DATE): cv.date,
        vol.Optional(ATTR_AREA): vol.All(cv.string, vol.Upper, vol.In(VALID_AREAS)),
        vol.Optional(ATTR_ENTITY_ID): cv.entity_id,
    }
)


@callback
def async_setup_performance_service(hass: HomeAssistant) -> None:
    """Evaluate one completed day without changing planner or equipment state."""
    if hass.services.has_service(DOMAIN, "evaluate"):
        return

    async def evaluate(call: ServiceCall) -> ServiceResponse:
        entry_id = call.data.get("entry_id")
        matches = [
            coordinator
            for key, runtime in hass.data.get(DOMAIN, {}).items()
            if (entry_id is None or entry_id == key)
            and (coordinator := getattr(runtime, "performance_coordinator", None))
            is not None
        ]
        if len(matches) != 1:
            raise ServiceValidationError(
                "Select an entry_id with loaded performance evaluation; specify entry_id if multiple entries are loaded."
            )
        day = call.data.get("date", dt_util.now().date() - timedelta(days=1))
        rescore_only = call.data.get("rescore_only", False)
        if call.data.get("all_archived", False):
            if not rescore_only:
                raise ServiceValidationError("all_archived requires rescore_only")
            try:
                return await matches[0].async_rescore_all()
            except ValueError as err:
                raise ServiceValidationError(str(err)) from err
        try:
            if rescore_only:
                return await matches[0].async_evaluate(day, rescore_only=True)
            return await matches[0].async_evaluate(day)
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err

    hass.services.async_register(
        DOMAIN,
        "evaluate",
        evaluate,
        schema=vol.Schema(
            {
                vol.Optional("date"): cv.date,
                vol.Optional("entry_id"): cv.string,
                vol.Optional("rescore_only", default=False): cv.boolean,
                vol.Optional("all_archived", default=False): cv.boolean,
            }
        ),
        supports_response=SupportsResponse.OPTIONAL,
    )


def _resolve_levels_sensor(hass: HomeAssistant, entity_id: str | None) -> object:
    """Resolve the target levels sensor from runtime data."""
    runtime_entries = hass.data.get(DOMAIN, {})
    matches = []

    for runtime_data in runtime_entries.values():
        levels_sensor = getattr(runtime_data, "levels_sensor", None)
        if levels_sensor is None:
            continue
        if entity_id is None or levels_sensor.entity_id == entity_id:
            matches.append(levels_sensor)

    if entity_id is not None:
        if matches:
            return matches[0]
        raise ServiceValidationError(
            f"Unknown energyadvisor sensor entity_id: {entity_id}"
        )

    if len(matches) == 1:
        return matches[0]

    if not matches:
        raise ServiceValidationError("No energyadvisor sensor is loaded.")

    raise ServiceValidationError(
        "Multiple energyadvisor sensors are loaded. "
        "Specify entity_id in the service call."
    )


@callback
def async_setup_debug_services(hass: HomeAssistant) -> None:
    """Register the debug date action once; only used in debug mode."""
    if hass.services.has_service(DOMAIN, SERVICE_DEBUG_SELECT_DATE):
        return

    async def debug_select_date(call: ServiceCall) -> None:
        coordinator = _resolve_debug_coordinator(hass, call.data.get(ATTR_ENTITY_ID))
        await coordinator.async_select_date(
            call.data[ATTR_DATE], call.data.get(ATTR_AREA)
        )

    hass.services.async_register(
        DOMAIN,
        SERVICE_DEBUG_SELECT_DATE,
        debug_select_date,
        schema=SERVICE_DEBUG_SELECT_DATE_SCHEMA,
    )


@callback
def async_remove_debug_services(hass: HomeAssistant) -> None:
    """Remove the debug date action."""
    hass.services.async_remove(DOMAIN, SERVICE_DEBUG_SELECT_DATE)


def _resolve_debug_coordinator(
    hass: HomeAssistant, entity_id: str | None
) -> ElprisDebugCoordinator:
    """Resolve the debug coordinator of the (optionally given) price sensor."""
    matches = []
    for runtime_data in hass.data.get(DOMAIN, {}).values():
        debug_coordinator = getattr(runtime_data, "debug_coordinator", None)
        if debug_coordinator is None:
            continue
        levels_sensor = getattr(runtime_data, "levels_sensor", None)
        if entity_id is None or getattr(levels_sensor, "entity_id", None) == entity_id:
            matches.append(debug_coordinator)

    if len(matches) == 1 or (entity_id is not None and matches):
        return matches[0]
    if not matches:
        raise ServiceValidationError(
            "No energyadvisor entry has the debug option set."
            if entity_id is None
            else f"Unknown energyadvisor sensor entity_id: {entity_id}"
        )
    raise ServiceValidationError(
        "Multiple energyadvisor entries are in debug mode. "
        "Specify entity_id in the service call."
    )


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register domain services once."""
    if hass.services.has_service(DOMAIN, SERVICE_GET_LEVELS):
        return

    async def get_levels(call: ServiceCall) -> ServiceResponse:
        entity_id = call.data.get(ATTR_ENTITY_ID)
        requested_length = call.data.get(ATTR_LEVEL_LENGTH, 0)
        _LOGGER.debug(
            "Received service call to get levels for %s with level_length=%s",
            entity_id,
            requested_length,
        )
        levels_sensor = _resolve_levels_sensor(hass, entity_id)
        return levels_sensor.build_levels_payload(requested_length=requested_length)

    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_LEVELS,
        get_levels,
        schema=SERVICE_GET_LEVELS_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
