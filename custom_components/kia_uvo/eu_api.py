"""The EU library class, asking Hyundai less and reading the legacy status.

Two differences from ``KiaUvoApiEU``, both only for cars with
``ccu_ccs2_protocol_support == 0``:

- The cached status comes from ``/status/latest``. The library reads
  ``/ccs2/carstatus/latest`` for every car since 5.1.1; that answer has other
  field names, which the readers of the ``vehicle_data`` attribute do not know,
  while a forced refresh still returns the legacy names.
- Location and driving info are fetched only when the status has something new,
  after midnight, and again after a failure, instead of at every poll.

It calls private methods of the library, so ``manifest.json`` pins the exact
version and ``tests/test_eu_api.py`` checks them. Remove it once the readers of
``vehicle_data`` know the CCS2 names and the library itself skips needless calls.
"""

from __future__ import annotations

from datetime import date
import logging
from types import SimpleNamespace
from typing import Any, cast

from homeassistant.util import dt as dt_util
from hyundai_kia_connect_api import Token, Vehicle, VehicleManager
from hyundai_kia_connect_api.ApiImplType1 import (
    _check_response_for_errors,
    _retry_on_device_id_error,
)
from hyundai_kia_connect_api.const import ENGINE_TYPES
from hyundai_kia_connect_api.exceptions import ServiceTemporaryUnavailable
from hyundai_kia_connect_api.KiaUvoApiEU import KiaUvoApiEU

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

# The day, and the car's own timestamp and odometer in the last cached status.
type ReadingKey = tuple[date, Any, Any]


class LegacyStatusApiEU(KiaUvoApiEU):
    """KiaUvoApiEU with the legacy cached status and fewer follow-up calls."""

    def __init__(self, region: int, brand: int, language: str) -> None:
        """Initialize without any reading, so the first poll fetches everything."""
        super().__init__(region, brand, language)
        self._status: dict[str, tuple[Any, Any]] = {}
        # Per vehicle, the reading for which each call last succeeded.
        self._location_for: dict[str, ReadingKey] = {}
        self._driving_info_for: dict[str, ReadingKey] = {}

    def reading_key(self, vehicle_id: str) -> ReadingKey | None:
        """Return what identifies the car's last reading, None if not known."""
        if (status := self._status.get(vehicle_id)) is None:
            return None
        # The timestamp alone misses readings in which only the odometer is new.
        return (dt_util.now().date(), *status)

    def update_vehicle_with_cached_state(self, token: Token, vehicle: Vehicle) -> None:
        """Read the cached status, and what belongs to it if it is new."""
        if vehicle.ccu_ccs2_protocol_support != 0:
            self._status.pop(vehicle.id, None)
            super().update_vehicle_with_cached_state(token, vehicle)
            return
        self._update_from_legacy_status(token, vehicle)

    @_retry_on_device_id_error
    def _update_from_legacy_status(self, token: Token, vehicle: Vehicle) -> None:
        state = self._get_legacy_status(token, vehicle)
        self._status[vehicle.id] = (
            (state.get("vehicleStatus") or {}).get("time"),
            (state.get("odometer") or {}).get("value"),
        )
        key = self.reading_key(vehicle.id)
        assert key is not None

        location_due = self._location_for.get(vehicle.id) != key
        # The status holds an older location, which must not replace a fetched one.
        self._update_vehicle_properties(
            vehicle,
            state
            if location_due
            else {k: v for k, v in state.items() if k != "vehicleLocation"},
        )
        vehicle.data = state

        if location_due and self._update_location(token, vehicle):
            self._location_for[vehicle.id] = key
        if (
            vehicle.engine_type in (ENGINE_TYPES.EV, ENGINE_TYPES.PHEV)
            and self._driving_info_for.get(vehicle.id) != key
            and self._update_driving_info(token, vehicle)
        ):
            self._driving_info_for[vehicle.id] = key

    def _get_legacy_status(self, token: Token, vehicle: Vehicle) -> dict[str, Any]:
        response = self.session.get(
            f"{self.SPA_API_URL}vehicles/{vehicle.id}/status/latest",
            headers=self._get_authenticated_headers(
                token, vehicle.ccu_ccs2_protocol_support
            ),
        ).json()
        _LOGGER.debug("%s - get_cached_vehicle_status response: %s", DOMAIN, response)
        try:
            _check_response_for_errors(response)
        except ServiceTemporaryUnavailable as err:
            raise ServiceTemporaryUnavailable(
                "Hyundai's legacy status address /status/latest answered 5031 "
                f"({err}), so there is no status for this car. If this lasts, "
                "Hyundai no longer serves the car there, and this integration "
                "has to read /ccs2/carstatus/latest instead (see eu_api.py)"
            ) from err
        return cast(dict[str, Any], response["resMsg"]["vehicleStatusInfo"])

    def _update_location(self, token: Token, vehicle: Vehicle) -> bool:
        """Fetch the parked location; return False if that failed."""
        # The library hides a failure; a stand-in shows whether a location came.
        parked = SimpleNamespace(id=vehicle.id, location=None)
        self._set_cached_location_park(token, cast(Vehicle, parked))
        if parked.location is None:
            return False
        vehicle.location = parked.location
        return True

    def _update_driving_info(self, token: Token, vehicle: Vehicle) -> bool:
        """Fetch the driving info (two calls); return False if that failed."""
        try:
            info = self._get_driving_info(token, vehicle)
        except Exception:
            _LOGGER.exception(
                "%s - Failed to get driving info, trying again at the next poll", DOMAIN
            )
            return False
        self._update_vehicle_drive_info(vehicle, info)
        return info is not None


def use_legacy_status(vehicle_manager: VehicleManager) -> None:
    """Replace the library's EU implementation; other regions stay as they are."""
    # An exact match: the CCI classes of "Europe (Beta)" have their own status.
    if type(vehicle_manager.api) is KiaUvoApiEU:
        vehicle_manager.api = LegacyStatusApiEU(
            vehicle_manager.region, vehicle_manager.brand, vehicle_manager.language
        )
