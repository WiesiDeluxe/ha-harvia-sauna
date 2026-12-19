"""Sensor with the learned heat-up time (issue #24).

The model was only used by smart preheat. The sensor gives its minutes from
the current temperature to the target, idle and while heating.
"""
import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from custom_components.harvia_sauna.const import (
    API_PROVIDER_HARVIAIO,
    API_PROVIDER_MYHARVIA,
    COOLDOWN_EXT_SENSOR_GRACE_SEC,
    DOMAIN,
    HEATER_CLASS_HIGH_MASS,
    HEATER_CLASS_LOW_MASS,
    HEATER_CLASS_MEDIUM_MASS,
)
from custom_components.harvia_sauna.learning import HeatingModel, _seed_rate

from .test_setup import DEVICE_ID, _setup

REF = "sensor.cabin"


def _model(hass: HomeAssistant, learned: dict[int, float]) -> HeatingModel:
    model = HeatingModel(hass, "entry", HEATER_CLASS_HIGH_MASS)
    model._learned = dict(learned)
    return model


@pytest.mark.parametrize(
    ("learned", "start", "target", "expected"),
    [
        ([], 20, 80, 0),
        ([20], 20, 25, 100),
        ([20], 20, 30, 50),
        ([20], 22.5, 25, 100),
        ([20], 22.5, 27.5, 50),
        ([20, 25], 20, 80, 16),  # 10 of 60 degrees, rounded down
        ([75], 70, 77, 28),  # 2 of 7: only the part below the target
        (range(20, 80, 5), 20, 80, 100),
        (range(20, 75, 5), 20, 75.1, 99),  # never 100 with a gap
        ([10, 90], 20, 80, 0),  # learned, but not on this way
        ([-5], -7, 3, 50),
        ([20], 80, 80, None),
        ([20], 85, 80, None),
    ],
)
def test_learned_percent(hass, learned, start, target, expected) -> None:
    model = _model(hass, dict.fromkeys(learned, 1.0))
    assert model.learned_percent(start, target) == expected


def test_empty_model_matches_the_reported_replay(hass: HomeAssistant) -> None:
    """krissen's first heat-up: 84 min from an empty model, Cilindro."""
    assert round(_model(hass, {}).estimate_minutes(17, 70)) == 84


@pytest.mark.parametrize("pace", [0.7, 1.0, 1.4])
@pytest.mark.parametrize(
    "heater", [HEATER_CLASS_HIGH_MASS, HEATER_CLASS_MEDIUM_MASS, HEATER_CLASS_LOW_MASS]
)
def test_first_heat_up_counts_down(hass: HomeAssistant, heater: str, pace: float) -> None:
    """Steps are learned while heating. The slow start, learned first, was
    carried up to the target: 329 min shown with 79 left."""
    model = HeatingModel(hass, "entry", heater)
    target = 75.0
    reached = {15: 0.0}  # whole degree -> minute
    for temp in range(15, 75):
        reached[temp + 1] = reached[temp] + 1 / (_seed_rate(temp // 5 * 5, heater) * pace)
    end = reached[75]
    before = abs(model.estimate_minutes(15, target) - end)
    model.reset_recording()
    for temp, minute in reached.items():
        model.add_sample(float(temp), True, False, target, now=minute * 60)
        error = abs(model.estimate_minutes(temp, target) - (end - minute))
        assert error <= before + 4, f"at {temp} °C: {error:.0f} min off"
    assert model.samples_total >= 10


def test_aborted_heat_up_does_not_spoil_the_estimate(hass: HomeAssistant) -> None:
    """Only the slow start learned: the rest stays at the seed profile."""
    empty = _model(hass, {}).estimate_minutes(30, 80)
    assert _model(hass, {15: 0.3, 20: 0.3}).estimate_minutes(30, 80) == empty
    assert _model(hass, {25: 0.6}).estimate_minutes(30, 80) == empty


def test_fast_heater_is_still_carried_up(hass: HomeAssistant) -> None:
    """The floor only lifts: a step past the start scales the whole profile."""
    model = _model(hass, {30: 1.64})  # twice the seed rate
    assert model.rate_for_bucket(60) == (pytest.approx(1.64), "extrapolated")
    assert model.rate_for_bucket(65)[0] == pytest.approx(0.697 * 2)


def test_learned_up_to_the_target_is_unchanged(hass: HomeAssistant) -> None:
    """A used model keeps its estimate: the 0.9 decay from the top step."""
    model = _model(hass, dict.fromkeys(range(15, 65, 5), 0.8))
    assert model.rate_for_bucket(65)[0] == pytest.approx(0.72)
    assert model.rate_for_bucket(70)[0] == pytest.approx(0.648)


async def _sensor(hass: HomeAssistant, provider: str, ext: bool = False):
    entry, _ = await _setup(hass, provider)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    coordinator.heating_model = _model(hass, dict.fromkeys(range(20, 60, 5), 1.0))
    coordinator.heating_model._samples_total = 8
    if ext:
        coordinator.session_options.ext_sensor = REF
    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{DEVICE_ID}_estimated_heat_up_time"
    )
    assert entity_id is not None
    device = coordinator.data.devices[DEVICE_ID]
    device.target_temp = 60

    def read():
        coordinator.async_update_listeners()
        return hass.states.get(entity_id)

    return device, read


@pytest.mark.parametrize("provider", [API_PROVIDER_MYHARVIA, API_PROVIDER_HARVIAIO])
async def test_idle_and_counting_down(hass: HomeAssistant, provider: str) -> None:
    device, read = await _sensor(hass, provider)
    device.active = False
    device.current_temp = 20
    state = read()
    assert state.state == "40"  # 40 degrees at 1 °C/min, no preheat buffer
    assert state.attributes["learned_percent"] == 100
    assert state.attributes["model_samples"] == 8
    assert state.attributes["unit_of_measurement"] == "min"
    assert state.attributes["device_class"] == "duration"

    device.active = True
    device.current_temp = 45
    assert read().state == "15"
    device.current_temp = 60
    state = read()
    assert state.state == "0"
    assert state.attributes["learned_percent"] is None
    device.current_temp = 63
    assert read().state == "0"


async def test_follows_the_target(hass: HomeAssistant) -> None:
    device, read = await _sensor(hass, API_PROVIDER_MYHARVIA)
    device.current_temp = 20
    device.target_temp = 50
    assert read().state == "30"


@pytest.mark.parametrize("missing", ["current_temp", "target_temp"])
async def test_unknown_without_a_temperature(hass: HomeAssistant, missing: str) -> None:
    device, read = await _sensor(hass, API_PROVIDER_MYHARVIA)
    device.current_temp = 20
    setattr(device, missing, None)
    state = read()
    assert state.state == "unknown"
    assert state.attributes["learned_percent"] is None


async def test_external_sensor_and_its_gap(hass: HomeAssistant) -> None:
    """The reference sensor counts; a short gap keeps its last reading."""
    device, read = await _sensor(hass, API_PROVIDER_MYHARVIA, ext=True)
    device.current_temp = 50
    hass.states.async_set(REF, "30")
    assert read().state == "30"

    hass.states.async_set(REF, "unavailable")
    assert read().state == "30", "not the internal sensor's 10"
    device._ext_sensor_invalid_since -= COOLDOWN_EXT_SENSOR_GRACE_SEC + 5
    assert read().state == "10", "gone for good: internal sensor"


async def test_external_sensor_in_fahrenheit(hass: HomeAssistant) -> None:
    device, read = await _sensor(hass, API_PROVIDER_MYHARVIA, ext=True)
    device.current_temp = 50
    hass.states.async_set(REF, "86", {"unit_of_measurement": "°F"})
    assert read().state == "30"


async def test_gap_right_after_start_is_unknown(hass: HomeAssistant) -> None:
    """No reference reading yet: wait instead of guessing from another sensor."""
    device, read = await _sensor(hass, API_PROVIDER_MYHARVIA, ext=True)
    device.current_temp = 50
    hass.states.async_set(REF, "unavailable")
    entity = hass.data["entity_components"]["sensor"].get_entity(read().entity_id)
    entity._last_ref_temp = None
    device._ext_sensor_invalid_since = None
    assert read().state == "unknown"


async def test_model_missing(hass: HomeAssistant) -> None:
    entry, _ = await _setup(hass, API_PROVIDER_MYHARVIA)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    coordinator.heating_model = None
    coordinator.async_update_listeners()
    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{DEVICE_ID}_estimated_heat_up_time"
    )
    assert hass.states.get(entity_id).state == "unknown"


@pytest.mark.parametrize("bad", ["nan", "inf"])
async def test_reference_sensor_without_a_number(hass: HomeAssistant, bad: str) -> None:
    device, read = await _sensor(hass, API_PROVIDER_MYHARVIA, ext=True)
    device.current_temp = 50
    hass.states.async_set(REF, "30")
    assert read().state == "30"
    hass.states.async_set(REF, bad)
    state = read()
    assert state.state == "unknown"
    assert state.attributes["learned_percent"] is None
