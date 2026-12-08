"""Unit tests for tenant routing, prompts, and the mock booking backend."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from salon_agent.backends import MockSalonBackend
from salon_agent.prompts import (
    build_greeting,
    build_instructions,
    greeting_audio_path,
)
from salon_agent.tenants import (
    TenantConfigError,
    TenantRegistry,
    TenantResolutionError,
    normalize_phone,
)


def _tenant(tenant_id: str, phone: str, **overrides):
    data = {
        "id": tenant_id,
        "name": f"Salon {tenant_id}",
        "phone_numbers": [phone],
        "timezone": "Asia/Kolkata",
        "default_language": "hinglish",
        "greeting": "Hi! बताइए, how can I help you?",
        "business_hours": {"mon": [["10:00", "20:00"]]},
        "services": [
            {
                "id": "haircut",
                "name": "Haircut",
                "duration_minutes": 45,
                "price_inr": 800,
            }
        ],
        "staff": [{"id": "priya", "name": "Priya", "service_ids": ["haircut"]}],
        "booking": {"provider": "mock"},
    }
    data.update(overrides)
    return data


def _registry(*tenants) -> TenantRegistry:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "tenants.json"
        path.write_text(json.dumps({"tenants": list(tenants)}), encoding="utf-8")
        return TenantRegistry.from_path(path)


class TenantRegistryTests(unittest.TestCase):
    def test_normalize_phone(self):
        self.assertEqual(normalize_phone("+91 98765-43210"), "919876543210")

    def test_resolve_from_job_metadata(self):
        registry = _registry(
            _tenant("salon-a", "+919876543210"),
            _tenant("salon-b", "+919876543211"),
        )
        tenant = registry.resolve(job_metadata='{"tenant_id":"salon-b"}')
        self.assertEqual(tenant.id, "salon-b")

    def test_resolve_from_room_metadata(self):
        registry = _registry(_tenant("salon-a", "+919876543210"))
        tenant = registry.resolve(room_metadata='{"tenant_id":"salon-a"}')
        self.assertEqual(tenant.id, "salon-a")

    def test_resolve_from_room_prefix(self):
        registry = _registry(_tenant("salon-a", "+919876543210"))
        tenant = registry.resolve(room_name="salon-salon-a-abc123")
        self.assertEqual(tenant.id, "salon-a")

    def test_resolve_from_dialed_number(self):
        registry = _registry(_tenant("salon-a", "+919876543210"))
        tenant = registry.resolve(
            participant_attributes={"sip.dialedNumber": "+91 98765 43210"}
        )
        self.assertEqual(tenant.id, "salon-a")

    def test_unknown_tenant_fails_closed(self):
        registry = _registry(
            _tenant("salon-a", "+919876543210"),
            _tenant("salon-b", "+919876543211"),
        )
        with self.assertRaises(TenantResolutionError):
            registry.resolve()

    def test_duplicate_phone_rejected(self):
        with self.assertRaises(TenantConfigError):
            _registry(
                _tenant("salon-a", "+919876543210"),
                _tenant("salon-b", "+919876543210"),
            )

    def test_single_tenant_is_legacy_fallback(self):
        registry = _registry(_tenant("salon-a", "+919876543210"))
        self.assertEqual(registry.resolve().id, "salon-a")


class PromptTests(unittest.TestCase):
    def test_prompt_contains_tenant_context_and_tools_policy(self):
        tenant = _registry(_tenant("salon-a", "+919876543210")).get("salon-a")
        prompt = build_instructions(tenant)
        self.assertIn("Salon salon-a", prompt)
        self.assertIn("Haircut", prompt)
        self.assertIn("Hinglish", prompt)
        self.assertIn("check_availability", prompt.lower())
        self.assertEqual(build_greeting(tenant), "Hi! बताइए, how can I help you?")
        # This tenant matches the global greeting/voice, so the global cached
        # WAV is safe to reuse in the legacy single-tenant path.
        self.assertIsNotNone(greeting_audio_path(tenant))

    def test_custom_greeting_does_not_reuse_global_audio(self):
        tenant = _registry(
            _tenant(
                "salon-a",
                "+919876543210",
                greeting="Namaste from a different salon!",
            )
        ).get("salon-a")
        self.assertIsNone(greeting_audio_path(tenant))


class MockBackendTests(unittest.IsolatedAsyncioTestCase):
    async def test_booking_lifecycle_is_tenant_scoped(self):
        tenant = _registry(_tenant("salon-a", "+919876543210")).get("salon-a")
        backend = MockSalonBackend(tenant)
        slots = await backend.check_availability("haircut", "2026-11-02")
        self.assertIn("10:00", slots)

        booking = await backend.create_booking(
            service_id="haircut",
            date="2026-11-02",
            time="10:00",
            customer_name="Test",
            phone="+919876543210",
            idempotency_key="same-request",
        )
        self.assertEqual(booking.tenant_id, "salon-a")
        self.assertEqual(booking.status, "confirmed")

        duplicate = await backend.create_booking(
            service_id="haircut",
            date="2026-11-02",
            time="10:00",
            customer_name="Test",
            phone="+919876543210",
            idempotency_key="same-request",
        )
        self.assertEqual(duplicate.id, booking.id)

        cancelled = await backend.cancel_booking(booking.id.lower())
        self.assertEqual(cancelled.status, "cancelled")


if __name__ == "__main__":
    unittest.main()
