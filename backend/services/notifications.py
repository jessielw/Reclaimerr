from __future__ import annotations

from collections import defaultdict
from collections.abc import AsyncIterator, Collection, Iterable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

import apprise
from apprise.plugins.custom_json import NotifyJSON
from apprise.plugins.discord import NotifyDiscord
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from tenacity import (
    RetryError,
    before_sleep_log,
    retry,
    retry_if_exception_type,
    retry_if_result,
    stop_after_attempt,
    wait_exponential,
)

from backend.core.logger import LOG
from backend.core.rule_engine import (
    FIELD_LABELS,
    OPERATOR_LABELS,
    VALUELESS_OPERATORS,
    format_rule_value,
)
from backend.database import async_db
from backend.database.models import (
    Episode,
    GeneralSettings,
    Movie,
    MovieVersion,
    NotificationSetting,
    ReclaimCandidate,
    Season,
    Series,
    User,
)
from backend.enums import (
    LogLevel,
    MediaType,
    NotificationChannel,
    NotificationType,
    UserRole,
)
from backend.models.lifecycle_events import CandidateFileEvent
from backend.models.settings import normalize_notification_preferences
from backend.services import email_templates
from backend.services.admin_notices import create_event_notice
from backend.services.notification_destinations import (
    destination_approval_for_user,
    email_recipient_for,
    is_deliverable,
    single_notification_plugin,
)
from backend.services.reclaim_stats import load_reclaim_totals
from backend.services.smtp import SmtpConfig, build_mailto_url, load_smtp_config

__all__ = [
    "batch_cleanup_removal_notifications",
    "build_cleanup_notification_context",
    "test_system_email",
    "notify_task_failure",
    "notify_update_available",
    "notify_user",
    "notify_users",
    "notify_all_users",
    "notify_admins",
    "media_event_context",
    "record_cleanup_file_removal",
    "request_scope_label",
]

_DEFAULT_BODY_FORMAT = apprise.NotifyFormat.MARKDOWN

# Extra field added to the payload of `json://` destinations.
EVENT_PAYLOAD_KEY = "reclaimerr"

# Separates facts on a single line, e.g. "The Matrix (1999) · Season 2 · 8.4 GB".
_SEPARATOR = " · "

# Bodies stay under the tightest transport limit (Discord embeds cap at 4096)
# so a long candidate list arrives as one message instead of several fragments.
_MAX_BODY_CHARS = 3500
_MAX_ERROR_CHARS = 1500
_MAX_TITLE_SUBJECT_CHARS = 80
_MAX_REASON_TOKENS = 3

# Without an asset Apprise brands every message as itself: Discord embeds carry
# an "Apprise" author line and email falls back to "Apprise" as the from name.
# The severity icon mask is left alone so transports keep their per-type icons.
_LOGO_URL = "https://raw.githubusercontent.com/jessielw/Reclaimerr/refs/heads/main/public/logo.png"
_APPRISE_ASSET = apprise.AppriseAsset(
    app_id="Reclaimerr",
    app_desc="Reclaimerr",
    app_url="https://github.com/jessielw/Reclaimerr",
    image_url_logo=_LOGO_URL,
)

# Apprise maps the notify type onto each transport's own severity styling,
# which is what colours a Discord embed or picks an ntfy/Gotify priority.
_NOTIFY_TYPES: dict[NotificationType, apprise.NotifyType] = {
    NotificationType.NEW_CLEANUP_CANDIDATES: apprise.NotifyType.INFO,
    NotificationType.CLEANUP_FILES_REMOVED: apprise.NotifyType.SUCCESS,
    NotificationType.REQUEST_APPROVED: apprise.NotifyType.SUCCESS,
    NotificationType.REQUEST_DECLINED: apprise.NotifyType.WARNING,
    NotificationType.ADMIN_MESSAGE: apprise.NotifyType.WARNING,
    NotificationType.TASK_FAILURE: apprise.NotifyType.FAILURE,
    NotificationType.ADMIN_NEW_DELETE_REQUEST: apprise.NotifyType.INFO,
    NotificationType.ADMIN_NEW_PROTECTION_REQUEST: apprise.NotifyType.INFO,
    NotificationType.ADMIN_REQUEST_CANCELLED: apprise.NotifyType.WARNING,
    NotificationType.ADMIN_DELETE_EXECUTION_FAILED: apprise.NotifyType.FAILURE,
    NotificationType.DELETE_REQUEST_EXECUTION_SUCCEEDED: apprise.NotifyType.SUCCESS,
    NotificationType.DELETE_REQUEST_EXECUTION_FAILED: apprise.NotifyType.FAILURE,
    NotificationType.REQUESTER_LEAVING_SOON: apprise.NotifyType.WARNING,
    NotificationType.UPDATE_AVAILABLE: apprise.NotifyType.INFO,
}

# Frontend uses hash routing, so deep links are "<application_url>/#<route>".
# Admin notices render in the sidebar rather than on their own page, so the
# notice-backed types point at the app root instead.
_NOTIFICATION_LINKS: dict[NotificationType, tuple[str, str]] = {
    NotificationType.NEW_CLEANUP_CANDIDATES: ("/candidates", "View cleanup candidates"),
    NotificationType.CLEANUP_FILES_REMOVED: ("/history", "View reclaim history"),
    NotificationType.REQUEST_APPROVED: ("/requests", "View your requests"),
    NotificationType.REQUEST_DECLINED: ("/requests", "View your requests"),
    NotificationType.ADMIN_NEW_DELETE_REQUEST: ("/requests", "View requests"),
    NotificationType.ADMIN_NEW_PROTECTION_REQUEST: ("/requests", "View requests"),
    NotificationType.ADMIN_REQUEST_CANCELLED: ("/requests", "View requests"),
    NotificationType.ADMIN_DELETE_EXECUTION_FAILED: ("/requests", "View requests"),
    NotificationType.DELETE_REQUEST_EXECUTION_SUCCEEDED: ("/requests", "View requests"),
    NotificationType.DELETE_REQUEST_EXECUTION_FAILED: ("/requests", "View requests"),
    NotificationType.REQUESTER_LEAVING_SOON: ("/candidates", "Request protection"),
    NotificationType.ADMIN_MESSAGE: ("/", "Open Reclaimerr"),
    NotificationType.TASK_FAILURE: ("/", "Open Reclaimerr"),
}


async def _get_application_url(session: AsyncSession) -> str | None:
    """Return the configured public application URL, or None when unset."""
    result = await session.execute(select(GeneralSettings.application_url))
    application_url = result.scalars().first()
    if not application_url:
        return None
    return application_url.strip().rstrip("/") or None


def _notification_link(
    notification_type: NotificationType,
    application_url: str | None,
) -> str | None:
    """Build a markdown deep link for a notification type.

    Returns None when no public application URL is configured; every transport
    Apprise supports renders markdown links natively, so no HTML is needed.
    """
    url = _notification_url(notification_type, application_url)
    target = _NOTIFICATION_LINKS.get(notification_type)
    if not url or not target:
        return None
    return f"[{target[1]}]({url})"


def _notification_url(
    notification_type: NotificationType,
    application_url: str | None,
) -> str | None:
    """Plain deep link URL for a notification type, or None without an app URL."""
    base = (application_url or "").strip().rstrip("/")
    if not base:
        return None
    target = _NOTIFICATION_LINKS.get(notification_type)
    if not target:
        return None
    return f"{base}/#{target[0]}"


def _genre_names(genres: Any) -> list[str]:
    """Genre names from the stored list, which holds names or {id, name} objects."""
    names: list[str] = []
    for genre in genres or []:
        name = genre.get("name") if isinstance(genre, dict) else genre
        if name:
            names.append(str(name))
    return names


def media_event_context(media: Movie | Series | None) -> dict[str, Any]:
    """Machine-readable media fields for a notification context.

    These are not shown in the text body. They only reach destinations that
    can use structured data (see `build_event_payload`). `media_size_bytes`
    is the size of the whole title, not of a single season or episode.
    """
    if media is None:
        return {}
    return {
        "poster_path": media.poster_url,
        "media_size_bytes": media.size,
        "tmdb_id": media.tmdb_id,
        "imdb_id": media.imdb_id,
        "genres": _genre_names(media.genres),
        "overview": media.overview,
    }


def _json_safe(value: Any) -> Any:
    """Reduce a context value to plain JSON types."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(v) for v in value]
    enum_value = getattr(value, "value", None)
    if enum_value is not None:
        return _json_safe(enum_value)
    return str(value)


def build_event_payload(
    *,
    notification_type: NotificationType,
    context: dict[str, Any] | None,
    application_url: str | None,
    recipient: User | None,
) -> dict[str, Any]:
    """Structured version of a notification, sent to `json://` destinations.

    Apprise's JSON plugin only carries a title and a text message. This is added
    next to them under `reclaimerr`, so a receiver does not have to parse the
    text. The shape is additive: existing receivers keep working untouched.
    """
    return {
        "version": 1,
        "event": notification_type.value,
        "url": _notification_url(notification_type, application_url),
        "recipient": (
            {
                "username": recipient.username,
                "display_name": recipient.display_name,
                "email": recipient.email,
            }
            if recipient is not None
            else None
        ),
        "context": _json_safe(context or {}),
    }


def request_scope_label(
    target_scope: str | None,
    season_number: int | None = None,
    episode_number: int | None = None,
    episode_name: str | None = None,
) -> str:
    """Return a readable media scope for request notifications."""
    if episode_number is not None:
        label = f"S{season_number or 0:02d}E{episode_number:02d}"
        return f"{label} - {episode_name}" if episode_name else label
    if season_number is not None:
        return f"Season {season_number}"
    return (target_scope or "media").replace("_", " ").title()


def _plural(count: int, singular: str, plural: str | None = None) -> str:
    """Return the singular or plural noun for a count."""
    return singular if count == 1 else (plural or f"{singular}s")


def _humanize(value: Any) -> str:
    """Turn an enum-ish value such as "movie_version" into "Movie version"."""
    text = str(value or "").strip().replace("_", " ")
    return text[:1].upper() + text[1:] if text else ""


def _format_bytes(value: int | None) -> str:
    """Format a byte value into a readable string."""
    if not value or value <= 0:
        return "0 B"
    units = ("B", "KB", "MB", "GB", "TB")
    size = float(value)
    idx = 0
    while size >= 1024 and idx < len(units) - 1:
        size /= 1024
        idx += 1
    return f"{size:.1f} {units[idx]}" if idx > 0 else f"{int(size)} {units[idx]}"


def _code(value: str) -> str:
    """Wrap a value in an inline code span.

    File names carry underscores and asterisks that markdown would otherwise
    swallow as emphasis, so anything verbatim goes inside a span.
    """
    text = value.replace("`", "'")
    return f"`{text}`"


def _code_block(value: str, *, max_chars: int = _MAX_ERROR_CHARS) -> list[str]:
    """Render an error blob as a fenced block so markdown leaves it alone."""
    text = value.strip().replace("```", "'''")
    if len(text) > max_chars:
        text = f"{text[:max_chars].rstrip()}\n[truncated]"
    return ["```", text, "```"]


def _field_lines(fields: Iterable[tuple[str, Any]]) -> list[str]:
    """Render label/value pairs as a markdown list, skipping empty values.

    Only the label is emphasized; values stay verbatim so titles and paths
    containing markdown punctuation cannot break the rest of the body.
    """
    lines: list[str] = []
    for label, value in fields:
        text = str(value).strip() if value is not None else ""
        if text:
            lines.append(f"- **{label}:** {text}")
    return lines


def _media_label(title: Any, year: Any = None) -> str:
    """Return "Title (Year)" when a year is known, otherwise just the title."""
    text = str(title or "").strip()
    if not text:
        return ""
    return f"{text} ({year})" if isinstance(year, int) else text


def _request_label(request_id: Any, request_type: Any) -> str:
    """Combine the request id and kind into a single readable field value."""
    parts: list[str] = []
    if request_id is not None and str(request_id).strip():
        parts.append(f"#{request_id}")
    kind = str(request_type or "").strip()
    if kind:
        parts.append(kind)
    return _SEPARATOR.join(parts)


def _body(lead: str, fields: list[str], error: Any = None) -> str:
    """Assemble a lead sentence, a field list, and an optional error block."""
    blocks: list[str] = []
    if lead:
        blocks.append(lead)
    if fields:
        blocks.append("\n".join(fields))
    error_text = str(error).strip() if error is not None else ""
    if error_text:
        blocks.append("\n".join(["**Error**", *_code_block(error_text)]))
    return "\n\n".join(blocks)


def _truncate_body(body: str, *, max_chars: int = _MAX_BODY_CHARS) -> str:
    """Trim an over-long body on a line boundary so transports do not split it."""
    if len(body) <= max_chars:
        return body
    kept = body[:max_chars]
    cut = kept.rfind("\n")
    if cut > max_chars // 2:
        kept = kept[:cut]
    return f"{kept.rstrip()}\n\n[message truncated]"


def _notify_type_for(notification_type: NotificationType) -> apprise.NotifyType:
    """Return the Apprise severity, which drives colour on rich transports."""
    return _NOTIFY_TYPES.get(notification_type, apprise.NotifyType.INFO)


def _compose_title(
    notification_type: NotificationType,
    fallback_title: str,
    context: dict[str, Any],
) -> str:
    """Append the notification's subject to the title.

    Push transports show the title alone on a lock screen, so naming the media
    or task there is what makes an alert readable without opening it.
    """
    title = fallback_title.strip() or "Reclaimerr"
    if notification_type is NotificationType.NEW_CLEANUP_CANDIDATES:
        return title
    if notification_type is NotificationType.TASK_FAILURE:
        subject = str(context.get("task_name") or "").strip()
    elif notification_type is NotificationType.UPDATE_AVAILABLE:
        latest = str(context.get("latest_version") or "").strip()
        subject = f"v{latest}" if latest else ""
    else:
        subject = str(context.get("media_title") or "").strip()
    if not subject or subject.lower() in title.lower():
        return title
    if len(subject) > _MAX_TITLE_SUBJECT_CHARS:
        subject = f"{subject[: _MAX_TITLE_SUBJECT_CHARS - 1].rstrip()}…"
    return f"{title}: {subject}"


# Conditions that only scope a rule to part of the library. They say where a
# rule looks, not why a title matched, and their values are opaque server ids.
_SCOPE_ONLY_REASON_FIELDS = frozenset({"library.id"})


def _notification_reasons(reason_data: Any) -> list[dict[str, Any]]:
    """Turn stored candidate reasons into what a notification can show.

    Each reason keeps its rule name plus two renderings of its conditions:
    "full" with the measured value, as the candidates page shows it, and
    "short" without it, so episodes matched by the same rule collapse into one
    line. Library scoping conditions are dropped; see _SCOPE_ONLY_REASON_FIELDS.
    """
    reasons: list[dict[str, Any]] = []
    for part in reason_data if isinstance(reason_data, list) else []:
        if not isinstance(part, dict):
            continue
        full: list[str] = []
        short: list[str] = []
        for condition in part.get("conditions") or []:
            if not isinstance(condition, dict):
                continue
            field = str(condition.get("field") or "")
            if field in _SCOPE_ONLY_REASON_FIELDS:
                continue
            operator = str(condition.get("operator") or "")
            label = str(condition.get("field_label") or FIELD_LABELS.get(field, field))
            op = str(
                condition.get("operator_label")
                or OPERATOR_LABELS.get(operator, operator)
            )
            display = str(condition.get("display") or "").strip()
            if operator in VALUELESS_OPERATORS:
                brief = f"{label} {op}".strip()
            else:
                expected = condition.get("expected")
                values = expected if isinstance(expected, list) else [expected]
                rendered = ", ".join(
                    format_rule_value(field, value)
                    for value in values
                    if value is not None
                )
                brief = f"{label} {op} {rendered}".strip()
            if brief:
                short.append(brief)
                full.append(display or brief)
        rule = str(part.get("rule_name") or "").strip()
        if full or rule:
            reasons.append({"rule": rule, "full": full, "short": short})
    return reasons


def _episode_codes(pairs: Iterable[tuple[int, int]]) -> str:
    """Compress season/episode pairs into codes such as "S01E05-E07, S02E01"."""
    by_season: dict[int, list[int]] = defaultdict(list)
    for season_number, episode_number in sorted(set(pairs)):
        by_season[season_number].append(episode_number)
    codes: list[str] = []
    for season_number, episodes in by_season.items():
        start = prev = episodes[0]
        runs: list[tuple[int, int]] = []
        for episode_number in episodes[1:]:
            if episode_number == prev + 1:
                prev = episode_number
                continue
            runs.append((start, prev))
            start = prev = episode_number
        runs.append((start, prev))
        for first, last in runs:
            code = f"S{season_number:02d}E{first:02d}"
            codes.append(code if first == last else f"{code}-E{last:02d}")
    return ", ".join(codes)


def _candidate_group_scope(items: list[dict[str, Any]]) -> str:
    """Describe which part of a title the grouped candidates cover."""
    media_type = str(items[0].get("media_type") or "").lower()
    if media_type == "series":
        if any(
            item.get("season_number") is None and item.get("episode_number") is None
            for item in items
        ):
            return "Entire series"
        episodes = [
            (item["season_number"], item["episode_number"])
            for item in items
            if isinstance(item.get("season_number"), int)
            and isinstance(item.get("episode_number"), int)
        ]
        seasons = sorted(
            {
                item["season_number"]
                for item in items
                if isinstance(item.get("season_number"), int)
                and not isinstance(item.get("episode_number"), int)
            }
        )
        parts: list[str] = []
        if seasons:
            parts.append(
                f"Season {seasons[0]}"
                if len(seasons) == 1 and not episodes
                else ", ".join(f"S{number:02d}" for number in seasons)
            )
        if episodes:
            parts.append(_episode_codes(episodes))
        return ", ".join(parts)
    if len(items) > 1:
        return f"{len(items)} versions"
    return ""


def _candidate_reason_lines(items: list[dict[str, Any]]) -> list[str]:
    """Return the distinct reasons behind a group of candidates.

    A lone candidate keeps its measured values ("Days since watched > 7 (8)").
    A group drops them, since every episode carries a slightly different number
    and listing each would repeat the same rule once per episode.
    """
    key = "full" if len(items) == 1 else "short"
    seen: list[str] = []
    for item in items:
        reasons = item.get("reasons")
        if isinstance(reasons, list) and reasons:
            texts = []
            for reason in reasons:
                if not isinstance(reason, dict):
                    continue
                conditions = [c for c in reason.get(key) or [] if c]
                rule = str(reason.get("rule") or "").strip()
                if conditions:
                    texts.append(", ".join(conditions))
                elif rule:
                    texts.append(rule)
        else:
            # contexts built before structured reasons existed
            tokens = item.get("reason_tokens")
            texts = [str(t).strip() for t in tokens or [] if str(t).strip()]
        for text in texts[:_MAX_REASON_TOKENS]:
            if text not in seen:
                seen.append(text)
    return seen[:_MAX_REASON_TOKENS]


def _group_cleanup_candidates(
    candidates: list[dict[str, Any]],
) -> list[tuple[str, list[dict[str, Any]]]]:
    """Group candidates by title so one show reads as one line, biggest first."""
    groups: dict[tuple[str, Any], list[dict[str, Any]]] = {}
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        key = (
            str(candidate.get("media_type") or "").lower(),
            candidate["media_id"]
            if candidate.get("media_id") is not None
            # Older contexts did not carry the database identity.
            else (
                str(candidate.get("media_title") or "Unknown"),
                candidate.get("media_year"),
            ),
        )
        groups.setdefault(key, []).append(candidate)
    ordered = sorted(
        groups.items(),
        key=lambda entry: (
            -sum(int(item.get("estimated_space_bytes") or 0) for item in entry[1])
        ),
    )
    return [(key[0], items) for key, items in ordered]


def _format_cleanup_group(
    items: list[dict[str, Any]], *, include_reasons: bool
) -> list[str]:
    """Render one title as a bullet, with its reasons as sub-bullets."""
    first = items[0]
    parts = [
        f"**{_media_label(first.get('media_title') or 'Unknown', first.get('media_year'))}**"
    ]
    scope = _candidate_group_scope(items)
    if scope:
        parts.append(scope)
    parts.append(
        _format_bytes(
            sum(int(item.get("estimated_space_bytes") or 0) for item in items)
        )
    )
    lines = [f"- {_SEPARATOR.join(parts)}"]
    if include_reasons:
        if len(items) == 1:
            file_name = str(first.get("version_file_name") or "").strip()
            if file_name:
                lines.append(f"  - {_code(file_name)}")
        lines.extend(f"  - _{reason}_" for reason in _candidate_reason_lines(items))
    return lines


def _cleanup_candidate_lines(
    groups: list[tuple[str, list[dict[str, Any]]]], *, include_reasons: bool
) -> list[str]:
    """Render grouped titles, with Movies/Series headings when both appear."""
    sections: dict[str, list[list[dict[str, Any]]]] = {
        "Movies": [],
        "Series": [],
        "Other": [],
    }
    for media_type, items in groups:
        label = (
            "Movies"
            if media_type == "movie"
            else "Series"
            if media_type == "series"
            else "Other"
        )
        sections[label].append(items)

    populated = [(label, entries) for label, entries in sections.items() if entries]
    # a lone section needs no heading; the bullets already read as one list
    show_headings = len(populated) > 1

    lines: list[str] = []
    for label, entries in populated:
        if show_headings:
            if lines:
                lines.append("")
            lines.append(f"**{label}**")
        for items in entries:
            lines.extend(_format_cleanup_group(items, include_reasons=include_reasons))
    return lines


def _compose_notification(
    *,
    notification_type: NotificationType,
    setting: NotificationSetting,
    fallback_title: str,
    fallback_message: str,
    context: dict[str, Any] | None = None,
    application_url: str | None = None,
) -> tuple[str, str, apprise.NotifyFormat]:
    """Compose a notification and append a deep link back into the app."""
    title, message, body_format = _compose_body(
        notification_type=notification_type,
        setting=setting,
        fallback_title=fallback_title,
        fallback_message=fallback_message,
        context=context,
    )
    message = _truncate_body(message)
    link = _notification_link(notification_type, application_url)
    if link:
        message = f"{message}\n\n{link}"
    return title, message, body_format


def _compose_body(
    *,
    notification_type: NotificationType,
    setting: NotificationSetting,
    fallback_title: str,
    fallback_message: str,
    context: dict[str, Any] | None = None,
) -> tuple[str, str, apprise.NotifyFormat]:
    """Compose the title and markdown body for a notification.

    Every body follows the same shape: a lead sentence, an optional list of
    labelled fields, then any error output inside a fenced block.
    """
    preferences = normalize_notification_preferences(setting.preferences)
    context = context or {}
    pref = preferences.get(notification_type.value, {})
    detail = str(pref.get("detail") or "").lower()
    title = _compose_title(notification_type, fallback_title, context)
    lead = fallback_message.strip()

    if notification_type is NotificationType.NEW_CLEANUP_CANDIDATES:
        count = int(context.get("created_count") or 0)
        total_bytes = int(context.get("total_reclaimable_bytes") or 0)
        candidates = context.get("candidates")
        candidates = candidates if isinstance(candidates, list) else []
        noun = _plural(count, "cleanup candidate")
        if detail == "count_only":
            return title, f"**{count}** new {noun}.", _DEFAULT_BODY_FORMAT

        max_items = int(pref.get("max_items") or 5)
        max_items = min(max(max_items, 1), 20)
        # max_items counts titles: ten new episodes of one show are one entry
        groups = _group_cleanup_candidates(candidates)
        shown = groups[:max_items]
        extra = max(0, len(groups) - len(shown))
        lines = [
            f"**{count}** new {noun}{_SEPARATOR}"
            f"**{_format_bytes(total_bytes)}** reclaimable"
        ]
        if shown:
            lines.append("")
            lines.extend(
                _cleanup_candidate_lines(
                    shown, include_reasons=detail == "top_n_with_reasons"
                )
            )
            if extra > 0:
                lines.append("")
                lines.append(f"_and {extra} more {_plural(extra, 'title')}_")
        return title, "\n".join(lines), _DEFAULT_BODY_FORMAT

    if detail == "compact":
        return title, lead, _DEFAULT_BODY_FORMAT

    if notification_type is NotificationType.CLEANUP_FILES_REMOVED:
        grouped = defaultdict(list)
        for removal in context.get("removals", []):
            grouped[
                (
                    removal["media_type"],
                    removal["tmdb_id"] or removal["title"],
                    removal["scope"],
                )
            ].append(removal)

        lines = []
        for group in grouped.values():
            first = group[0]
            parts = [f"**{first['title']}**"]
            if first["scope"]:
                parts.append(first["scope"])
            sizes = [
                r["reclaimed_bytes"] for r in group if r["reclaimed_bytes"] is not None
            ]
            if sizes:
                size_label = f"**{_format_bytes(sum(sizes))}**"
                if len(sizes) < len(group):
                    size_label += " (known sizes)"
                parts.append(size_label)
            else:
                parts.append("Size unavailable")
            file_names = dict.fromkeys(r["file_name"] for r in group if r["file_name"])
            if file_names:
                parts.append(", ".join(_code(name) for name in file_names))
            lines.append("- " + _SEPARATOR.join(parts))
        body = "\n\n".join((lead, "\n".join(lines))) if lines else lead
        return title, body, _DEFAULT_BODY_FORMAT

    if notification_type in {
        NotificationType.REQUEST_APPROVED,
        NotificationType.REQUEST_DECLINED,
        NotificationType.ADMIN_NEW_DELETE_REQUEST,
        NotificationType.ADMIN_NEW_PROTECTION_REQUEST,
        NotificationType.ADMIN_REQUEST_CANCELLED,
        NotificationType.ADMIN_DELETE_EXECUTION_FAILED,
        NotificationType.DELETE_REQUEST_EXECUTION_SUCCEEDED,
        NotificationType.DELETE_REQUEST_EXECUTION_FAILED,
    }:
        fields = _field_lines(
            (
                (
                    "Media",
                    _media_label(context.get("media_title"), context.get("media_year")),
                ),
                ("Type", _humanize(context.get("media_type"))),
                ("Scope", context.get("scope")),
                (
                    "Requested for" if context.get("submitted_by") else "Requested by",
                    context.get("actor"),
                ),
                ("Submitted by", context.get("submitted_by")),
                (
                    "Request",
                    _request_label(
                        context.get("request_id"), context.get("request_type")
                    ),
                ),
                ("Reason", context.get("reason")),
                ("Admin notes", context.get("admin_notes")),
            )
        )
        return title, _body(lead, fields, context.get("error")), _DEFAULT_BODY_FORMAT

    if notification_type is NotificationType.REQUESTER_LEAVING_SOON:
        titles = context.get("titles")
        titles = (
            [t for t in titles if isinstance(t, dict)]
            if isinstance(titles, list)
            else []
        )
        if len(titles) < 2:
            return title, lead, _DEFAULT_BODY_FORMAT
        lines = [lead, ""]
        lines.extend(
            f"- **{t.get('label')}**{_SEPARATOR}{t.get('when')}" for t in titles
        )
        return title, "\n".join(lines), _DEFAULT_BODY_FORMAT

    if notification_type is NotificationType.ADMIN_MESSAGE:
        fields = _field_lines(
            (
                ("By", context.get("actor")),
                (
                    "Media",
                    _media_label(context.get("media_title"), context.get("media_year")),
                ),
                ("Reason", context.get("reason")),
            )
        )
        return title, _body(lead, fields, context.get("error")), _DEFAULT_BODY_FORMAT

    if notification_type is NotificationType.TASK_FAILURE:
        # the title already names the task, so only the error adds anything
        error = str(context.get("error_message") or "").strip()
        if error:
            return title, _body(lead, [], error), _DEFAULT_BODY_FORMAT

    if notification_type is NotificationType.UPDATE_AVAILABLE:
        # the release page is the only link worth following here, so it goes in
        # the body rather than the generic app deep link appended by the caller
        release_url = str(context.get("release_url") or "").strip()
        fields = _field_lines(
            (
                ("Installed", context.get("current_version")),
                ("Latest", context.get("latest_version")),
                (
                    "Release notes",
                    f"[View on GitHub]({release_url})" if release_url else "",
                ),
            )
        )
        return title, _body(lead, fields), _DEFAULT_BODY_FORMAT

    return title, lead, _DEFAULT_BODY_FORMAT


async def build_cleanup_notification_context(
    candidate_ids: Collection[int],
) -> dict[str, Any]:
    """Build a notification from the candidate rows inserted by the scan."""
    if not candidate_ids:
        return {"created_count": 0, "total_reclaimable_bytes": 0, "candidates": []}

    async with async_db() as session:
        rows = (
            await session.execute(
                select(
                    ReclaimCandidate.id,
                    ReclaimCandidate.media_type,
                    ReclaimCandidate.movie_id,
                    ReclaimCandidate.movie_version_id,
                    ReclaimCandidate.series_id,
                    ReclaimCandidate.season_id,
                    ReclaimCandidate.episode_id,
                    ReclaimCandidate.estimated_space_bytes,
                    ReclaimCandidate.reason_data,
                )
                .where(ReclaimCandidate.id.in_(candidate_ids))
                .order_by(
                    desc(ReclaimCandidate.estimated_space_bytes), ReclaimCandidate.id
                )
            )
        ).all()
        movie_ids = {r.movie_id for r in rows if r.movie_id is not None}
        series_ids = {r.series_id for r in rows if r.series_id is not None}
        movie_version_ids = {
            r.movie_version_id for r in rows if r.movie_version_id is not None
        }
        season_ids = {r.season_id for r in rows if r.season_id is not None}
        episode_ids = {r.episode_id for r in rows if r.episode_id is not None}

        movies = {
            m.id: m
            for m in (
                (await session.execute(select(Movie).where(Movie.id.in_(movie_ids))))
                .scalars()
                .all()
                if movie_ids
                else []
            )
        }
        series = {
            s.id: s
            for s in (
                (await session.execute(select(Series).where(Series.id.in_(series_ids))))
                .scalars()
                .all()
                if series_ids
                else []
            )
        }
        versions = {
            v.id: v
            for v in (
                (
                    await session.execute(
                        select(MovieVersion).where(
                            MovieVersion.id.in_(movie_version_ids)
                        )
                    )
                )
                .scalars()
                .all()
                if movie_version_ids
                else []
            )
        }
        seasons = {
            s.id: s
            for s in (
                (await session.execute(select(Season).where(Season.id.in_(season_ids))))
                .scalars()
                .all()
                if season_ids
                else []
            )
        }

        episodes = {
            e.id: e
            for e in (
                (
                    await session.execute(
                        select(Episode).where(Episode.id.in_(episode_ids))
                    )
                )
                .scalars()
                .all()
                if episode_ids
                else []
            )
        }

        candidates: list[dict[str, Any]] = []
        total_reclaimable_bytes = 0
        for row in rows:
            season = None
            episode = None
            if row.media_type.value == "movie":
                m = movies.get(row.movie_id)
                v = versions.get(row.movie_version_id)
                media_title = m.title if m else "Unknown"
                media_year = m.year if m else None
                poster_path = email_templates._poster_url(m.poster_url) if m else ""
                version_file_name = v.file_name if v else None
            else:
                s = series.get(row.series_id)
                season = seasons.get(row.season_id)
                episode = episodes.get(row.episode_id)
                media_title = s.title if s else "Unknown"
                media_year = s.year if s else None
                poster_path = email_templates._poster_url(s.poster_url) if s else ""
                version_file_name = None

            size = int(row.estimated_space_bytes or 0)
            total_reclaimable_bytes += size
            reason_tokens: list[str] = []
            reason_data = row.reason_data if isinstance(row.reason_data, list) else []
            for part in reason_data:
                if isinstance(part, dict):
                    text = str(part.get("text") or "").strip()
                    if text:
                        reason_tokens.append(text)

            candidates.append(
                {
                    "media_type": row.media_type.value,
                    "media_id": row.movie_id
                    if row.media_type.value == "movie"
                    else row.series_id,
                    "media_title": media_title,
                    "media_year": media_year,
                    "poster_path": poster_path or None,
                    "season_number": season.season_number
                    if row.media_type.value == "series" and season
                    else None,
                    "episode_number": episode.episode_number
                    if row.media_type.value == "series" and episode
                    else None,
                    "version_file_name": version_file_name,
                    "estimated_space_bytes": size,
                    "reason_tokens": reason_tokens,
                    "reasons": _notification_reasons(reason_data),
                }
            )

        return {
            "created_count": len(candidates),
            "total_reclaimable_bytes": total_reclaimable_bytes,
            "candidates": candidates,
        }


_cleanup_removals: ContextVar[list[tuple[CandidateFileEvent, int | None]] | None] = (
    ContextVar("cleanup_removals", default=None)
)


def record_cleanup_file_removal(
    event: CandidateFileEvent, *, reclaimed_bytes: int | None = None
) -> None:
    """Record a committed removal for the current batch notification."""
    removals = _cleanup_removals.get()
    if removals is not None and event.action in {"deleted", "unmonitored"}:
        removals.append((event, reclaimed_bytes))


@asynccontextmanager
async def batch_cleanup_removal_notifications() -> AsyncIterator[None]:
    """Send one notification for the successful removals in a batch."""
    if _cleanup_removals.get() is not None:
        yield
        return

    removals: list[tuple[CandidateFileEvent, int | None]] = []
    token = _cleanup_removals.set(removals)
    try:
        yield
    finally:
        _cleanup_removals.reset(token)
        if removals:
            try:
                await _notify_cleanup_removals(removals)
            except Exception as exc:
                LOG.error(f"Failed to send cleanup removal notification: {exc}")


async def _notify_cleanup_removals(
    events: list[tuple[CandidateFileEvent, int | None]],
) -> None:
    removals = {}
    for event, reclaimed_bytes in events:
        path = (event.path or event.local_path or "").replace("\\", "/")
        is_file = (
            event.media_type == MediaType.MOVIE or event.episode_number is not None
        )
        title = event.title or "Unknown title"
        scope = (
            request_scope_label(None, event.season_number, event.episode_number)
            if event.season_number is not None or event.episode_number is not None
            else None
        )
        key = (
            event.media_type,
            event.tmdb_id or event.candidate_id,
            title,
            scope,
            (path or event.movie_version_id)
            if is_file
            else (event.candidate_id, event.service_config_id),
        )
        if key in removals and removals[key]["reclaimed_bytes"] is not None:
            continue
        removals[key] = {
            "title": title,
            "media_type": event.media_type.value,
            "tmdb_id": event.tmdb_id,
            "scope": scope,
            "file_name": path.rsplit("/", 1)[-1] if is_file and path else None,
            "reclaimed_bytes": reclaimed_bytes,
        }

    count = len(removals)
    sizes = [
        removal["reclaimed_bytes"]
        for removal in removals.values()
        if removal["reclaimed_bytes"] is not None
    ]
    total = sum(sizes) if sizes else None
    message = f"Removed **{count}** {_plural(count, 'media item')}"
    if total is not None:
        message += f"{_SEPARATOR}**{_format_bytes(total)}** estimated reclaimed"
        if len(sizes) < count:
            message += " (known sizes)"
    else:
        message += f"{_SEPARATOR}reclaimed space unavailable"

    await notify_all_users(
        notification_type=NotificationType.CLEANUP_FILES_REMOVED,
        title="Cleanup Files Removed",
        message=message,
        context={
            "removed_count": count,
            "total_reclaimed_bytes": total,
            "removals": list(removals.values()),
        },
    )


# Apprise sends Telegram legacy Markdown, which has no list syntax, so a "- "
# bullet arrives as a literal hyphen. Swapping in bullet glyphs keeps the
# structure readable there; every other transport gets proper markdown lists.
_TELEGRAM_SCHEMES = ("tgram://", "telegram://")


def _is_telegram_url(url: str) -> bool:
    return url.strip().lower().startswith(_TELEGRAM_SCHEMES)


def _telegram_bullets(body: str) -> str:
    """Replace markdown list markers with bullet glyphs outside code fences."""
    out: list[str] = []
    in_fence = False
    for line in body.split("\n"):
        if line.startswith("```"):
            in_fence = not in_fence
        elif not in_fence:
            if line.startswith("- "):
                line = f"• {line[2:]}"
            elif line.startswith("  - "):
                line = f"    ◦ {line[4:]}"
        out.append(line)
    return "\n".join(out)


def _destination_key(url: str) -> tuple[str, ...]:
    """Identity of a destination, used to send each event once per target."""
    url = url.strip()
    if url.lower().startswith(("discord://", "https://discord", "http://discord")):
        plugin = single_notification_plugin(url)
        if isinstance(plugin, NotifyDiscord):
            return (*plugin.url_identifier, plugin.thread_id or "")
    return (url.rstrip("/"),)


@retry(
    stop=stop_after_attempt(4),
    wait=wait_exponential(multiplier=1, min=1, max=10),
    retry=(retry_if_exception_type(Exception) | retry_if_result(lambda x: x is False)),
    before_sleep=before_sleep_log(LOG.logger, LogLevel.WARNING.value),
    reraise=False,  # don't raise after retries exhausted, return False
)
async def send_notification(
    url: str,
    title: str,
    message: str,
    body_format: apprise.NotifyFormat = _DEFAULT_BODY_FORMAT,
    notify_type: apprise.NotifyType = apprise.NotifyType.INFO,
    *,
    log_label: str,
    follow_redirects: bool = True,
    event: dict[str, Any] | None = None,
) -> bool:
    """Send a single notification to a specific URL with automatic retry logic.

    `event` is a structured payload (see `build_event_payload`). Only Apprise's
    `json://` / `jsons://` destinations use it, as an extra `reclaimerr` field.

    Non-admin destinations pass `follow_redirects=False`: Apprise follows HTTP
    redirects by default, which would let an approved public host bounce the
    request to an internal address.

    `log_label` must name the destination without its delivery URL, which can
    contain SMTP passwords or notification service tokens.
    """
    ap = apprise.Apprise(asset=_APPRISE_ASSET)
    ap.add(url)
    if not follow_redirects or event is not None:
        for plugin in ap:
            if not follow_redirects:
                plugin.redirects = False
            if event is not None and isinstance(plugin, NotifyJSON):
                plugin.payload_extras[EVENT_PAYLOAD_KEY] = event
    label = log_label or "notification destination"
    if body_format == apprise.NotifyFormat.MARKDOWN and _is_telegram_url(url):
        message = _telegram_bullets(message)

    try:
        result = await ap.async_notify(
            body=message,
            title=title,
            body_format=body_format,
            notify_type=notify_type,
        )
        if not result:
            LOG.warning(f"Apprise returned False for notification to {label}")
        return bool(result)
    except Exception as e:
        LOG.error(f"Failed to send notification to {label}: {e}")
        raise


def _follows_redirects(owner: User | None) -> bool:
    """Only admins' destinations may follow HTTP redirects (SSRF hardening)."""
    return owner is not None and owner.role is UserRole.ADMIN


def _resolve_destination(
    setting: NotificationSetting,
    user: User | None,
    smtp: SmtpConfig | None,
) -> tuple[str, str] | None:
    """Resolve a setting into the (url, log_label) pair used to deliver it.

    Returns None when the destination cannot be delivered to at all. That is a
    skip rather than a failure: an admin who has not configured SMTP, or a user
    with no email address on file, should not register as a failed send.
    """
    if setting.channel == NotificationChannel.SYSTEM_EMAIL:
        if smtp is None:
            LOG.debug(
                f"Skipping email destination {setting.id}: system SMTP is not "
                "configured or is incomplete"
            )
            return None
        recipient = email_recipient_for(user, setting.target_email)
        if not recipient:
            LOG.warning(
                f"Skipping email destination {setting.id}: no recipient address "
                "on the destination or the account"
            )
            return None
        return build_mailto_url(smtp, recipient), f"system email to {recipient}"

    url = (setting.url or "").strip()
    if not url:
        LOG.warning(f"Skipping notification destination {setting.id}: no URL set")
        return None
    # re-checked on every delivery so rows saved before the restriction existed,
    # edited after approval, or owned by someone who has since lost admin cannot
    # reach arbitrary hosts
    state = destination_approval_for_user(url, user, setting.approved_url_hash)
    if not is_deliverable(state):
        LOG.warning(
            f"Skipping notification destination {setting.id}: it is {state} for "
            "this account (non-admin accounts need an administrator to approve "
            "destinations outside the built-in services)"
        )
        return None
    return url, setting.name or f"notification {setting.id}"


def _cleanup_template_context(
    context: dict[str, Any] | None, *, max_items: int
) -> dict[str, Any]:
    """Group cleanup candidates into template-ready items honoring ``max_items``."""
    base = dict(context or {})
    candidates = base.get("candidates")
    if not isinstance(candidates, list):
        return base
    limit = min(max(int(max_items), 1), 20)
    groups = _group_cleanup_candidates(candidates)
    shown = groups[:limit]
    extra = max(0, len(groups) - len(shown))
    items: list[dict[str, Any]] = []
    for media_type, group_items in shown:
        first = group_items[0]
        total_bytes = sum(
            int(item.get("estimated_space_bytes") or 0) for item in group_items
        )
        reasons = _candidate_reason_lines(group_items)
        file_name = (
            str(first.get("version_file_name") or "").strip()
            if len(group_items) == 1
            else ""
        )
        items.append(
            {
                "title": str(first.get("media_title") or "Unknown"),
                "year": first.get("media_year"),
                "media_type": media_type,
                "scope": _candidate_group_scope(group_items),
                "size_bytes": total_bytes,
                "poster_path": first.get("poster_path"),
                "reason": "; ".join(reasons),
                "file_name": file_name,
            }
        )
    base.update(
        items=items,
        shown_count=len(items),
        extra_count=extra,
    )
    return base


async def _compose_email_template(
    *,
    setting: NotificationSetting,
    notification_type: NotificationType,
    context: dict[str, Any] | None,
    application_url: str | None,
    recipient: Any,
    fallback_title: str = "",
) -> tuple[str, str, apprise.NotifyFormat] | None:
    """Render the admin's custom HTML email for this event, when one exists.

    Only system email destinations use it, and only while a template file for the
    event is present in the data directory: those that chose "Template", and
    every one when the admin turned on "everyone" for the event. Anything else
    keeps the default body.
    """
    if setting.channel != NotificationChannel.SYSTEM_EMAIL:
        return None
    event = notification_type.value
    preferences = normalize_notification_preferences(setting.preferences)
    # "Template" opts in; an admin can also send it to every Email destination
    if preferences.get(event, {}).get("detail") != "template" and (
        event not in email_templates.events_for_everyone()
    ):
        return None
    path = email_templates.find_template(event)
    if path is None:
        return None
    try:
        source = path.read_text(encoding="utf-8")
        total_reclaimed = None
        if email_templates.template_uses(source, "total_reclaimed"):
            async with async_db() as session:
                total_reclaimed = (await load_reclaim_totals(session)).reclaimed_bytes
        effective_context = context
        items: list[dict[str, str]] = []
        if notification_type is NotificationType.NEW_CLEANUP_CANDIDATES:
            max_items = int(preferences.get(event, {}).get("max_items") or 5)
            effective_context = _cleanup_template_context(context, max_items=max_items)
            items = email_templates.build_items(effective_context, max_items=max_items)
        values = email_templates.build_values(
            event=event,
            context=effective_context,
            recipient=recipient,
            application_url=application_url,
            total_reclaimed_bytes=total_reclaimed,
            items=items,
        )
        subject, html = email_templates.render_template(
            source,
            values,
            default_subject=_compose_title(
                notification_type, fallback_title, context or {}
            ),
            collections={"items": items},
        )
    except Exception as exc:
        LOG.warning(
            f"Could not render email template {path.name}, using default: {exc}"
        )
        return None
    return subject, html, apprise.NotifyFormat.HTML


async def notify_user(
    user_id: int,
    notification_type: NotificationType,
    title: str,
    message: str,
    body_format: apprise.NotifyFormat = _DEFAULT_BODY_FORMAT,
    context: dict[str, Any] | None = None,
    delivered: set[tuple[str, ...]] | None = None,
) -> dict[str, int]:
    """Send a notification to a specific user based on their notification preferences.

    `delivered` is shared by callers fanning one event out to several users.
    Two accounts pointing at the same destination (an admin and their own user
    account, both on one Telegram chat) then receive the event once, not twice.
    """
    results = {"sent": 0, "failed": 0}

    async with async_db() as session:
        result = await session.execute(
            # the owning user is needed for the account email a system email
            # destination falls back to; the relationship is lazy="noload"
            select(NotificationSetting)
            .where(
                NotificationSetting.user_id == user_id,
                NotificationSetting.enabled == True,
            )
            .options(selectinload(NotificationSetting.user))
        )
        settings = result.scalars().all()

        type_field = _notification_type_to_field(notification_type)
        eligible_settings = [s for s in settings if getattr(s, type_field, False)]

        if not eligible_settings:
            LOG.debug(
                f"No notification settings enabled for user {user_id} and type {notification_type}"
            )
            return results

        application_url = await _get_application_url(session)
        smtp = await load_smtp_config(session)

        for setting in eligible_settings:
            destination = _resolve_destination(setting, setting.user, smtp)
            if destination is None:
                continue
            url, log_label = destination
            if delivered is not None:
                key = _destination_key(url)
                if key in delivered:
                    LOG.debug(
                        f"Skipping {notification_type} to {log_label}: already "
                        "delivered to this destination for this event"
                    )
                    continue
                delivered.add(key)

            templated = await _compose_email_template(
                setting=setting,
                notification_type=notification_type,
                context=context,
                application_url=application_url,
                recipient=setting.user,
                fallback_title=title,
            )
            composed_title, composed_message, composed_format = (
                templated
                or _compose_notification(
                    notification_type=notification_type,
                    setting=setting,
                    fallback_title=title,
                    fallback_message=message,
                    context=context,
                    application_url=application_url,
                )
            )
            success = await send_notification(
                url=url,
                title=composed_title,
                message=composed_message,
                body_format=composed_format or body_format,
                notify_type=_notify_type_for(notification_type),
                log_label=log_label,
                follow_redirects=_follows_redirects(setting.user),
                event=build_event_payload(
                    notification_type=notification_type,
                    context=context,
                    application_url=application_url,
                    recipient=setting.user,
                ),
            )

            if success:
                results["sent"] += 1
                LOG.info(
                    f"Sent {notification_type} notification to user {user_id} via {log_label}"
                )
            else:
                results["failed"] += 1
                LOG.warning(
                    f"Failed to send {notification_type} notification to user {user_id} via {log_label}"
                )

    return results


async def notify_admins(
    notification_type: NotificationType,
    title: str,
    message: str,
    body_format: apprise.NotifyFormat = _DEFAULT_BODY_FORMAT,
    context: dict[str, Any] | None = None,
) -> dict[str, int]:
    """Send a notification to all admin users who have this notification type enabled."""
    results = {"sent": 0, "failed": 0}

    if notification_type in {
        NotificationType.ADMIN_MESSAGE,
        NotificationType.TASK_FAILURE,
    }:
        try:
            async with async_db() as session:
                await create_event_notice(
                    session,
                    kind=f"event_{notification_type.value}",
                    severity=(
                        "error"
                        if notification_type is NotificationType.TASK_FAILURE
                        else "warning"
                    ),
                    title=title,
                    message=message,
                    context_json=context,
                )
                await session.commit()
        except Exception as e:
            LOG.error(f"Failed to persist admin in-app notice: {e}")

    async with async_db() as session:
        result = await session.execute(
            select(User).where(
                User.role == UserRole.ADMIN,
                User.is_active == True,
            )
        )
        admin_users = result.scalars().all()

    if not admin_users:
        LOG.warning("No active admin users found to send notification to")
        return results

    delivered: set[tuple[str, ...]] = set()
    for user in admin_users:
        user_results = await notify_user(
            user_id=user.id,
            notification_type=notification_type,
            title=title,
            message=message,
            body_format=body_format,
            context=context,
            delivered=delivered,
        )
        results["sent"] += user_results["sent"]
        results["failed"] += user_results["failed"]

    return results


async def notify_users(
    user_ids: list[int],
    notification_type: NotificationType,
    title: str,
    message: str,
    body_format: apprise.NotifyFormat = _DEFAULT_BODY_FORMAT,
    context: dict[str, Any] | None = None,
) -> dict[str, int]:
    """Send a notification to multiple specific users."""
    results = {"sent": 0, "failed": 0}

    delivered: set[tuple[str, ...]] = set()
    for user_id in user_ids:
        user_results = await notify_user(
            user_id=user_id,
            notification_type=notification_type,
            title=title,
            message=message,
            body_format=body_format,
            context=context,
            delivered=delivered,
        )
        results["sent"] += user_results["sent"]
        results["failed"] += user_results["failed"]

    return results


async def notify_all_users(
    notification_type: NotificationType,
    title: str,
    message: str,
    body_format: apprise.NotifyFormat = _DEFAULT_BODY_FORMAT,
    context: dict[str, Any] | None = None,
) -> dict[str, int]:
    """Send a notification to all active users who have this notification type enabled."""
    results = {"sent": 0, "failed": 0}

    async with async_db() as session:
        stmt = (
            select(User)
            .where(User.is_active == True)
            .options(selectinload(User.notification_settings))
        )
        result = await session.execute(stmt)
        users = result.scalars().all()
        application_url = await _get_application_url(session)
        smtp = await load_smtp_config(session)

    if not users:
        LOG.debug("No active users found to send notification to")
        return results

    type_field = _notification_type_to_field(notification_type)
    delivered: set[tuple[str, ...]] = set()

    for user in users:
        eligible_settings = [
            s
            for s in user.notification_settings
            if s.enabled and getattr(s, type_field, False)
        ]

        if not eligible_settings:
            LOG.debug(
                f"No notification settings enabled for user {user.id} and type {notification_type}"
            )
            continue

        for setting in eligible_settings:
            destination = _resolve_destination(setting, user, smtp)
            if destination is None:
                continue
            url, log_label = destination
            key = _destination_key(url)
            if key in delivered:
                LOG.debug(
                    f"Skipping {notification_type} to {log_label}: already "
                    "delivered to this destination for this event"
                )
                continue
            delivered.add(key)

            templated = await _compose_email_template(
                setting=setting,
                notification_type=notification_type,
                context=context,
                application_url=application_url,
                recipient=user,
                fallback_title=title,
            )
            composed_title, composed_message, composed_format = (
                templated
                or _compose_notification(
                    notification_type=notification_type,
                    setting=setting,
                    fallback_title=title,
                    fallback_message=message,
                    context=context,
                    application_url=application_url,
                )
            )
            success = await send_notification(
                url=url,
                title=composed_title,
                message=composed_message,
                body_format=composed_format or body_format,
                notify_type=_notify_type_for(notification_type),
                log_label=log_label,
                follow_redirects=_follows_redirects(user),
                event=build_event_payload(
                    notification_type=notification_type,
                    context=context,
                    application_url=application_url,
                    recipient=user,
                ),
            )

            if success:
                results["sent"] += 1
                LOG.info(
                    f"Sent {notification_type} notification to user {user.id} via {log_label}"
                )
            else:
                results["failed"] += 1
                LOG.warning(
                    f"Failed to send {notification_type} notification to user {user.id} via {log_label}"
                )

    return results


def _notification_type_to_field(notification_type: NotificationType) -> str:
    mapping = {
        NotificationType.NEW_CLEANUP_CANDIDATES: "new_cleanup_candidates",
        NotificationType.CLEANUP_FILES_REMOVED: "cleanup_files_removed",
        NotificationType.REQUEST_APPROVED: "request_approved",
        NotificationType.REQUEST_DECLINED: "request_declined",
        NotificationType.ADMIN_MESSAGE: "admin_message",
        NotificationType.TASK_FAILURE: "task_failure",
        NotificationType.ADMIN_NEW_DELETE_REQUEST: "admin_new_delete_request",
        NotificationType.ADMIN_NEW_PROTECTION_REQUEST: "admin_new_protection_request",
        NotificationType.ADMIN_REQUEST_CANCELLED: "admin_request_cancelled",
        NotificationType.ADMIN_DELETE_EXECUTION_FAILED: "admin_delete_execution_failed",
        NotificationType.DELETE_REQUEST_EXECUTION_SUCCEEDED: "delete_request_execution_succeeded",
        NotificationType.DELETE_REQUEST_EXECUTION_FAILED: "delete_request_execution_failed",
        NotificationType.REQUESTER_LEAVING_SOON: "requester_leaving_soon",
        NotificationType.UPDATE_AVAILABLE: "update_available",
    }

    return mapping.get(notification_type, "")


async def notify_task_failure(
    task_name: str,
    error_message: str,
) -> dict[str, int]:
    """Send a task failure notification to all admins."""
    return await notify_admins(
        notification_type=NotificationType.TASK_FAILURE,
        title="Task Failed",
        message=f"Task {task_name} failed",
        body_format=_DEFAULT_BODY_FORMAT,
        context={"task_name": task_name, "error_message": error_message},
    )


async def notify_update_available(
    *,
    latest_version: str,
    current_version: str,
    release_url: str | None = None,
) -> dict[str, int]:
    """Tell admins a newer Reclaimerr release is out.

    The caller is responsible for sending this once per version: the update
    check runs hourly, and admins should not hear about the same release again
    on every pass.
    """
    return await notify_admins(
        notification_type=NotificationType.UPDATE_AVAILABLE,
        title="Update Available",
        message=f"Reclaimerr {latest_version} is available.",
        body_format=_DEFAULT_BODY_FORMAT,
        context={
            "latest_version": latest_version,
            "current_version": current_version,
            "release_url": release_url,
        },
    )


async def test_notification_url(
    url: str,
    log_label: str | None = None,
    *,
    follow_redirects: bool = True,
) -> tuple[bool, str | None]:
    """Test a notification by sending a test payload to the provided URL."""
    label = log_label or "notification test"
    try:
        return await send_notification(
            url=url,
            title="Reclaimerr test notification",
            message=_body(
                "Your notification settings are working correctly.",
                _field_lines(
                    (
                        ("Source", "Reclaimerr"),
                        ("Delivered", datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")),
                    )
                ),
            ),
            body_format=_DEFAULT_BODY_FORMAT,
            notify_type=apprise.NotifyType.SUCCESS,
            log_label=label,
            follow_redirects=follow_redirects,
        ), None
    except RetryError:
        LOG.error(f"Failed to send notification after multiple attempts to {label}")
        return False, (
            "Failed to send test notification after multiple attempts, check your "
            "connection/credentials and try again"
        )
    except Exception as e:
        LOG.error(f"Unhandled Error testing notification URL {label}: {e}")
        return False, str(e)


async def test_system_email(
    smtp: SmtpConfig,
    recipient: str,
) -> tuple[bool, str | None]:
    """Send a test email through the instance SMTP server."""
    return await test_notification_url(
        build_mailto_url(smtp, recipient),
        log_label=f"system email to {recipient}",
    )


async def send_template_test_email(
    smtp: SmtpConfig, recipient: str, subject: str, html: str
) -> tuple[bool, str | None]:
    """Send a rendered email template to one address through the instance SMTP."""
    label = f"template test email to {recipient}"
    try:
        return (
            await send_notification(
                url=build_mailto_url(smtp, recipient),
                title=subject,
                message=html,
                body_format=apprise.NotifyFormat.HTML,
                notify_type=apprise.NotifyType.INFO,
                log_label=label,
            ),
            None,
        )
    except RetryError:
        return False, "Failed to send the email after several attempts"
    except Exception as exc:
        LOG.error(f"Unhandled error sending {label}: {exc}")
        return False, str(exc)
