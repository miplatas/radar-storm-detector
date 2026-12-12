"""Tests for the radar-based storm arrival estimate."""

import asyncio
import importlib.util
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch


INTEGRATION = Path(__file__).resolve().parents[1] / "custom_components" / "radar_storm_detector"
PACKAGE = "_storm_eta_test_integration"
package = types.ModuleType(PACKAGE)
package.__path__ = [str(INTEGRATION)]
spec = importlib.util.spec_from_file_location(f"{PACKAGE}.radar", INTEGRATION / "radar.py")
radar = importlib.util.module_from_spec(spec)
with patch.dict(sys.modules, {PACKAGE: package}):
    spec.loader.exec_module(radar)


def frame_stats(distance):
    return {
        "light": 0.1,
        "rain": 0.1,
        "heavy": 0.0,
        "hail": 0.0,
        "dbz": {"mean": 20.0, "min": 15.0, "max": 30.0},
        "dist_mean": distance,
        "dist_max": distance,
        "bearing_mean": 90.0 if distance >= 0 else None,
        "bearing_max": 90.0 if distance >= 0 else None,
    }


class RadarResponse:
    def __init__(self, times):
        self.times = times

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def raise_for_status(self):
        pass

    def json(self):
        return {
            "host": "https://radar.test",
            "radar": {
                "past": [
                    {"time": timestamp, "path": f"/frame-{timestamp}"}
                    for timestamp in self.times
                ]
            },
        }


class StormEtaTests(unittest.TestCase):
    def analyze(self, times, stats, now=1000):
        with (
            patch.object(radar.requests, "get", return_value=RadarResponse(times)),
            patch.object(radar, "load_image", return_value=object()),
            patch.object(radar, "analyze_frame", side_effect=stats),
            patch.object(radar, "_km_per_pixel", return_value=1.0),
            patch.object(radar.time, "time", return_value=now),
        ):
            payload, _ = radar.run_analysis(0, 0, 1, 0, 0, 1, 0.005, 0.001, 30)
        return payload["proximity"]

    def test_eta_uses_actual_frame_times_and_frame_age(self):
        proximity = self.analyze(
            [100, 400, 700], [frame_stats(10), None, frame_stats(5)]
        )
        self.assertEqual(proximity["approach_vel"], -30.0)
        self.assertEqual(proximity["eta_minutes"], 5.0)

    def test_eta_uses_unrounded_velocity(self):
        proximity = self.analyze(
            [100, 700], [frame_stats(10), frame_stats(9.9995)], now=700
        )
        self.assertEqual(proximity["approach_vel"], 0.0)
        self.assertAlmostEqual(proximity["eta_minutes"], 199990.0)

    def test_eta_is_unknown_without_approach(self):
        for stats in (
            [frame_stats(5)],
            [frame_stats(5), frame_stats(5)],
            [frame_stats(5), frame_stats(10)],
            [frame_stats(5), frame_stats(-1)],
        ):
            with self.subTest(stats=stats):
                times = [700] if len(stats) == 1 else [100, 700]
                self.assertIsNone(self.analyze(times, stats)["eta_minutes"])

    def test_precipitation_at_home_and_past_estimate_are_zero(self):
        self.assertEqual(self.analyze([700], [frame_stats(0)])["eta_minutes"], 0)
        self.assertEqual(
            self.analyze([100, 700], [frame_stats(10), frame_stats(5)], now=1400)["eta_minutes"],
            0,
        )

    def test_future_radar_time_does_not_increase_eta(self):
        proximity = self.analyze([100, 700], [frame_stats(10), frame_stats(5)], now=650)
        self.assertEqual(proximity["eta_minutes"], 10.0)

    def test_approaching_requires_negative_velocity_and_threshold_distance(self):
        with (
            patch.object(radar.requests, "get", return_value=RadarResponse([100, 700])),
            patch.object(radar, "load_image", return_value=object()),
            patch.object(radar, "analyze_frame", side_effect=[
                frame_stats(10),
                frame_stats(5),
            ]),
            patch.object(radar, "_km_per_pixel", return_value=1.0),
            patch.object(radar.time, "time", return_value=700),
        ):
            payload, _ = radar.run_analysis(
                0, 0, 1, 0, 0, 1, 0.005, 0.001, 30
            )
        self.assertTrue(payload["proximity"]["approaching"])

        with (
            patch.object(radar.requests, "get", return_value=RadarResponse([100, 700])),
            patch.object(radar, "load_image", return_value=object()),
            patch.object(radar, "analyze_frame", side_effect=[
                frame_stats(5),
                frame_stats(10),
            ]),
            patch.object(radar, "_km_per_pixel", return_value=1.0),
            patch.object(radar.time, "time", return_value=700),
        ):
            payload, _ = radar.run_analysis(
                0, 0, 1, 0, 0, 1, 0.005, 0.001, 30
            )
        self.assertFalse(payload["proximity"]["approaching"])

    def test_current_rain_preserves_threshold_precision(self):
        stats = frame_stats(-1)
        stats["rain"] = 328 / (256 * 256)
        with (
            patch.object(radar.requests, "get", return_value=RadarResponse([700])),
            patch.object(radar, "load_image", return_value=object()),
            patch.object(radar, "analyze_frame", return_value=stats),
            patch.object(radar, "_km_per_pixel", return_value=1.0),
            patch.object(radar.time, "time", return_value=700),
        ):
            payload, _ = radar.run_analysis(
                0, 0, 1, 0, 0, 1, 0.005, 0.001, 30
            )
        self.assertGreater(payload["current"]["rain"], 0.005)

    def test_sensor_is_registered_and_reads_eta(self):
        class CoordinatorEntity:
            def __init__(self, coordinator):
                self.coordinator = coordinator

        modules = {}
        for name in (
            "homeassistant",
            "homeassistant.components",
            "homeassistant.components.sensor",
            "homeassistant.config_entries",
            "homeassistant.core",
            "homeassistant.helpers",
            "homeassistant.helpers.entity_platform",
            "homeassistant.helpers.update_coordinator",
            f"{PACKAGE}.coordinator",
        ):
            modules[name] = types.ModuleType(name)
        modules[PACKAGE] = package
        modules["homeassistant.components.sensor"].SensorEntity = type("SensorEntity", (), {})
        modules["homeassistant.components.sensor"].SensorStateClass = types.SimpleNamespace(
            MEASUREMENT="measurement"
        )
        modules["homeassistant.config_entries"].ConfigEntry = object
        modules["homeassistant.core"].HomeAssistant = object
        modules["homeassistant.helpers.entity_platform"].AddEntitiesCallback = object
        modules["homeassistant.helpers.update_coordinator"].CoordinatorEntity = CoordinatorEntity
        modules[f"{PACKAGE}.coordinator"].RainViewerCoordinator = object
        sensor_spec = importlib.util.spec_from_file_location(
            f"{PACKAGE}.sensor", INTEGRATION / "sensor.py"
        )
        sensor = importlib.util.module_from_spec(sensor_spec)
        with patch.dict(sys.modules, modules):
            sensor_spec.loader.exec_module(sensor)
            coordinator = types.SimpleNamespace(data={"proximity": {"eta_minutes": 5.25}})
            entry = types.SimpleNamespace(entry_id="test")
            hass = types.SimpleNamespace(data={"radar_storm_detector": {"test": coordinator}})
            entities = []
            asyncio.run(sensor.async_setup_entry(hass, entry, entities.extend))
            eta_sensor = next(
                entity for entity in entities if isinstance(entity, sensor.RainViewerStormEtaSensor)
            )
            self.assertEqual(eta_sensor.native_value, 5.25)
            self.assertEqual(eta_sensor._attr_native_unit_of_measurement, "min")
            coordinator.data = {"proximity": {"eta_minutes": None}}
            self.assertIsNone(eta_sensor.native_value)

    def test_binary_sensors_use_configured_thresholds(self):
        class CoordinatorEntity:
            def __init__(self, coordinator):
                self.coordinator = coordinator

        modules = {}
        for name in (
            "homeassistant",
            "homeassistant.components",
            "homeassistant.components.binary_sensor",
            "homeassistant.config_entries",
            "homeassistant.core",
            "homeassistant.helpers",
            "homeassistant.helpers.entity_platform",
            "homeassistant.helpers.update_coordinator",
            f"{PACKAGE}.coordinator",
        ):
            modules[name] = types.ModuleType(name)
        modules[PACKAGE] = package
        modules["homeassistant.components.binary_sensor"].BinarySensorEntity = type(
            "BinarySensorEntity", (), {}
        )
        modules["homeassistant.components.binary_sensor"].BinarySensorDeviceClass = (
            types.SimpleNamespace(MOISTURE="moisture", SAFETY="safety")
        )
        modules["homeassistant.config_entries"].ConfigEntry = object
        modules["homeassistant.core"].HomeAssistant = object
        modules["homeassistant.helpers.entity_platform"].AddEntitiesCallback = object
        modules["homeassistant.helpers.update_coordinator"].CoordinatorEntity = CoordinatorEntity
        modules[f"{PACKAGE}.coordinator"].RainViewerCoordinator = object

        binary_spec = importlib.util.spec_from_file_location(
            f"{PACKAGE}.binary_sensor", INTEGRATION / "binary_sensor.py"
        )
        binary_sensor = importlib.util.module_from_spec(binary_spec)
        with patch.dict(sys.modules, modules):
            binary_spec.loader.exec_module(binary_sensor)
            entry = types.SimpleNamespace(
                entry_id="test",
                data={"rain_threshold": 0.02, "hail_threshold": 0.005},
                options={},
            )
            coordinator = types.SimpleNamespace(
                data={"current": {"rain": 0.015, "hail": 0.004}}
            )
            rain = binary_sensor.RainViewerRainBinarySensor(coordinator, entry)
            hail = binary_sensor.RainViewerHailBinarySensor(coordinator, entry)
            self.assertFalse(rain.is_on)
            self.assertFalse(hail.is_on)

            coordinator.data = {"current": {"rain": 0.025, "hail": 0.006}}
            self.assertTrue(rain.is_on)
            self.assertTrue(hail.is_on)


if __name__ == "__main__":
    unittest.main()
