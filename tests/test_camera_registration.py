"""Recorder and camera registry compatibility across Home Assistant versions."""

import unittest
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from types import SimpleNamespace as NS
from typing import TypedDict
from unittest.mock import Mock, patch

import test_integration as t


@dataclass(kw_only=True, slots=True)
class ModernDeviceInfo:
    """Reject deprecated keywords just as the failing HA registration does."""

    identifiers: set
    name: str
    manufacturer: str
    model: str | None
    sw_version: str | None
    serial_number: str
    via_device_id: str


class LegacyDeviceInfo(TypedDict, total=False):
    via_device: tuple[str, str]


class TransitionalDeviceInfo(LegacyDeviceInfo, total=False):
    via_device_id: str


class CameraRegistrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.entry = NS(entry_id="A", data={}, async_on_unload=Mock())
        self.c = t.m.HikvisionCoordinator.__new__(t.m.HikvisionCoordinator)
        self.c.entry = self.entry
        self.c.data = {
            "device_xml": ET.fromstring(t.DEVICE),
            "cameras": [{"id": str(n), "name": "Camera 01"} for n in range(1, 9)],
        }
        self.c.last_update_success = True
        self.c.async_add_listener = Mock()
        self.hass = NS(data={t.m.DOMAIN: {"A": self.c}})
        self.registry = Mock()
        self.register_parent("ha-registry-id")

    def register_parent(self, device_id):
        self.registry.async_get_or_create.return_value = NS(id=device_id)
        integration = t.release.services
        with patch.object(integration.dr, "async_get", return_value=self.registry, create=True):
            integration._create_parent_dvr_device(self.hass, self.entry, self.c)

    async def test_eight_cameras_keep_ids_and_link_to_registered_parent(self):
        kwargs = self.registry.async_get_or_create.call_args.kwargs
        self.assertEqual(kwargs["identifiers"], {(t.m.DOMAIN, "TEST")})
        self.assertEqual(kwargs["config_entry_id"], "A")
        entities = []
        await t.camera.async_setup_entry(self.hass, self.entry, entities.extend)
        self.assertEqual(len(entities), 8)
        with patch.object(t.h, "DeviceInfo", ModernDeviceInfo):
            for n, entity in enumerate(entities, 1):
                info = entity.device_info
                self.assertEqual(info.via_device_id, "ha-registry-id")
                self.assertEqual(info.identifiers, {(t.m.DOMAIN, f"TEST_cam_{n}")})
                self.assertEqual(entity._attr_unique_id, f"hikvision_TEST_camera_{n}")

    async def test_all_child_sensors_share_recorder_without_deprecated_field(self):
        with patch.object(t.h, "DeviceInfo", ModernDeviceInfo):
            for platform, per_camera in ((t.sensor, 17), (t.binary, 23)):
                entities = []
                await platform.async_setup_entry(self.hass, self.entry, entities.extend)
                children = [e for e in entities if hasattr(e, "_cam_id")]
                self.assertEqual(len(children), per_camera * 8)
                self.assertEqual({e._cam_id for e in children}, set("12345678"))
                for entity in children:
                    info = entity.device_info
                    self.assertEqual(info.via_device_id, "ha-registry-id")
                    self.assertEqual(info.identifiers, {(t.m.DOMAIN, f"TEST_cam_{entity._cam_id}")})

    async def test_late_discovery_uses_id_from_current_setup(self):
        self.register_parent("new-registry-id")
        entities = []
        await t.camera.async_setup_entry(self.hass, self.entry, entities.extend)
        self.c.data["cameras"].append({"id": "9"})
        self.c.async_add_listener.call_args.args[0]()
        self.assertEqual(len(entities), 9)
        with patch.object(t.h, "DeviceInfo", TransitionalDeviceInfo):
            info = entities[-1].device_info
        self.assertEqual(info["via_device_id"], "new-registry-id")
        self.assertNotIn("via_device", info)

    def test_older_core_keeps_serial_based_parent_link(self):
        camera = t.camera.HikvisionCameraEntity(self.c, "TEST", "1")
        with patch.object(t.h, "DeviceInfo", LegacyDeviceInfo):
            info = camera.device_info
        self.assertEqual(info["via_device"], (t.m.DOMAIN, "TEST"))
        self.assertNotIn("via_device_id", info)
