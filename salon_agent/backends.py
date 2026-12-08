"""Booking backends.

The agent must never own the salon's calendar. These adapters are the boundary
between the voice agent and the salon management platform. ``MockSalonBackend``
is for local development; ``HttpSalonBackend`` documents a small HTTP contract
that can be implemented by the real platform or replaced with a vendor SDK.
"""

from __future__ import annotations

import os
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping, Protocol

import httpx

from .tenants import BookingConfig, Service, TenantConfig, TenantConfigError


class SalonBackendError(RuntimeError):
    """A booking backend could not complete the requested operation."""


class BookingError(SalonBackendError):
    """The requested booking is invalid or unavailable."""


@dataclass(frozen=True)
class Booking:
    id: str
    tenant_id: str
    service_id: str
    service_name: str
    date: str
    time: str
    customer_name: str
    phone: str
    staff_id: str | None = None
    status: str = "confirmed"

    def to_dict(self) -> dict[str, Any]:
        return {
            "booking_id": self.id,
            "tenant_id": self.tenant_id,
            "service_id": self.service_id,
            "service_name": self.service_name,
            "staff_id": self.staff_id,
            "date": self.date,
            "time": self.time,
            "customer_name": self.customer_name,
            "phone": self.phone,
            "status": self.status,
        }


class SalonBackend(Protocol):
    async def list_services(self) -> list[Service]: ...

    async def check_availability(
        self, service_id: str, date: str, staff_id: str | None = None
    ) -> list[str]: ...

    async def create_booking(
        self,
        *,
        service_id: str,
        date: str,
        time: str,
        customer_name: str,
        phone: str,
        staff_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> Booking: ...

    async def get_booking(self, booking_id: str) -> Booking | None: ...

    async def cancel_booking(self, booking_id: str) -> Booking | None: ...

    async def reschedule_booking(
        self,
        booking_id: str,
        *,
        date: str,
        time: str,
        staff_id: str | None = None,
    ) -> Booking | None: ...

    async def aclose(self) -> None: ...


def _validate_date(value: str) -> str:
    try:
        return datetime.strptime(value, "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError as exc:
        raise BookingError("date must be YYYY-MM-DD") from exc


def _validate_time(value: str) -> str:
    try:
        return datetime.strptime(value, "%H:%M").strftime("%H:%M")
    except ValueError as exc:
        raise BookingError("time must be HH:MM in 24-hour format") from exc


class MockSalonBackend:
    """In-memory backend for local development and tests.

    It is intentionally simple: slots are every 30 minutes from 10:00 to 19:00,
    and data disappears when the process exits. Do not use it in production.
    """

    def __init__(self, tenant: TenantConfig) -> None:
        self.tenant = tenant
        self._bookings: dict[str, Booking] = {}
        self._idempotency: dict[str, str] = {}

    async def list_services(self) -> list[Service]:
        return list(self.tenant.services)

    async def check_availability(
        self, service_id: str, date: str, staff_id: str | None = None
    ) -> list[str]:
        self._service(service_id)
        day = _validate_date(date)
        if staff_id and self.tenant.staff_by_id_or_name(staff_id) is None:
            raise BookingError(f"unknown staff member {staff_id!r}")
        busy = {
            booking.time
            for booking in self._bookings.values()
            if booking.date == day
            and booking.status == "confirmed"
            and (staff_id is None or booking.staff_id == staff_id)
        }
        slots: list[str] = []
        for hour in range(10, 19):
            for minute in (0, 30):
                slot = f"{hour:02d}:{minute:02d}"
                if slot not in busy:
                    slots.append(slot)
        return slots

    async def create_booking(
        self,
        *,
        service_id: str,
        date: str,
        time: str,
        customer_name: str,
        phone: str,
        staff_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> Booking:
        if idempotency_key and idempotency_key in self._idempotency:
            return self._bookings[self._idempotency[idempotency_key]]
        service = self._service(service_id)
        day = _validate_date(date)
        slot = _validate_time(time)
        if slot not in await self.check_availability(service_id, day, staff_id):
            raise BookingError(f"{slot} on {day} is not available")
        if staff_id and self.tenant.staff_by_id_or_name(staff_id) is None:
            raise BookingError(f"unknown staff member {staff_id!r}")

        booking = Booking(
            id=f"BK-{self.tenant.id}-{uuid.uuid4().hex[:8].upper()}",
            tenant_id=self.tenant.id,
            service_id=service.id,
            service_name=service.name,
            staff_id=staff_id,
            date=day,
            time=slot,
            customer_name=customer_name.strip(),
            phone=phone.strip(),
        )
        self._bookings[booking.id] = booking
        if idempotency_key:
            self._idempotency[idempotency_key] = booking.id
        return booking

    async def get_booking(self, booking_id: str) -> Booking | None:
        needle = booking_id.strip()
        if needle in self._bookings:
            return self._bookings[needle]
        needle_lower = needle.lower()
        for key, booking in self._bookings.items():
            if key.lower() == needle_lower:
                return booking
        return None

    async def cancel_booking(self, booking_id: str) -> Booking | None:
        booking = await self.get_booking(booking_id)
        if booking is None:
            return None
        cancelled = Booking(**{**booking.__dict__, "status": "cancelled"})
        self._bookings[cancelled.id] = cancelled
        return cancelled

    async def reschedule_booking(
        self,
        booking_id: str,
        *,
        date: str,
        time: str,
        staff_id: str | None = None,
    ) -> Booking | None:
        booking = await self.get_booking(booking_id)
        if booking is None:
            return None
        day = _validate_date(date)
        slot = _validate_time(time)
        if slot not in await self.check_availability(booking.service_id, day, staff_id):
            raise BookingError(f"{slot} on {day} is not available")
        updated = Booking(
            **{
                **booking.__dict__,
                "date": day,
                "time": slot,
                "staff_id": staff_id if staff_id is not None else booking.staff_id,
                "status": "confirmed",
            }
        )
        self._bookings[updated.id] = updated
        return updated

    async def aclose(self) -> None:
        return None

    def _service(self, service_id: str) -> Service:
        service = self.tenant.service_by_id_or_name(service_id)
        if service is None:
            raise BookingError(f"unknown service {service_id!r}")
        return service


class HttpSalonBackend:
    """Example HTTP adapter for a salon management API.

    Expected contract::

        GET  /services
        GET  /availability?service_id=...&date=YYYY-MM-DD&staff_id=...
        POST /appointments
        GET  /appointments/{booking_id}
        POST /appointments/{booking_id}/cancel
        POST /appointments/{booking_id}/reschedule

    The real adapter should be changed to match the platform's API, including
    authentication, retries, idempotency, and tenant-scoped credentials.
    """

    def __init__(self, tenant: TenantConfig, booking: BookingConfig) -> None:
        base_url_env = booking.base_url_env
        api_key_env = booking.api_key_env
        base_url = os.getenv(base_url_env, "").strip() if base_url_env else ""
        api_key = os.getenv(api_key_env, "").strip() if api_key_env else ""
        if not base_url:
            raise TenantConfigError(
                f"tenant {tenant.id!r} booking.base_url_env={base_url_env!r} "
                "is not set in the environment"
            )
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self.tenant = tenant
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers=headers,
            timeout=booking.timeout_seconds,
        )

    async def list_services(self) -> list[Service]:
        payload = await self._get("/services")
        items = payload.get("services", payload) if isinstance(payload, dict) else payload
        return [Service.from_dict(item) for item in items]

    async def check_availability(
        self, service_id: str, date: str, staff_id: str | None = None
    ) -> list[str]:
        params = {"service_id": service_id, "date": _validate_date(date)}
        if staff_id:
            params["staff_id"] = staff_id
        payload = await self._get("/availability", params=params)
        slots = payload.get("slots", payload) if isinstance(payload, dict) else payload
        return [str(slot) for slot in slots]

    async def create_booking(
        self,
        *,
        service_id: str,
        date: str,
        time: str,
        customer_name: str,
        phone: str,
        staff_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> Booking:
        payload = {
            "tenant_id": self.tenant.id,
            "service_id": service_id,
            "date": _validate_date(date),
            "time": _validate_time(time),
            "customer_name": customer_name,
            "phone": phone,
        }
        if staff_id:
            payload["staff_id"] = staff_id
        if idempotency_key:
            payload["idempotency_key"] = idempotency_key
        data = await self._request("POST", "/appointments", json=payload)
        return _booking_from_payload(self.tenant.id, data)

    async def get_booking(self, booking_id: str) -> Booking | None:
        data = await self._request(
            "GET", f"/appointments/{booking_id}", allow_404=True
        )
        return None if data is None else _booking_from_payload(self.tenant.id, data)

    async def cancel_booking(self, booking_id: str) -> Booking | None:
        data = await self._request(
            "POST", f"/appointments/{booking_id}/cancel", allow_404=True
        )
        return None if data is None else _booking_from_payload(self.tenant.id, data)

    async def reschedule_booking(
        self,
        booking_id: str,
        *,
        date: str,
        time: str,
        staff_id: str | None = None,
    ) -> Booking | None:
        payload = {"date": _validate_date(date), "time": _validate_time(time)}
        if staff_id:
            payload["staff_id"] = staff_id
        data = await self._request(
            "POST",
            f"/appointments/{booking_id}/reschedule",
            json=payload,
            allow_404=True,
        )
        return None if data is None else _booking_from_payload(self.tenant.id, data)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _get(self, path: str, params: Mapping[str, Any] | None = None) -> Any:
        return await self._request("GET", path, params=params)

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Mapping[str, Any] | None = None,
        allow_404: bool = False,
    ) -> Any:
        try:
            response = await self._client.request(method, path, params=params, json=json)
        except httpx.HTTPError as exc:
            raise SalonBackendError(f"salon API request failed: {exc}") from exc
        if allow_404 and response.status_code == 404:
            return None
        if response.status_code >= 400:
            raise SalonBackendError(
                f"salon API returned {response.status_code}: {response.text[:300]}"
            )
        if not response.content:
            return {}
        return response.json()


def _booking_from_payload(tenant_id: str, payload: Mapping[str, Any]) -> Booking:
    return Booking(
        id=str(payload.get("booking_id", payload.get("id", ""))),
        tenant_id=str(payload.get("tenant_id", tenant_id)),
        service_id=str(payload.get("service_id", "")),
        service_name=str(payload.get("service_name", "")),
        staff_id=(
            str(payload["staff_id"]) if payload.get("staff_id") is not None else None
        ),
        date=str(payload.get("date", "")),
        time=str(payload.get("time", "")),
        customer_name=str(payload.get("customer_name", "")),
        phone=str(payload.get("phone", "")),
        status=str(payload.get("status", "confirmed")),
    )


def build_backend(tenant: TenantConfig) -> SalonBackend:
    provider = tenant.booking.provider
    if provider == "mock":
        return MockSalonBackend(tenant)
    if provider in {"http", "salon_api", "api"}:
        return HttpSalonBackend(tenant, tenant.booking)
    raise TenantConfigError(
        f"tenant {tenant.id!r} has unsupported booking provider {provider!r}"
    )
