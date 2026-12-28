"""Custom HTML templates for system emails.

A template is a plain HTML file named after the notification event, for example
``<data dir>/templates/email/delete_request_execution_succeeded.html``. When one
exists, an Email destination that chooses Template for the event receives it
instead of the default text body, and so does every Email destination when an
administrator turns on Use for everyone. With no file the email is unchanged, so
this is strictly opt-in.

Templates use ``{{token}}`` placeholders, filled with HTML-escaped values,
``{{#if token}}...{{/if}}`` blocks that are kept only when the token has a
value, and ``{{#each items}}...{{/each}}`` blocks that repeat once per entry in
a batch notification (such as new cleanup candidates). Blocks of the same kind
cannot be nested (``{{#if}}`` can be used inside or around ``{{#each}}``), and
there is no scripting: a template cannot run code or read anything outside
``TOKENS`` and ``ITEM_TOKENS``. The text of the ``<title>`` element is the email
subject.

An optional ``voices.json`` next to the templates holds a list of
``{"headline": ..., "subline": ..., "subject": ...}`` objects. One is picked per
request, so a template can vary its wording with ``{{headline}}``,
``{{subline}}`` and ``{{voice_subject}}``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from html import escape
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.core.logger import LOG
from backend.core.settings import settings
from backend.database.models import Movie, Series

# every value a template can use
TOKENS = (
    "event",
    "request_id",
    "recipient_name",
    "actor",
    "media_title",
    "media_year",
    "media_type",
    "request_type",
    "is_deletion",
    "is_protection",
    "scope",
    "poster_url",
    "size",
    "size_bytes",
    "genres",
    "overview",
    "tmdb_id",
    "imdb_id",
    "reason",
    "admin_notes",
    "error",
    "requested_date",
    "scheduled_date",
    "deleted_date",
    "total_reclaimed",
    "app_url",
    "headline",
    "subline",
    "voice_subject",
    "created_count",
    "created_noun",
    "reclaimable_size",
    "shown_count",
    "extra_count",
    "extra_noun",
)

# every value available inside {{#each items}}...{{/each}}
ITEM_TOKENS = (
    "title",
    "year",
    "media_type",
    "scope",
    "size",
    "size_bytes",
    "poster_url",
    "reason",
    "file_name",
)

_TOKEN = re.compile(r"\{\{\s*(\w+)\s*\}\}")
_IF_MARKER = re.compile(r"\{\{(?:#if\s+(\w+)\s*|/if\s*)\}\}")
_EACH_MARKER = re.compile(r"\{\{(?:#each\s+(\w+)\s*|/each\s*)\}\}")
_TITLE_OPEN = re.compile(r"<title", re.IGNORECASE)
_TITLE_CLOSE = re.compile(r"</title>", re.IGNORECASE)
_SAFE_EVENT = re.compile(r"^[a-z0-9_]+$")


def template_dir() -> Path:
    return settings.data_dir_path / "templates" / "email"


def _format_bytes(value: int | None) -> str:
    if not value or value <= 0:
        return ""
    units = ("B", "KB", "MB", "GB", "TB")
    size = float(value)
    idx = 0
    while size >= 1024 and idx < len(units) - 1:
        size /= 1024
        idx += 1
    return f"{size:.1f} {units[idx]}" if idx else f"{int(size)} B"


def _format_date(value: Any) -> str:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return ""
    if not isinstance(value, datetime):
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return f"{value.day} {value:%b %Y}"


def _poster_url(path: Any) -> str:
    """A poster URL a recipient's mail client can load.

    Reclaimerr stores TMDB poster paths, so the image comes from TMDB's CDN (or
    ``EMAIL_POSTER_BASE_URL``) and never from this server, which may not be
    reachable from the internet. Any other full URL (case-insensitive scheme,
    protocol-relative ``//...``, or non-HTTP scheme) is dropped rather than sent
    as a broken or private-network image.
    """
    text = str(path or "").strip()
    if not text:
        return ""
    lower = text.lower()
    base = settings.email_poster_base_url.rstrip("/")
    if lower.startswith("https://image.tmdb.org/"):
        return text
    # Cleanup contexts already resolve poster paths before sharing them.
    if base.lower().startswith(("https://", "http://")) and text.startswith(f"{base}/"):
        return text
    if lower.startswith("//") or "://" in lower or ":" in text.split("/", 1)[0]:
        return ""
    return f"{base}/{text.lstrip('/')}" if base else ""


def parse_voices(text: str) -> list[dict[str, str]]:
    """Parse the text of a voices file. Raises ValueError when it is not usable."""
    raw = json.loads(text)
    if not isinstance(raw, list):
        raise ValueError("voices must be a JSON list")
    voices = [
        {k: str(v.get(k) or "") for k in ("headline", "subline", "subject")}
        for v in raw
        if isinstance(v, dict)
    ]
    if not voices:
        raise ValueError("voices needs at least one entry with a headline")
    return voices


def _default_voices() -> list[dict[str, str]]:
    """The wording used when none is saved: the same list the editor offers."""
    return parse_voices(example_voices())


def _load_voices(directory: Path) -> list[dict[str, str]]:
    path = directory / "voices.json"
    if not path.is_file():
        return _default_voices()
    try:
        return parse_voices(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        LOG.warning(f"Ignoring unusable email voices file {path}: {exc}")
        return _default_voices()


def _media_type_label(media_type: Any) -> str:
    text = str(media_type or "").strip().lower()
    if not text:
        return ""
    return "TV show" if text == "series" else text.title()


def _plural(count: int, singular: str, plural: str | None = None) -> str:
    return singular if count == 1 else (plural or f"{singular}s")


def _as_int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _normalize_item(raw: Mapping[str, Any]) -> dict[str, str]:
    size_bytes = _as_int(raw.get("size_bytes"))
    size_text = str(raw.get("size") or "") or _format_bytes(size_bytes)
    year_raw = raw.get("year")
    return {
        "title": str(raw.get("title") or ""),
        "year": str(year_raw) if year_raw not in (None, "", 0) else "",
        "media_type": _media_type_label(raw.get("media_type")),
        "scope": str(raw.get("scope") or ""),
        "size": size_text,
        "size_bytes": str(size_bytes) if size_bytes else "",
        "poster_url": _poster_url(raw.get("poster_url") or raw.get("poster_path")),
        "reason": str(raw.get("reason") or ""),
        "file_name": str(raw.get("file_name") or ""),
    }


def build_items(
    context: Mapping[str, Any] | None, *, max_items: int = 5
) -> list[dict[str, str]]:
    """Return normalized item dicts for ``{{#each items}}`` blocks."""
    ctx = context or {}
    limit = min(max(int(max_items), 1), 20)
    raw_items = ctx.get("items")
    if not isinstance(raw_items, list):
        return []
    valid = [item for item in raw_items if isinstance(item, Mapping)]
    return [_normalize_item(item) for item in valid[:limit]]


def build_values(
    *,
    event: str,
    context: Mapping[str, Any] | None,
    recipient: Any = None,
    application_url: str | None = None,
    total_reclaimed_bytes: int | None = None,
    directory: Path | None = None,
    voices: list[dict[str, str]] | None = None,
    items: Sequence[Mapping[str, str]] | None = None,
) -> dict[str, str]:
    """The raw (unescaped) text for every token."""
    ctx = dict(context or {})
    request_id = ctx.get("request_id")
    voices = voices or _load_voices(directory or template_dir())
    voice = (
        voices[int(request_id) % len(voices)]
        if isinstance(request_id, int)
        else voices[0]
    )
    genres = ctx.get("genres")
    size_bytes = ctx.get("media_size_bytes")
    name = ""
    if recipient is not None:
        name = (
            getattr(recipient, "display_name", None)
            or getattr(recipient, "username", None)
            or ""
        )
    created_count = _as_int(ctx.get("created_count")) or 0
    reclaimable_bytes = _as_int(ctx.get("total_reclaimable_bytes"))
    shown_val = _as_int(ctx.get("shown_count"))
    shown_count = (
        shown_val if shown_val is not None else (len(items) if items is not None else 0)
    )
    extra_count = _as_int(ctx.get("extra_count")) or 0
    values = {
        "event": event,
        "request_id": str(request_id or ""),
        "recipient_name": str(name),
        "actor": str(ctx.get("actor") or ""),
        "media_title": str(ctx.get("media_title") or ""),
        "media_year": str(ctx.get("media_year") or ""),
        "media_type": _media_type_label(ctx.get("media_type")),
        "request_type": str(ctx.get("request_type") or "Deletion"),
        # for {{#if}}: Request approved/declined emails cover protection requests too
        "is_deletion": "" if ctx.get("request_type") == "Protection" else "1",
        "is_protection": "1" if ctx.get("request_type") == "Protection" else "",
        "scope": str(ctx.get("scope") or ""),
        "poster_url": _poster_url(ctx.get("poster_path")),
        "size": _format_bytes(size_bytes if isinstance(size_bytes, int) else None),
        "size_bytes": str(size_bytes or ""),
        "genres": ", ".join(str(g) for g in genres) if isinstance(genres, list) else "",
        "overview": str(ctx.get("overview") or ""),
        "tmdb_id": str(ctx.get("tmdb_id") or ""),
        "imdb_id": str(ctx.get("imdb_id") or ""),
        "reason": str(ctx.get("reason") or ""),
        "admin_notes": str(ctx.get("admin_notes") or ""),
        "error": str(ctx.get("error") or ""),
        "requested_date": _format_date(ctx.get("requested_at")),
        "scheduled_date": _format_date(ctx.get("scheduled_at")),
        "deleted_date": _format_date(ctx.get("executed_at")),
        "total_reclaimed": _format_bytes(total_reclaimed_bytes),
        "app_url": (application_url or "").rstrip("/"),
        "headline": voice["headline"],
        "subline": voice["subline"],
        "voice_subject": voice["subject"],
        "created_count": str(created_count) if created_count > 0 else "",
        "created_noun": (
            _plural(created_count, "cleanup candidate") if created_count > 0 else ""
        ),
        "reclaimable_size": _format_bytes(reclaimable_bytes),
        "shown_count": str(shown_count) if shown_count > 0 else "",
        "extra_count": str(extra_count) if extra_count > 0 else "",
        "extra_noun": _plural(extra_count, "title") if extra_count > 0 else "",
    }
    # the voice lines can use the other tokens, like "{{media_title}} is gone"
    for key in ("headline", "subline", "voice_subject"):
        values[key] = render_string(values[key], values, html=False)
    return values


def _render_if_and_tokens(
    template: str, values: Mapping[str, str], *, html: bool
) -> str:
    """Fill ``{{#if}}`` blocks and ``{{token}}`` placeholders."""

    def fill(match: re.Match[str]) -> str:
        value = values.get(match.group(1), "")
        return escape(value, quote=True) if html else value

    # Blocks end at the first closing marker. Leave unmatched markers as text.
    parts = []
    previous_end = 0
    opening: re.Match[str] | None = None
    for marker in _IF_MARKER.finditer(template):
        if marker.group(1) is not None:
            if opening is None:
                opening = marker
            continue
        if opening is None:
            continue
        parts.append(template[previous_end : opening.start()])
        if values.get(opening.group(1)):
            parts.append(template[opening.end() : marker.start()])
        previous_end = marker.end()
        opening = None
    parts.append(template[previous_end:])
    return _TOKEN.sub(fill, "".join(parts))


def render_string(
    template: str,
    values: Mapping[str, str],
    *,
    html: bool,
    collections: Mapping[str, Sequence[Mapping[str, str]]] | None = None,
) -> str:
    """Fill ``template``. Unknown tokens render as nothing."""
    if "{{#each" not in template:
        return _render_if_and_tokens(template, values, html=html)

    active_collections = collections or {}
    # Non-nested {{#each collection}}...{{/each}}: render each loop into a
    # sentinel first so outer {{#if}} blocks can wrap {{#each}} without
    # re-evaluating or double-escaping the rendered item text.
    rendered_loops: list[str] = []
    loop_spans: list[tuple[int, int, int]] = []
    opening: re.Match[str] | None = None
    for marker in _EACH_MARKER.finditer(template):
        if marker.group(1) is not None:
            if opening is None:
                opening = marker
            continue
        if opening is None:
            continue
        body = template[opening.end() : marker.start()]
        loop_out = "".join(
            _render_if_and_tokens(body, {**values, **item}, html=html)
            for item in active_collections.get(opening.group(1), ())
        )
        loop_spans.append((opening.start(), marker.end(), len(rendered_loops)))
        rendered_loops.append(loop_out)
        opening = None

    if not loop_spans:
        return _render_if_and_tokens(template, values, html=html)

    sentinel_prefix = "\x00each_"
    while (
        sentinel_prefix in template
        or any(sentinel_prefix in v for v in values.values())
        or any(sentinel_prefix in out for out in rendered_loops)
    ):
        sentinel_prefix = "\x00" + sentinel_prefix

    outer_parts: list[str] = []
    previous_end = 0
    for start, end, idx in loop_spans:
        outer_parts.append(template[previous_end:start])
        outer_parts.append(f"{sentinel_prefix}{idx}\x00")
        previous_end = end
    outer_parts.append(template[previous_end:])

    rendered = _render_if_and_tokens("".join(outer_parts), values, html=html)
    sentinel_re = re.compile(re.escape(sentinel_prefix) + r"(\d+)\x00")
    return sentinel_re.sub(lambda m: rendered_loops[int(m.group(1))], rendered)


def find_template(event: str, directory: Path | None = None) -> Path | None:
    if not _SAFE_EVENT.match(event):
        return None
    path = (directory or template_dir()) / f"{event}.html"
    return path if path.is_file() else None


def template_uses(source: str, token: str) -> bool:
    return bool(
        re.search(r"\{\{\s*(?:#if\s+)?" + re.escape(token) + r"\s*\}\}", source)
    )


def _title_text(source: str) -> str:
    # Search for each delimiter once, even when the title is incomplete.
    opening = _TITLE_OPEN.search(source)
    if opening is None:
        return ""
    opening_end = source.find(">", opening.end())
    if opening_end == -1:
        return ""
    content_start = opening_end + 1
    closing = _TITLE_CLOSE.search(source, content_start)
    return source[content_start : closing.start()] if closing else ""


def render_template(
    source: str,
    values: Mapping[str, str],
    *,
    default_subject: str,
    collections: Mapping[str, Sequence[Mapping[str, str]]] | None = None,
) -> tuple[str, str]:
    """Return ``(subject, html)`` for a template's source."""
    subject = default_subject
    title = _title_text(source)
    if title:
        rendered = render_string(
            title, values, html=False, collections=collections
        ).strip()
        subject = re.sub(r"\s+", " ", rendered) or default_subject
    return subject, render_string(source, values, html=True, collections=collections)


# the fake parts of a preview: dates, reason and error text. The title comes from
# the library when there is one (see ``sample_context``).
SAMPLE_CONTEXT: dict[str, Any] = {
    "request_id": 1,
    "actor": "Sam",
    "media_title": "Example Movie",
    "media_year": 2024,
    "media_type": "movie",
    "scope": "Entire movie",
    "media_size_bytes": 4_200_000_000,
    "genres": ["Drama", "Comedy"],
    "overview": "A short synopsis of the title appears here.",
    "reason": "Not watched in a year",
    "requested_at": datetime(2026, 11, 8, tzinfo=UTC),
    "scheduled_at": datetime(2026, 11, 27, tzinfo=UTC),
    "admin_notes": "Fine to remove.",
    "error": "The file is in use by another process.",
    "executed_at": datetime(2026, 11, 20, tzinfo=UTC),
}

_CLEANUP_SAMPLE_CONTEXT: dict[str, Any] = {
    "created_count": 7,
    "total_reclaimable_bytes": 49_600_000_000,
    "shown_count": 3,
    "extra_count": 2,
    "items": [
        {
            "title": "Example Movie",
            "year": 2024,
            "media_type": "movie",
            "scope": "",
            "size_bytes": 14_900_000_000,
            "reason": "Days since watched > 180 (214)",
        },
        {
            "title": "Example Series",
            "year": 2022,
            "media_type": "series",
            "scope": "S01E01-E03",
            "size_bytes": 9_600_000_000,
            "reason": "Not watched in 180 days",
        },
        {
            "title": "Second Feature",
            "year": 2019,
            "media_type": "movie",
            "scope": "",
            "size_bytes": 11_200_000_000,
            "reason": "Never watched, added > 90 days ago",
        },
    ],
}


def _default_sample_context(event: str | None) -> dict[str, Any]:
    if event == "new_cleanup_candidates":
        return {**SAMPLE_CONTEXT, **_CLEANUP_SAMPLE_CONTEXT}
    return dict(SAMPLE_CONTEXT)


def _genre_labels(genres: Any) -> list[str]:
    names = []
    for genre in genres or []:
        name = genre.get("name") if isinstance(genre, dict) else genre
        if name:
            names.append(str(name))
    return names


async def sample_context(
    db: AsyncSession, seed: int = 0, *, event: str | None = None
) -> dict[str, Any]:
    """Preview data using titles from the library, so the preview looks real.

    The same ``seed`` always picks the same titles, so a preview does not change
    while the template is being edited. Uses example titles when the library
    has no matching titles with posters.
    """
    # the request id picks the headline from the wording list, so shuffling the
    # preview also shows the other lines
    context = _default_sample_context(event)
    context["request_id"] = abs(seed) + 1
    movie_count = await db.scalar(
        select(func.count()).select_from(Movie).where(Movie.poster_url.is_not(None))
    )
    if event != "new_cleanup_candidates":
        if not movie_count:
            return context
        movie = await db.scalar(
            select(Movie)
            .where(Movie.poster_url.is_not(None))
            .order_by(Movie.id)
            .offset(abs(seed) % movie_count)
            .limit(1)
        )
        if movie is None:
            return context
        context.update(
            media_title=movie.title,
            media_year=movie.year,
            poster_path=movie.poster_url,
            media_size_bytes=movie.size or context["media_size_bytes"],
            genres=_genre_labels(movie.genres) or context["genres"],
            overview=movie.overview or context["overview"],
            tmdb_id=movie.tmdb_id,
            imdb_id=movie.imdb_id,
        )
        return context

    # Batch preview for new_cleanup_candidates: sample movies and series
    # independently so TV-only libraries still get real posters, and wrap movie
    # offsets so the preview item count stays stable across seeds.
    sample_movies: list[Movie] = []
    if movie_count:
        offset = abs(seed) % movie_count
        sample_movies = list(
            (
                await db.execute(
                    select(Movie)
                    .where(Movie.poster_url.is_not(None))
                    .order_by(Movie.id)
                    .offset(offset)
                    .limit(2)
                )
            )
            .scalars()
            .all()
        )
        if len(sample_movies) < 2 and movie_count > 1:
            wrapped = await db.scalar(
                select(Movie)
                .where(Movie.poster_url.is_not(None))
                .order_by(Movie.id)
                .limit(1)
            )
            if wrapped is not None and wrapped.id != sample_movies[0].id:
                sample_movies.append(wrapped)

    series_count = await db.scalar(
        select(func.count()).select_from(Series).where(Series.poster_url.is_not(None))
    )
    sample_series = (
        await db.scalar(
            select(Series)
            .where(Series.poster_url.is_not(None))
            .order_by(Series.id)
            .offset(abs(seed) % series_count)
            .limit(1)
        )
        if series_count
        else None
    )

    if not sample_movies and sample_series is None:
        return context

    sample_reasons = [
        "Days since watched > 180 (214)",
        "Never watched, added > 90 days ago",
    ]
    movie_items: list[dict[str, Any]] = (
        [
            {
                "title": m.title,
                "year": m.year,
                "media_type": "movie",
                "scope": "",
                "size_bytes": m.size or context["media_size_bytes"],
                "poster_path": m.poster_url,
                "reason": sample_reasons[idx % len(sample_reasons)],
            }
            for idx, m in enumerate(sample_movies)
        ]
        if sample_movies
        else [dict(_CLEANUP_SAMPLE_CONTEXT["items"][0])]
    )
    series_item: dict[str, Any] = (
        {
            "title": sample_series.title,
            "year": sample_series.year,
            "media_type": "series",
            "scope": "S01E01-E03",
            "size_bytes": 9_600_000_000,
            "poster_path": sample_series.poster_url,
            "reason": "Not watched in 180 days",
        }
        if sample_series is not None
        else dict(_CLEANUP_SAMPLE_CONTEXT["items"][1])
    )
    sample_items = [movie_items[0], series_item, *movie_items[1:]]
    extra_count = 2
    # 1 candidate per movie + 3 grouped episodes + 2 extra titles beyond max_items
    context.update(
        created_count=len(movie_items) + 3 + extra_count,
        total_reclaimable_bytes=(
            sum(int(i["size_bytes"]) for i in sample_items) + 13_900_000_000
        ),
        shown_count=len(sample_items),
        extra_count=extra_count,
        items=sample_items,
    )
    return context


def render_preview(
    event: str,
    *,
    recipient: Any = None,
    application_url: str | None = None,
    directory: Path | None = None,
    context: Mapping[str, Any] | None = None,
) -> tuple[str, str] | None:
    """Render the template for ``event`` with sample data, or None if absent."""
    path = find_template(event, directory)
    if path is None:
        return None
    source = path.read_text(encoding="utf-8")
    effective_context = context or _default_sample_context(event)
    items = build_items(effective_context) if event == "new_cleanup_candidates" else []
    values = build_values(
        event=event,
        context=effective_context,
        recipient=recipient,
        application_url=application_url,
        total_reclaimed_bytes=1_250_000_000_000,
        directory=directory,
        items=items,
    )
    return render_template(
        source,
        values,
        default_subject=event,
        collections={"items": items} if event == "new_cleanup_candidates" else None,
    )


# events an admin can write a template for, and the label the UI shows
TEMPLATE_EVENTS: dict[str, str] = {
    "delete_request_execution_succeeded": "Deletion completed",
    "delete_request_execution_failed": "Deletion failed",
    "request_approved": "Request approved",
    "request_declined": "Request declined",
    "admin_new_delete_request": "New delete request (admins)",
    "admin_new_protection_request": "New protection request (admins)",
    "admin_request_cancelled": "Request cancelled (admins)",
    "admin_delete_execution_failed": "Deletion failed (admins)",
    "new_cleanup_candidates": "New cleanup candidates",
}
MAX_TEMPLATE_BYTES = 200_000
EXAMPLES_DIR = Path(__file__).resolve().parent.parent / "email_examples"
_EXAMPLE_PATHS = {event: EXAMPLES_DIR / f"{event}.html" for event in TEMPLATE_EVENTS}


def example_template(event: str) -> str:
    """The starter template shipped with Reclaimerr for this event."""
    return _EXAMPLE_PATHS[event].read_text(encoding="utf-8")


def example_voices() -> str:
    return (EXAMPLES_DIR / "voices.json").read_text(encoding="utf-8")


def read_voices_text() -> str | None:
    path = template_dir() / "voices.json"
    return path.read_text(encoding="utf-8") if path.is_file() else None


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def save_template(event: str, html: str) -> None:
    if event not in TEMPLATE_EVENTS:
        raise ValueError(f"Unknown email event: {event}")
    if len(html.encode("utf-8")) > MAX_TEMPLATE_BYTES:
        raise ValueError("Template is too large")
    _write(template_dir() / f"{event}.html", html)


def delete_template(event: str) -> bool:
    path = find_template(event)
    if path is None or event not in TEMPLATE_EVENTS:
        return False
    path.unlink()
    if event in events_for_everyone():
        set_event_for_everyone(event, False)
    return True


def save_voices(text: str) -> None:
    parse_voices(text)
    if len(text.encode("utf-8")) > MAX_TEMPLATE_BYTES:
        raise ValueError("Voices file is too large")
    _write(template_dir() / "voices.json", text)


def delete_voices() -> bool:
    path = template_dir() / "voices.json"
    if not path.is_file():
        return False
    path.unlink()
    return True


def render_source(
    event: str,
    source: str,
    *,
    voices_text: str | None = None,
    recipient: Any = None,
    application_url: str | None = None,
    context: Mapping[str, Any] | None = None,
) -> tuple[str, str]:
    """Render unsaved template text with sample data, for the editor preview."""
    effective_context = context or _default_sample_context(event)
    items = build_items(effective_context) if event == "new_cleanup_candidates" else []
    values = build_values(
        event=event,
        context=effective_context,
        recipient=recipient,
        application_url=application_url,
        total_reclaimed_bytes=1_250_000_000_000,
        voices=parse_voices(voices_text) if voices_text else None,
        items=items,
    )
    return render_template(
        source,
        values,
        default_subject=event,
        collections={"items": items} if event == "new_cleanup_candidates" else None,
    )


def _settings_path() -> Path:
    return template_dir() / "settings.json"


def events_for_everyone() -> set[str]:
    """Events whose template the admin sends to every Email destination."""
    try:
        raw = json.loads(_settings_path().read_text(encoding="utf-8"))
        return {e for e in raw.get("everyone", []) if e in TEMPLATE_EVENTS}
    except (OSError, ValueError, AttributeError):
        return set()


def set_event_for_everyone(event: str, enabled: bool) -> None:
    if event not in TEMPLATE_EVENTS:
        raise ValueError(f"Unknown email event: {event}")
    events = events_for_everyone()
    events.add(event) if enabled else events.discard(event)
    _write(_settings_path(), json.dumps({"everyone": sorted(events)}, indent=2))
