"""Tests for LegacyStatusApiEU against the real library, with HTTP replaced."""

import copy
import datetime
import inspect
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from homeassistant.util import dt as dt_util
from hyundai_kia_connect_api import Token, Vehicle, VehicleManager
from hyundai_kia_connect_api.const import ENGINE_TYPES
from hyundai_kia_connect_api.exceptions import (
    DeviceIDError,
    ServiceTemporaryUnavailable,
)
from hyundai_kia_connect_api.KiaUvoApiEU import KiaUvoApiEU
import pytest

from custom_components.kia_uvo.eu_api import LegacyStatusApiEU, use_legacy_status

NOON = datetime.datetime(2026, 9, 29, 12, 0, 0)
EVERYTHING = ["status", "park", "drvhistory", "drvhistory"]
ERROR = {"retCode": "F", "resCode": "9999", "resMsg": "timeout"}
UNAVAILABLE = {"retCode": "F", "resCode": "5031", "resMsg": "Unavailable"}


def _ok(message: Any) -> dict[str, Any]:
    return {"retCode": "S", "resCode": "0000", "resMsg": message}


def _gps(lat: float, time: str) -> dict[str, Any]:
    return {"coord": {"lat": lat, "lon": 5.0}, "time": time}


class _Session:
    """Answers per address; records which were asked."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.status: dict[str, Any] = {
            "vehicleStatus": {
                "time": "20260929100000",
                "doorLock": True,
                "evStatus": {"batteryStatus": 60, "batteryPlugin": 0},
            },
            "odometer": {"value": 1000, "unit": 1},
            "vehicleLocation": _gps(10.0, "20260929090000"),
        }
        self.errors: dict[str, dict[str, Any]] = {}
        self.park = _gps(20.0, "20260929100000")

    def _answer(self, name: str, message: Any) -> Any:
        self.calls.append(name)
        answer = self.errors.get(name) or _ok(copy.deepcopy(message))
        return SimpleNamespace(json=lambda: answer, status_code=200)

    def get(self, url: str, **_: Any) -> Any:
        if url.endswith("/status/latest"):
            return self._answer("status", {"vehicleStatusInfo": self.status})
        if url.endswith("/location/park"):
            return self._answer("park", self.park)
        if url.endswith("/status"):
            forced = {k: v for k, v in self.status["vehicleStatus"].items()}
            return self._answer("forced", forced)
        if url.endswith("/location"):
            return self._answer("location", {"gpsDetail": _gps(30.0, "20260929110000")})
        raise AssertionError(f"unexpected GET {url}")

    def post(self, url: str, **kwargs: Any) -> Any:
        assert url.endswith("/drvhistory")
        if kwargs["json"] == {"periodTarget": 1}:
            message: Any = {"drivingInfoDetail": [], "drivingInfo": [_DRIVING]}
        else:
            message = {"drivingInfoDetail": [_DAY], "drivingInfo": [_DRIVING]}
        return self._answer("drvhistory", message)


_DRIVING = {
    "drivingPeriod": 0,
    "totalPwrCsp": 1500,
    "regenPwr": 100,
    "calculativeOdo": 10,
}
_DAY = {**_DRIVING, "drivingDate": "20260929"}


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    frozen = SimpleNamespace(now=NOON)
    monkeypatch.setattr(dt_util, "now", lambda *_: frozen.now)
    return frozen


@pytest.fixture
def token() -> Token:
    return Token(username="u", password="p", access_token="a", device_id="d")


@pytest.fixture
def vehicle() -> Vehicle:
    return Vehicle(id="v1", engine_type=ENGINE_TYPES.EV, ccu_ccs2_protocol_support=0)


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch) -> Any:
    api = LegacyStatusApiEU(region=1, brand=2, language="en")
    api.session = _Session()  # type: ignore[assignment]
    monkeypatch.setattr(api, "_get_stamp", lambda: "stamp")
    return api


def _poll(api: Any, token: Token, vehicle: Vehicle) -> list[str]:
    api.session.calls.clear()
    api.update_vehicle_with_cached_state(token, vehicle)
    return list(api.session.calls)


def test_first_poll_fetches_everything(
    api: Any, token: Token, vehicle: Vehicle
) -> None:
    assert _poll(api, token, vehicle) == EVERYTHING
    assert vehicle.ev_battery_percentage == 60
    assert vehicle.location_latitude == 20.0
    assert vehicle.daily_stats[0].distance == 10


def test_unchanged_reading_asks_only_the_status(
    api: Any, token: Token, vehicle: Vehicle
) -> None:
    """The older location in the status must not replace the fetched one."""
    _poll(api, token, vehicle)

    assert _poll(api, token, vehicle) == ["status"]
    assert vehicle.location_latitude == 20.0
    assert vehicle.daily_stats[0].distance == 10
    assert vehicle.data == api.session.status
    assert vehicle.data["vehicleLocation"]["coord"]["lat"] == 10.0


@pytest.mark.parametrize("field", ["time", "odometer"])
def test_new_timestamp_or_odometer_fetches_everything(
    api: Any, token: Token, vehicle: Vehicle, field: str
) -> None:
    _poll(api, token, vehicle)
    if field == "time":
        api.session.status["vehicleStatus"]["time"] = "20260929110000"
    else:
        api.session.status["odometer"]["value"] = 1001
    api.session.park = _gps(21.0, "20260929110000")

    assert _poll(api, token, vehicle) == EVERYTHING
    assert vehicle.location_latitude == 21.0
    assert _poll(api, token, vehicle) == ["status"]


def test_first_poll_after_midnight_fetches_everything(
    api: Any, token: Token, vehicle: Vehicle, clock: SimpleNamespace
) -> None:
    _poll(api, token, vehicle)
    clock.now = NOON + datetime.timedelta(hours=12, minutes=5)

    assert _poll(api, token, vehicle) == EVERYTHING
    assert _poll(api, token, vehicle) == ["status"]


def test_failed_location_is_asked_again_alone(
    api: Any, token: Token, vehicle: Vehicle
) -> None:
    api.session.errors["park"] = ERROR
    assert _poll(api, token, vehicle) == EVERYTHING
    assert vehicle.location_latitude == 10.0
    assert _poll(api, token, vehicle) == ["status", "park"]

    api.session.errors.clear()
    assert _poll(api, token, vehicle) == ["status", "park"]
    assert vehicle.location_latitude == 20.0
    assert _poll(api, token, vehicle) == ["status"]


def test_failed_driving_info_is_asked_again_and_keeps_the_last(
    api: Any, token: Token, vehicle: Vehicle
) -> None:
    _poll(api, token, vehicle)
    api.session.status["odometer"]["value"] = 1001
    api.session.errors["drvhistory"] = ERROR
    assert _poll(api, token, vehicle) == ["status", "park", "drvhistory"]
    assert vehicle.daily_stats[0].distance == 10

    api.session.errors.clear()
    assert _poll(api, token, vehicle) == ["status", "drvhistory", "drvhistory"]
    assert _poll(api, token, vehicle) == ["status"]


def test_failed_status_raises_and_keeps_what_is_due(
    api: Any, token: Token, vehicle: Vehicle
) -> None:
    api.session.errors["status"] = UNAVAILABLE
    with pytest.raises(
        ServiceTemporaryUnavailable, match="/status/latest answered 5031"
    ):
        _poll(api, token, vehicle)
    assert api.session.calls == ["status"]
    assert api.reading_key("v1") is None

    api.session.errors.clear()
    assert _poll(api, token, vehicle) == EVERYTHING


def test_forced_refresh_keeps_the_library_path_and_the_legacy_form(
    api: Any, token: Token, vehicle: Vehicle
) -> None:
    """A forced read has vehicleStatus and no odometer; HA's readers rely on both."""
    _poll(api, token, vehicle)
    api.session.status["vehicleStatus"]["time"] = "20260929120000"
    api.session.calls.clear()

    api.force_refresh_vehicle_state(token, vehicle)

    assert api.session.calls == ["forced", "location", "drvhistory", "drvhistory"]
    assert set(vehicle.data) == {"vehicleStatus", "vehicleLocation"}
    assert vehicle.location_latitude == 30.0
    # The cached status now has the forced reading, which is new to the gate.
    assert _poll(api, token, vehicle) == EVERYTHING


def test_ccs2_car_uses_the_library(
    api: Any, token: Token, vehicle: Vehicle, monkeypatch: pytest.MonkeyPatch
) -> None:
    vehicle.ccu_ccs2_protocol_support = 1
    called: list[str] = []
    monkeypatch.setattr(
        KiaUvoApiEU,
        "update_vehicle_with_cached_state",
        lambda _self, _token, v: called.append(v.id),
    )
    assert _poll(api, token, vehicle) == []
    assert called == ["v1"]
    assert api.reading_key("v1") is None


def test_rejected_device_id_is_renewed(
    api: Any, token: Token, vehicle: Vehicle, monkeypatch: pytest.MonkeyPatch
) -> None:
    get = api.session.get
    failures = [DeviceIDError("invalid deviceId")]

    def _get(url: str, **kwargs: Any) -> Any:
        if failures:
            raise failures.pop()
        return get(url, **kwargs)

    monkeypatch.setattr(api.session, "get", _get)
    monkeypatch.setattr(api, "_get_device_id", lambda _stamp: "new")

    assert _poll(api, token, vehicle) == EVERYTHING
    assert token.device_id == "new"


def _manager(region: int) -> VehicleManager:
    return VehicleManager(
        region=region, brand=2, username="u", password="p", pin="", language="nl"
    )


def test_only_the_eu_region_is_replaced() -> None:
    eu = _manager(1)
    use_legacy_status(eu)
    assert type(eu.api) is LegacyStatusApiEU
    assert eu.api.LANGUAGE == "nl"

    for region in (2, 3, 9):
        other = _manager(region)
        before = other.api
        use_legacy_status(other)
        assert other.api is before


def test_library_still_has_what_the_subclass_uses() -> None:
    """Fails on a library bump that needs a new look at eu_api.py."""
    manifest = Path(__file__).parents[1] / "custom_components/kia_uvo/manifest.json"
    pin = json.loads(manifest.read_text())["requirements"][0]
    assert pin == "hyundai_kia_connect_api[image]==5.11.0"

    expected = {
        "__init__": ["self", "region", "brand", "language"],
        "update_vehicle_with_cached_state": ["self", "token", "vehicle"],
        "_update_vehicle_properties": ["self", "vehicle", "state"],
        "_set_cached_location_park": ["self", "token", "vehicle"],
        "_get_driving_info": ["self", "token", "vehicle"],
        "_update_vehicle_drive_info": ["self", "vehicle", "state"],
        "_get_authenticated_headers": ["self", "token", "ccs2_support"],
    }
    for name, parameters in expected.items():
        found = list(inspect.signature(getattr(KiaUvoApiEU, name)).parameters)
        assert found == parameters, name


def test_unavailable_status_address_is_named_in_the_log(
    api: Any, token: Token, vehicle: Vehicle, caplog: pytest.LogCaptureFixture
) -> None:
    from custom_components.kia_uvo.coordinator import (
        HyundaiKiaConnectDataUpdateCoordinator,
    )

    api.session.errors["status"] = UNAVAILABLE
    coordinator: Any = object.__new__(HyundaiKiaConnectDataUpdateCoordinator)
    coordinator.vehicle_manager = SimpleNamespace(vehicles={"v1": vehicle})
    coordinator._vehicle_failures = {}
    with pytest.raises(ServiceTemporaryUnavailable) as err:
        _poll(api, token, vehicle)
    with caplog.at_level(logging.WARNING):
        coordinator._log_vehicle_failure("v1", err.value)
    assert "/status/latest answered 5031" in caplog.text
    assert "no longer serves the car there" in caplog.text
