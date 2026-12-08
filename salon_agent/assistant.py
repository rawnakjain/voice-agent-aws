"""Tenant-bound agent and booking tools."""

from __future__ import annotations

import json
from typing import Any

from livekit.agents import Agent, function_tool

from .backends import Booking, SalonBackend, SalonBackendError
from .prompts import build_instructions
from .tenants import TenantConfig


def _json(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, default=str)


def _booking_payload(booking: Booking | None) -> dict[str, Any] | None:
    return booking.to_dict() if booking else None


class SalonAssistant(Agent):
    """One agent instance per call, bound to one salon tenant."""

    def __init__(self, tenant: TenantConfig, backend: SalonBackend) -> None:
        self.tenant = tenant
        self.backend = backend
        super().__init__(instructions=build_instructions(tenant))

    def _service_id(self, value: str) -> str:
        service = self.tenant.service_by_id_or_name(value)
        return service.id if service else value.strip()

    def _staff_id(self, value: str | None) -> str | None:
        if not value:
            return None
        staff = self.tenant.staff_by_id_or_name(value)
        return staff.id if staff else value.strip()

    @function_tool
    async def list_services(self) -> str:
        """List the salon's services, durations, and prices."""
        try:
            services = await self.backend.list_services()
            return _json(
                {
                    "ok": True,
                    "tenant": self.tenant.name,
                    "services": [
                        {
                            "service_id": service.id,
                            "name": service.name,
                            "duration_minutes": service.duration_minutes,
                            "price_inr": service.price_inr,
                            "description": service.description,
                        }
                        for service in services
                    ],
                }
            )
        except SalonBackendError as exc:
            return _json({"ok": False, "error": str(exc)})

    @function_tool
    async def check_availability(
        self, service: str, date: str, staff: str | None = None
    ) -> str:
        """Check available appointment times for a service and date.

        Args:
            service: Service id or name, for example "haircut".
            date: Date in YYYY-MM-DD format.
            staff: Optional staff id or name.
        """
        try:
            slots = await self.backend.check_availability(
                self._service_id(service), date, self._staff_id(staff)
            )
            return _json(
                {
                    "ok": True,
                    "service": service,
                    "date": date,
                    "staff": staff,
                    "slots": slots,
                }
            )
        except SalonBackendError as exc:
            return _json({"ok": False, "error": str(exc)})

    @function_tool
    async def book_appointment(
        self,
        service: str,
        date: str,
        time: str,
        customer_name: str,
        phone: str,
        staff: str | None = None,
    ) -> str:
        """Book an appointment after the caller confirms all details.

        Args:
            service: Service id or name.
            date: Date in YYYY-MM-DD format.
            time: Time in 24-hour HH:MM format.
            customer_name: Caller's name.
            phone: Caller's phone number.
            staff: Optional preferred staff id or name.
        """
        service_id = self._service_id(service)
        staff_id = self._staff_id(staff)
        idempotency_key = (
            f"{self.tenant.id}:{phone.strip()}:{service_id}:{date}:{time}:{staff_id or ''}"
        )
        try:
            booking = await self.backend.create_booking(
                service_id=service_id,
                date=date,
                time=time,
                customer_name=customer_name,
                phone=phone,
                staff_id=staff_id,
                idempotency_key=idempotency_key,
            )
            return _json({"ok": True, "booking": _booking_payload(booking)})
        except SalonBackendError as exc:
            return _json({"ok": False, "error": str(exc)})

    @function_tool
    async def get_booking(self, booking_id: str) -> str:
        """Look up an existing booking by its booking id."""
        try:
            booking = await self.backend.get_booking(booking_id)
            if booking is None:
                return _json({"ok": False, "error": "booking not found"})
            return _json({"ok": True, "booking": _booking_payload(booking)})
        except SalonBackendError as exc:
            return _json({"ok": False, "error": str(exc)})

    @function_tool
    async def cancel_appointment(self, booking_id: str) -> str:
        """Cancel an existing booking after the caller confirms."""
        try:
            booking = await self.backend.cancel_booking(booking_id)
            if booking is None:
                return _json({"ok": False, "error": "booking not found"})
            return _json({"ok": True, "booking": _booking_payload(booking)})
        except SalonBackendError as exc:
            return _json({"ok": False, "error": str(exc)})

    @function_tool
    async def reschedule_appointment(
        self,
        booking_id: str,
        date: str,
        time: str,
        staff: str | None = None,
    ) -> str:
        """Move an existing booking to a new date and time.

        Args:
            booking_id: The existing booking id.
            date: New date in YYYY-MM-DD format.
            time: New time in 24-hour HH:MM format.
            staff: Optional new staff id or name.
        """
        try:
            booking = await self.backend.reschedule_booking(
                booking_id,
                date=date,
                time=time,
                staff_id=self._staff_id(staff),
            )
            if booking is None:
                return _json({"ok": False, "error": "booking not found"})
            return _json({"ok": True, "booking": _booking_payload(booking)})
        except SalonBackendError as exc:
            return _json({"ok": False, "error": str(exc)})
