"""Tenant configuration and per-call tenant resolution.

The JSON registry is deliberately a development-friendly source of truth. In
production this module should load the same dataclasses from the salon
management platform's tenant API or database, with a short-lived cache.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from . import config

TENANT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}$")
ROOM_TENANT_RE = re.compile(r"^(?:salon|tenant)-([a-z0-9][a-z0-9-]*)-")
# ``sip.phoneNumber`` is the caller's number, not the number they dialed, so it
# must never be used to select a salon. Prefer explicit dispatch metadata; these
# attributes are only a fallback for SIP deployments that expose the dialed leg.
PHONE_ATTR_KEYS = (
    "sip.dialedNumber",
    "sip.trunkPhoneNumber",
)


class TenantConfigError(ValueError):
    """The tenant registry is malformed or inconsistent."""


class TenantResolutionError(LookupError):
    """A call could not be mapped to exactly one tenant."""


def normalize_phone(value: str) -> str:
    digits = re.sub(r"\D", "", value or "")
    return digits


def _lookup_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (value or "").lower())


def phone_keys(value: str) -> set[str]:
    digits = normalize_phone(value)
    if not digits:
        return set()
    keys = {digits}
    # Meta/carriers may present local numbers without a country code. Keep a
    # suffix key, but registry validation rejects ambiguous suffixes.
    if len(digits) >= 10:
        keys.add(digits[-10:])
    return keys


@dataclass(frozen=True)
class Service:
    id: str
    name: str
    duration_minutes: int
    price_inr: int | None = None
    description: str = ""

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "Service":
        try:
            service_id = str(raw["id"]).strip()
            name = str(raw["name"]).strip()
        except KeyError as exc:
            raise TenantConfigError(f"service missing {exc.args[0]}") from exc
        duration = int(raw.get("duration_minutes", raw.get("duration", 30)))
        if not service_id or not name:
            raise TenantConfigError("service id and name are required")
        if duration <= 0:
            raise TenantConfigError(f"service {service_id!r} has invalid duration")
        price = raw.get("price_inr", raw.get("price"))
        return cls(
            id=service_id,
            name=name,
            duration_minutes=duration,
            price_inr=int(price) if price is not None else None,
            description=str(raw.get("description", "")).strip(),
        )


@dataclass(frozen=True)
class StaffMember:
    id: str
    name: str
    service_ids: tuple[str, ...] = ()
    phone: str = ""
    active: bool = True

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "StaffMember":
        staff_id = str(raw.get("id", "")).strip()
        name = str(raw.get("name", "")).strip()
        if not staff_id or not name:
            raise TenantConfigError("staff id and name are required")
        services = raw.get("service_ids", raw.get("services", []))
        if isinstance(services, str):
            services = [services]
        return cls(
            id=staff_id,
            name=name,
            service_ids=tuple(str(s).strip() for s in services if str(s).strip()),
            phone=str(raw.get("phone", "")).strip(),
            active=bool(raw.get("active", True)),
        )


@dataclass(frozen=True)
class BookingConfig:
    provider: str = "mock"
    base_url_env: str = ""
    api_key_env: str = ""
    timeout_seconds: float = 10.0

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> "BookingConfig":
        raw = raw or {}
        return cls(
            provider=str(raw.get("provider", "mock")).strip().lower() or "mock",
            base_url_env=str(raw.get("base_url_env", "")).strip(),
            api_key_env=str(raw.get("api_key_env", "")).strip(),
            timeout_seconds=float(raw.get("timeout_seconds", 10.0)),
        )


@dataclass(frozen=True)
class TenantConfig:
    id: str
    name: str
    phone_numbers: tuple[str, ...]
    timezone: str = "Asia/Kolkata"
    default_language: str = "hinglish"
    supported_languages: tuple[str, ...] = ("hinglish", "hindi", "english")
    greeting: str | None = None
    voice: str | None = None
    tts_instructions: str | None = None
    business_hours: Mapping[str, tuple[tuple[str, str], ...]] = field(
        default_factory=dict
    )
    services: tuple[Service, ...] = ()
    staff: tuple[StaffMember, ...] = ()
    booking: BookingConfig = field(default_factory=BookingConfig)
    transfer_phone: str = ""
    # Number dialed when the call is bridged to a human. Falls back to
    # ``transfer_phone`` for registries written before owner_phone existed.
    owner_phone: str = ""
    # Allows a single tenant to keep the AI assistant when the deployment is in
    # bridge mode.
    bridge_enabled: bool = True
    recording_enabled: bool = True
    policies: Mapping[str, str] = field(default_factory=dict)
    metadata: Mapping[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "TenantConfig":
        tenant_id = str(raw.get("id", "")).strip()
        name = str(raw.get("name", "")).strip()
        if not TENANT_ID_RE.match(tenant_id):
            raise TenantConfigError(
                f"tenant id {tenant_id!r} must match {TENANT_ID_RE.pattern}"
            )
        if not name:
            raise TenantConfigError(f"tenant {tenant_id!r} is missing a name")

        phones = raw.get("phone_numbers", raw.get("phone_number", [])) or []
        if isinstance(phones, str):
            phones = [phones]
        phone_numbers = tuple(str(p).strip() for p in phones if str(p).strip())

        default_language = str(raw.get("default_language", "hinglish")).strip().lower()
        if not default_language:
            raise TenantConfigError(f"tenant {tenant_id!r} has no default language")
        languages = raw.get("supported_languages", [default_language])
        if isinstance(languages, str):
            languages = [languages]
        supported = tuple(
            dict.fromkeys(
                [default_language]
                + [str(lang).strip().lower() for lang in languages if str(lang).strip()]
            )
        )

        services = tuple(
            Service.from_dict(item) for item in (raw.get("services") or [])
        )
        staff = tuple(
            StaffMember.from_dict(item) for item in (raw.get("staff") or [])
        )
        service_ids = {service.id for service in services}
        for member in staff:
            unknown = set(member.service_ids) - service_ids
            if unknown:
                raise TenantConfigError(
                    f"staff {member.id!r} references unknown services: "
                    + ", ".join(sorted(unknown))
                )

        business_hours: dict[str, tuple[tuple[str, str], ...]] = {}
        for day, windows in (raw.get("business_hours") or {}).items():
            parsed: list[tuple[str, str]] = []
            for window in windows or []:
                if isinstance(window, (list, tuple)) and len(window) == 2:
                    parsed.append((str(window[0]), str(window[1])))
                elif isinstance(window, str) and "-" in window:
                    start, end = window.split("-", 1)
                    parsed.append((start.strip(), end.strip()))
            business_hours[str(day).lower()] = tuple(parsed)

        policies = raw.get("policies") or {}
        metadata = raw.get("metadata") or {}
        if not isinstance(policies, Mapping) or not isinstance(metadata, Mapping):
            raise TenantConfigError(
                f"tenant {tenant_id!r} policies/metadata must be objects"
            )

        return cls(
            id=tenant_id,
            name=name,
            phone_numbers=phone_numbers,
            timezone=str(raw.get("timezone", "Asia/Kolkata")).strip() or "Asia/Kolkata",
            default_language=default_language,
            supported_languages=supported,
            greeting=str(raw["greeting"]).strip() if raw.get("greeting") else None,
            voice=str(raw["voice"]).strip() if raw.get("voice") else None,
            tts_instructions=(
                str(raw["tts_instructions"]).strip()
                if raw.get("tts_instructions")
                else None
            ),
            business_hours=business_hours,
            services=services,
            staff=staff,
            booking=BookingConfig.from_dict(raw.get("booking")),
            transfer_phone=str(raw.get("transfer_phone", "")).strip(),
            owner_phone=str(raw.get("owner_phone", "")).strip(),
            bridge_enabled=bool(raw.get("bridge_enabled", True)),
            recording_enabled=bool(raw.get("recording_enabled", True)),
            policies={str(k): str(v) for k, v in policies.items()},
            metadata=dict(metadata),
        )

    def service_by_id_or_name(self, value: str) -> Service | None:
        needle = _lookup_key(value)
        for service in self.services:
            if needle in {_lookup_key(service.id), _lookup_key(service.name)}:
                return service
        return None

    def staff_by_id_or_name(self, value: str) -> StaffMember | None:
        needle = _lookup_key(value)
        for member in self.staff:
            if needle in {_lookup_key(member.id), _lookup_key(member.name)}:
                return member
        return None

    def bridge_destination(self) -> str:
        """Return the number to dial when bridging a call to a human."""
        return (self.owner_phone or self.transfer_phone).strip()


class TenantRegistry:
    def __init__(self, tenants: list[TenantConfig]) -> None:
        if not tenants:
            raise TenantConfigError("tenant registry is empty")
        self._by_id: dict[str, TenantConfig] = {}
        self._by_phone: dict[str, TenantConfig] = {}
        for tenant in tenants:
            if tenant.id in self._by_id:
                raise TenantConfigError(f"duplicate tenant id {tenant.id!r}")
            self._by_id[tenant.id] = tenant
            for number in tenant.phone_numbers:
                for key in phone_keys(number):
                    existing = self._by_phone.get(key)
                    if existing and existing.id != tenant.id:
                        raise TenantConfigError(
                            f"phone key {key!r} is shared by {existing.id!r} and "
                            f"{tenant.id!r}"
                        )
                    self._by_phone[key] = tenant

    @classmethod
    def from_path(cls, path: Path) -> "TenantRegistry":
        if not path.is_file():
            raise TenantConfigError(
                f"tenant registry not found: {path}. Create it from "
                "tenants/tenants.example.json or set TENANTS_FILE."
            )
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise TenantConfigError(f"invalid tenant JSON in {path}: {exc}") from exc
        if isinstance(raw, dict):
            raw = raw.get("tenants", [])
        if not isinstance(raw, list):
            raise TenantConfigError(f"{path} must contain a list or a 'tenants' list")
        return cls([TenantConfig.from_dict(item) for item in raw])

    @classmethod
    def load(cls, path: Path | None = None) -> "TenantRegistry":
        return cls.from_path(path or config.TENANTS_FILE)

    def get(self, tenant_id: str) -> TenantConfig:
        tenant = self._by_id.get(tenant_id)
        if tenant is None:
            raise TenantResolutionError(f"unknown tenant id {tenant_id!r}")
        return tenant

    def by_phone(self, number: str) -> TenantConfig | None:
        matches = {
            tenant.id: tenant
            for key in phone_keys(number)
            if (tenant := self._by_phone.get(key)) is not None
        }
        if len(matches) > 1:
            raise TenantResolutionError(
                f"phone number {number!r} maps to multiple tenants: "
                + ", ".join(sorted(matches))
            )
        return next(iter(matches.values()), None)

    @property
    def tenants(self) -> tuple[TenantConfig, ...]:
        return tuple(self._by_id.values())

    def __len__(self) -> int:
        return len(self._by_id)

    def resolve(
        self,
        *,
        job_metadata: str = "",
        room_metadata: str = "",
        room_name: str = "",
        participant_attributes: Mapping[str, str] | None = None,
        default_tenant_id: str = "",
    ) -> TenantConfig:
        for raw in (job_metadata, room_metadata):
            tenant_id = _tenant_id_from_metadata(raw)
            if tenant_id:
                return self.get(tenant_id)

        match = ROOM_TENANT_RE.match(room_name or "")
        if match and match.group(1) in self._by_id:
            return self._by_id[match.group(1)]

        for key in PHONE_ATTR_KEYS:
            value = (participant_attributes or {}).get(key, "")
            if value:
                tenant = self.by_phone(value)
                if tenant is not None:
                    return tenant

        if default_tenant_id:
            return self.get(default_tenant_id)
        if len(self._by_id) == 1:
            return next(iter(self._by_id.values()))

        raise TenantResolutionError(
            "call did not include a tenant_id in job/room metadata, a tenant room "
            "prefix, a known dialed phone number, or DEFAULT_TENANT_ID"
        )


def _tenant_id_from_metadata(raw: str) -> str:
    value = (raw or "").strip()
    if not value:
        return ""
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        return value
    if isinstance(parsed, dict):
        for key in ("tenant_id", "tenantId", "tenant"):
            candidate = parsed.get(key)
            if isinstance(candidate, str) and candidate.strip():
                return candidate.strip()
    if isinstance(parsed, str):
        return parsed.strip()
    return ""
