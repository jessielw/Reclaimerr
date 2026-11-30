from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal

from backend.enums import MediaType

if TYPE_CHECKING:
    from backend.database.models import GeneralSettings

MAX_AUTO_DELETE_DELAY_DAYS = 3650
AutoDeletePolicyState = Literal[
    "disabled",
    "scheduled",
    "eligible",
    "postponed",
    "canceled",
    "waiting_for_disk_pressure",
    "disk_pressure_paused",
]


def pressure_rule_ids(settings: GeneralSettings | None) -> set[int]:
    """Keep selected rules out of the ordinary deletion schedule, even when paused."""
    raw = settings.storage_pressure_policy if settings else None
    ids = raw.get("rule_ids") if isinstance(raw, dict) else None
    return (
        {i for i in ids if type(i) is int and i > 0} if isinstance(ids, list) else set()
    )


@dataclass(slots=True, frozen=True)
class AutoDeletePolicy:
    is_configured: bool
    is_enabled: bool
    delay_days: int
    eligible_at: datetime
    is_eligible: bool
    state: AutoDeletePolicyState


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _valid_override(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value < 0 or value > MAX_AUTO_DELETE_DELAY_DAYS:
        return None
    return value


def resolve_auto_delete_policy(
    *,
    media_type: MediaType,
    matched_rule_ids: Sequence[int],
    created_at: datetime,
    timer_started_at: datetime | None = None,
    postponed_until: datetime | None = None,
    cancelled_at: datetime | None = None,
    rule_actions_by_id: Mapping[int, Mapping[str, Any] | None],
    movie_delay_days: int,
    series_delay_days: int,
    now: datetime | None = None,
    storage_pressure_settings: GeneralSettings | None = None,
) -> AutoDeletePolicy:
    """Resolve the current auto-delete deadline for a candidate."""

    global_delay = (
        movie_delay_days if media_type is MediaType.MOVIE else series_delay_days
    )
    global_delay = min(max(global_delay, 0), MAX_AUTO_DELETE_DELAY_DAYS)
    matched_delays: list[int] = []
    pressure_delays: list[int] = []
    pressure_rules = pressure_rule_ids(storage_pressure_settings)
    for rule_id in matched_rule_ids:
        action = rule_actions_by_id.get(rule_id)
        if not action or action.get("auto_delete_enabled") is not True:
            continue
        override = _valid_override(action.get("auto_delete_delay_days"))
        delays = pressure_delays if rule_id in pressure_rules else matched_delays
        delays.append(override if override is not None else global_delay)

    pressure_only = bool(pressure_delays and not matched_delays)
    if pressure_only:
        matched_delays = pressure_delays
    is_configured = bool(matched_delays)
    delay_days = max(matched_delays, default=global_delay)
    timer_origin = timer_started_at or created_at
    eligible_at = _as_utc(timer_origin) + timedelta(days=delay_days)
    if postponed_until is not None:
        eligible_at = max(eligible_at, _as_utc(postponed_until))
    effective_now = _as_utc(now) if now is not None else datetime.now(UTC)
    is_cancelled = cancelled_at is not None
    is_enabled = is_configured and not is_cancelled
    state: AutoDeletePolicyState
    if not is_configured:
        state = "disabled"
    elif is_cancelled:
        state = "canceled"
    elif postponed_until is not None and effective_now < eligible_at:
        state = "postponed"
    elif pressure_only:
        policy = (
            storage_pressure_settings.storage_pressure_policy
            if storage_pressure_settings
            else None
        )
        state = (
            "waiting_for_disk_pressure"
            if policy and policy.get("enabled") is True
            else "disk_pressure_paused"
        )
    elif effective_now >= eligible_at:
        state = "eligible"
    else:
        state = "scheduled"
    return AutoDeletePolicy(
        is_configured=is_configured,
        is_enabled=is_enabled,
        delay_days=delay_days,
        eligible_at=eligible_at,
        is_eligible=is_enabled and not pressure_only and effective_now >= eligible_at,
        state=state,
    )
