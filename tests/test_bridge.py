"""Unit tests for the record-and-forward bridge (no network calls)."""

from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from salon_agent import config
from salon_agent.bridge import (
    BridgeConfigError,
    build_dial_request,
    call_mode_for,
    mask_phone,
    owner_identity,
)
from salon_agent.tenants import TenantConfig


def _tenant(**overrides) -> TenantConfig:
    data = {
        "id": "glow-salon",
        "name": "Glow Salon",
        "phone_numbers": ["+911140001111"],
        "transfer_phone": "+919876500000",
        "owner_phone": "+919876511111",
    }
    data.update(overrides)
    return TenantConfig.from_dict(data)


class BridgeDestinationTests(unittest.TestCase):
    def test_owner_phone_wins_over_transfer_phone(self):
        self.assertEqual(_tenant().bridge_destination(), "+919876511111")

    def test_transfer_phone_is_the_fallback(self):
        tenant = _tenant(owner_phone="")
        self.assertEqual(tenant.bridge_destination(), "+919876500000")

    def test_empty_destination_is_empty(self):
        tenant = _tenant(owner_phone="", transfer_phone="")
        self.assertEqual(tenant.bridge_destination(), "")


class CallModeTests(unittest.TestCase):
    def test_bridge_mode_is_used_when_enabled(self):
        with patch.object(config, "CALL_MODE", "bridge"):
            self.assertEqual(call_mode_for(_tenant()), "bridge")

    def test_tenant_can_opt_out_of_bridge(self):
        with patch.object(config, "CALL_MODE", "bridge"):
            tenant = _tenant(bridge_enabled=False)
            self.assertEqual(call_mode_for(tenant), "ai")

    def test_ai_mode_is_unchanged(self):
        with patch.object(config, "CALL_MODE", "ai"):
            self.assertEqual(call_mode_for(_tenant()), "ai")

    def test_invalid_mode_falls_back_to_ai(self):
        with patch.object(config, "CALL_MODE", "bridgeee"):
            self.assertEqual(call_mode_for(_tenant()), "ai")


class DialRequestTests(unittest.TestCase):
    def test_request_carries_the_owner_leg(self):
        request = build_dial_request(
            trunk_id="ST_test",
            call_to="+919876511111",
            room_name="salon-glow-salon-abc",
            participant_identity="owner-job-1",
            from_number="+911140001111",
            ringing_timeout_seconds=30,
            max_call_seconds=600,
            metadata={"tenant_id": "glow-salon", "role": "owner"},
        )

        self.assertEqual(request.sip_trunk_id, "ST_test")
        self.assertEqual(request.sip_call_to, "+919876511111")
        self.assertEqual(request.sip_number, "+911140001111")
        self.assertEqual(request.room_name, "salon-glow-salon-abc")
        self.assertEqual(request.participant_identity, "owner-job-1")
        self.assertTrue(request.wait_until_answered)
        self.assertTrue(request.play_dialtone)
        self.assertTrue(request.hide_phone_number)
        self.assertEqual(request.ringing_timeout.ToNanoseconds(), 30_000_000_000)
        self.assertEqual(request.max_call_duration.ToNanoseconds(), 600_000_000_000)
        self.assertEqual(
            json.loads(request.participant_metadata),
            {"tenant_id": "glow-salon", "role": "owner"},
        )

    def test_no_trunk_is_a_config_error(self):
        with self.assertRaises(BridgeConfigError):
            build_dial_request(
                trunk_id="",
                call_to="+919876511111",
                room_name="room",
                participant_identity="owner-1",
            )

    def test_no_destination_is_a_config_error(self):
        with self.assertRaises(BridgeConfigError):
            build_dial_request(
                trunk_id="ST_test",
                call_to="",
                room_name="room",
                participant_identity="owner-1",
            )


class LoggingHelpersTests(unittest.TestCase):
    def test_mask_phone_hides_all_but_last_four_digits(self):
        self.assertEqual(mask_phone("+91 98765 11111"), "********1111")

    def test_mask_phone_handles_empty(self):
        self.assertEqual(mask_phone(""), "<empty>")

    def test_owner_identity_is_safe(self):
        identity = owner_identity("job/with spaces#1")
        self.assertTrue(identity.startswith(config.BRIDGE_PARTICIPANT_PREFIX))
        self.assertTrue(all(ch.isalnum() or ch in "-_" for ch in identity))
        self.assertNotIn("/", identity)
        self.assertNotIn("#", identity)


class BridgeTeardownTests(unittest.IsolatedAsyncioTestCase):
    async def test_deletes_room_before_disconnecting(self):
        from salon_agent import runtime

        events: list[tuple[str, str]] = []

        class FakeRoom:
            name = "salon-glow-salon-abc"

            async def disconnect(self) -> None:
                events.append(("disconnect", self.name))

        class FakeRoomService:
            async def delete_room(self, request) -> None:
                events.append(("delete", request.room))

        class FakeAPI:
            room = FakeRoomService()

        class FakeContext:
            room = FakeRoom()
            api = FakeAPI()

        await runtime._end_bridge_room(FakeContext())  # type: ignore[arg-type]

        self.assertEqual(
            events,
            [
                ("delete", "salon-glow-salon-abc"),
                ("disconnect", "salon-glow-salon-abc"),
            ],
        )

    async def test_disconnects_even_if_delete_fails(self):
        from salon_agent import runtime

        disconnected = False

        class FakeRoom:
            name = "room"

            async def disconnect(self) -> None:
                nonlocal disconnected
                disconnected = True

        class FakeRoomService:
            async def delete_room(self, request) -> None:
                raise RuntimeError("room is already gone")

        class FakeAPI:
            room = FakeRoomService()

        class FakeContext:
            room = FakeRoom()
            api = FakeAPI()

        await runtime._end_bridge_room(FakeContext())  # type: ignore[arg-type]
        self.assertTrue(disconnected)


if __name__ == "__main__":
    unittest.main()


