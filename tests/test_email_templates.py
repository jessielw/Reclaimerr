from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import apprise
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.database import Base
from backend.database.models import (
    Episode,
    Movie,
    NotificationSetting,
    ReclaimCandidate,
    Season,
    Series,
    SMTPSettings,
    User,
)
from backend.enums import MediaType, NotificationChannel, NotificationType, UserRole
from backend.services import email_templates as et
from backend.services import notifications

EXAMPLES = Path(__file__).parent.parent / "backend" / "email_examples"
EVENT = "delete_request_execution_succeeded"


def _values(**overrides):
    base = {t: "" for t in et.TOKENS}
    base.update(overrides)
    return base


def test_values_are_html_escaped_in_the_body_but_not_the_subject():
    values = _values(media_title="<b>Tom & Jerry</b>")
    source = "<title>Gone: {{media_title}}</title><p>{{media_title}}</p>"

    subject, html = et.render_template(source, values, default_subject="x")

    assert subject == "Gone: <b>Tom & Jerry</b>"
    assert "&lt;b&gt;Tom &amp; Jerry&lt;/b&gt;" in html
    assert "<b>" not in html.split("<p>")[1]


def test_if_blocks_are_kept_only_when_the_token_has_a_value():
    source = "a{{#if genres}} [{{genres}}]{{/if}}{{#if overview}} [{{overview}}]{{/if}}"

    out = et.render_string(source, _values(genres="Drama"), html=True)

    assert out == "a [Drama]"


def test_unclosed_if_block_keeps_its_text_and_renders_tokens():
    source = "{{#if genres}}Genres: {{genres}}"

    assert et.render_string(source, _values(genres="Drama"), html=True) == (
        "{{#if genres}}Genres: Drama"
    )


def test_unknown_tokens_render_as_nothing():
    assert et.render_string("x{{nope}}y", _values(), html=True) == "xy"


def test_subject_uses_the_first_title_with_mixed_case_and_attributes():
    source = '<TITLE lang="en"> Gone:\n {{media_title}}</Title><title>Second</title>'

    subject, _ = et.render_template(
        source, _values(media_title="Dune"), default_subject="x"
    )

    assert subject == "Gone: Dune"


@pytest.mark.parametrize("source", ["<p>hi</p>", "<title>Unfinished"])
def test_missing_or_unclosed_title_falls_back_to_the_default_subject(source):
    subject, _ = et.render_template(source, _values(), default_subject="Default")
    assert subject == "Default"


def test_build_values_formats_the_context():
    values = et.build_values(
        event=EVENT,
        context={
            "request_id": 3,
            "media_title": "Dune",
            "media_year": 2021,
            "media_type": "movie",
            "poster_path": "/p.jpg",
            "media_size_bytes": 3 * 1024**3,
            "genres": ["Sci-Fi", "Drama"],
            "requested_at": datetime(2026, 1, 2, tzinfo=UTC),
            "executed_at": "2026-01-05T10:00:00+00:00",
        },
        recipient=SimpleNamespace(display_name="Alex", username="alex"),
        application_url="https://r.example.com/",
        total_reclaimed_bytes=2 * 1024**4,
    )

    assert values["recipient_name"] == "Alex"
    assert values["poster_url"] == "https://image.tmdb.org/t/p/w342/p.jpg"
    assert values["size"] == "3.0 GB"
    assert values["genres"] == "Sci-Fi, Drama"
    assert values["requested_date"] == "2 Jan 2026"
    assert values["deleted_date"] == "5 Jan 2026"
    assert values["total_reclaimed"] == "2.0 TB"
    assert values["app_url"] == "https://r.example.com"
    assert values["media_type"] == "Movie"


def test_missing_context_leaves_tokens_empty_instead_of_failing():
    values = et.build_values(event=EVENT, context=None)
    assert values["media_title"] == "" and values["size"] == ""
    assert values["poster_url"] == "" and values["genres"] == ""


def test_voices_are_picked_per_request_and_can_use_other_tokens(tmp_path):
    (tmp_path / "voices.json").write_text(
        json.dumps(
            [
                {"headline": "A {{media_title}}", "subline": "s0", "subject": "Zero"},
                {"headline": "B {{media_title}}", "subline": "s1", "subject": "One"},
            ]
        )
    )

    def pick(request_id):
        return et.build_values(
            event=EVENT,
            context={"request_id": request_id, "media_title": "Dune"},
            directory=tmp_path,
        )

    assert pick(4)["headline"] == "A Dune"
    assert pick(5)["headline"] == "B Dune"
    assert pick(5)["voice_subject"] == "One"


def test_broken_voices_file_falls_back_to_the_defaults(tmp_path):
    (tmp_path / "voices.json").write_text("not json")
    values = et.build_values(event=EVENT, context=None, directory=tmp_path)
    assert values["headline"]


def test_find_template_rejects_path_tricks(tmp_path):
    (tmp_path / "a.html").write_text("x")
    assert et.find_template("a", tmp_path) is not None
    assert et.find_template("../a", tmp_path) is None
    assert et.find_template("missing", tmp_path) is None


def test_example_template_rejects_unknown_events():
    with pytest.raises(KeyError):
        et.example_template("unknown_event")


def _setting(channel, detail="template"):
    return SimpleNamespace(channel=channel, preferences={EVENT: {"detail": detail}})


def test_email_template_is_used_only_for_system_email(monkeypatch, tmp_path):
    (tmp_path / f"{EVENT}.html").write_text(
        "<title>S {{media_title}}</title>Hi {{recipient_name}}"
    )
    monkeypatch.setattr(et, "template_dir", lambda: tmp_path)
    kwargs = dict(
        notification_type=NotificationType.DELETE_REQUEST_EXECUTION_SUCCEEDED,
        context={"media_title": "Dune"},
        application_url=None,
        recipient=SimpleNamespace(display_name="Alex"),
    )

    email = asyncio.run(
        notifications._compose_email_template(
            setting=_setting(NotificationChannel.SYSTEM_EMAIL), **kwargs
        )
    )
    other = asyncio.run(
        notifications._compose_email_template(
            setting=_setting(NotificationChannel.APPRISE), **kwargs
        )
    )

    assert email == (
        "S Dune",
        "<title>S Dune</title>Hi Alex",
        apprise.NotifyFormat.HTML,
    )
    assert other is None


def test_without_a_template_file_the_default_email_is_unchanged(monkeypatch, tmp_path):
    monkeypatch.setattr(et, "template_dir", lambda: tmp_path)

    result = asyncio.run(
        notifications._compose_email_template(
            setting=_setting(NotificationChannel.SYSTEM_EMAIL),
            notification_type=NotificationType.DELETE_REQUEST_EXECUTION_SUCCEEDED,
            context={},
            application_url=None,
            recipient=None,
        )
    )

    assert result is None


def test_posters_come_from_tmdb_not_from_a_private_address(monkeypatch):
    assert et._poster_url("/p.jpg") == "https://image.tmdb.org/t/p/w342/p.jpg"
    assert et._poster_url("https://image.tmdb.org/t/p/w500/p.jpg").endswith("/p.jpg")
    assert et._poster_url("http://192.168.1.5:8096/Items/1/Images/Primary") == ""
    assert et._poster_url(None) == ""

    monkeypatch.setattr(
        et.settings, "email_poster_base_url", "https://img.example.com/"
    )
    assert et._poster_url("/p.jpg") == "https://img.example.com/p.jpg"
    assert (
        et._poster_url("https://img.example.com/p.jpg")
        == "https://img.example.com/p.jpg"
    )
    assert et._poster_url("https://img.example.com.invalid/p.jpg") == ""


@pytest.mark.parametrize(
    ("event", "count", "counts"),
    [("request_approved", "", "/"), ("new_cleanup_candidates", "7", "3/2")],
)
def test_cleanup_summary_tokens_are_only_in_cleanup_previews(
    tmp_path, event, count, counts
):
    source = "<title>{{created_count}}</title><p>{{shown_count}}/{{extra_count}}</p>"
    (tmp_path / f"{event}.html").write_text(source, encoding="utf-8")
    expected = (count or event, f"<title>{count}</title><p>{counts}</p>")
    assert et.render_source(event, source) == expected
    assert et.render_preview(event, directory=tmp_path) == expected


def test_default_wording_is_the_example_wording(tmp_path):
    example = et.parse_voices((EXAMPLES / "voices.json").read_text(encoding="utf-8"))

    def headline(request_id):
        return et.build_values(
            event=EVENT,
            context={"request_id": request_id, "media_title": "Dune"},
            recipient=SimpleNamespace(display_name="Alex"),
            directory=tmp_path,  # no voices file saved here
        )["headline"]

    expected = [
        et.render_string(
            v["headline"],
            _values(media_title="Dune", recipient_name="Alex"),
            html=False,
        )
        for v in example
    ]
    assert [headline(i) for i in range(len(example))] == expected


def test_a_destination_must_choose_the_template_option(monkeypatch, tmp_path):
    (tmp_path / f"{EVENT}.html").write_text("<title>S</title>x")
    monkeypatch.setattr(et, "template_dir", lambda: tmp_path)

    def compose(detail):
        return asyncio.run(
            notifications._compose_email_template(
                setting=_setting(NotificationChannel.SYSTEM_EMAIL, detail),
                notification_type=NotificationType.DELETE_REQUEST_EXECUTION_SUCCEEDED,
                context={},
                application_url=None,
                recipient=None,
            )
        )

    assert compose("template") is not None
    assert compose("standard") is None
    assert compose("compact") is None


def test_template_is_only_a_valid_choice_for_templatable_events():
    from backend.models.settings import normalize_notification_preferences

    prefs = normalize_notification_preferences(
        {
            EVENT: {"detail": "template"},
            "task_failure": {"detail": "template"},
        }
    )

    assert prefs[EVENT]["detail"] == "template"
    assert prefs["task_failure"]["detail"] == "standard"


def test_every_shipped_example_renders_with_sample_data(tmp_path):
    for event in et.TEMPLATE_EVENTS:
        (tmp_path / f"{event}.html").write_text(
            (EXAMPLES / f"{event}.html").read_text(encoding="utf-8")
        )

        subject, html = et.render_preview(
            event, recipient=SimpleNamespace(display_name="Alex"), directory=tmp_path
        )

        if event == "new_cleanup_candidates":
            assert "7 new cleanup candidates" in subject
            assert "Example Movie" in html
            assert "Example Series" in html
            assert "S01E01-E03" in html
            assert "and 2 more titles" in html
        else:
            assert "Example Movie" in subject
        assert "{{" not in html, event
        assert ("Sam" if event.startswith("admin_") else "Alex") in html, event


def test_the_succeeded_example_shows_size_and_total_reclaimed(tmp_path):
    (tmp_path / f"{EVENT}.html").write_text(
        (EXAMPLES / f"{EVENT}.html").read_text(encoding="utf-8")
    )
    _, html = et.render_preview(EVENT, directory=tmp_path)
    assert "GB freed" in html and "Total reclaimed" in html


def test_the_examples_carry_no_personal_branding():
    text = " ".join(p.read_text(encoding="utf-8") for p in EXAMPLES.iterdir()).lower()
    for word in ("skynet", "n00bcodr", "pavan"):
        assert word not in text


def test_templates_work_without_a_voices_file(tmp_path):
    (tmp_path / f"{EVENT}.html").write_text(
        (EXAMPLES / f"{EVENT}.html").read_text(encoding="utf-8")
    )
    assert not (tmp_path / "voices.json").exists()
    assert et.render_preview(EVENT, directory=tmp_path) is not None


def test_approved_and_declined_examples_handle_protection_requests(tmp_path):
    protection = {**et.SAMPLE_CONTEXT, "request_type": "Protection"}
    protection.pop("scheduled_at")
    for event in ("request_approved", "request_declined"):
        (tmp_path / f"{event}.html").write_text(
            (EXAMPLES / f"{event}.html").read_text(encoding="utf-8")
        )

        _, deletion = et.render_preview(event, directory=tmp_path)
        _, protect = et.render_preview(event, directory=tmp_path, context=protection)

        assert "delete request" in deletion and "protection request" not in deletion
        assert "protection request" in protect and "delete request" not in protect
        assert "{{" not in protect and "{{" not in deletion
        if event == "request_approved":
            assert "will be deleted on 27 Nov 2026" in deletion


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_sample_context_uses_a_library_movie_with_a_poster():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as db:
        empty = await et.sample_context(db)
        db.add_all(
            [
                Movie(title="No Poster", tmdb_id=1),
                Movie(
                    title="Alpha",
                    tmdb_id=2,
                    year=2001,
                    poster_url="/a.jpg",
                    size=5,
                    genres=[{"id": 1, "name": "Drama"}],
                ),
                Movie(title="Beta", tmdb_id=3, poster_url="/b.jpg"),
            ]
        )
        await db.commit()

        first = await et.sample_context(db, seed=0)
        again = await et.sample_context(db, seed=0)
        other = await et.sample_context(db, seed=1)
        wrapped = await et.sample_context(db, seed=2)
    await engine.dispose()

    assert empty["media_title"] == "Example Movie" and "poster_path" not in empty
    assert first["media_title"] == "Alpha" and first == again
    assert first["request_id"] != other["request_id"]  # so the wording varies too
    assert first["poster_path"] == "/a.jpg" and first["genres"] == ["Drama"]
    assert other["media_title"] == "Beta"
    assert wrapped["media_title"] == "Alpha"  # the seed wraps around
    # missing details fall back to the fake ones instead of leaving gaps
    assert other["genres"] == et.SAMPLE_CONTEXT["genres"]


def test_send_to_everyone_covers_every_destination(monkeypatch, tmp_path):
    (tmp_path / f"{EVENT}.html").write_text("<title>S</title>x")
    monkeypatch.setattr(et, "template_dir", lambda: tmp_path)

    def compose(detail):
        return asyncio.run(
            notifications._compose_email_template(
                setting=_setting(NotificationChannel.SYSTEM_EMAIL, detail),
                notification_type=NotificationType.DELETE_REQUEST_EXECUTION_SUCCEEDED,
                context={},
                application_url=None,
                recipient=None,
            )
        )

    assert compose("standard") is None  # off by default
    et.set_event_for_everyone(EVENT, True)
    assert compose("standard") is not None
    assert compose("template") is not None
    assert compose("compact") is not None  # the admin decides, not the dropdown
    et.set_event_for_everyone(EVENT, False)
    assert compose("standard") is None


def test_everyone_setting_survives_bad_files_and_unknown_events(tmp_path, monkeypatch):
    monkeypatch.setattr(et, "template_dir", lambda: tmp_path)
    assert et.events_for_everyone() == set()
    (tmp_path / "settings.json").write_text("not json")
    assert et.events_for_everyone() == set()
    (tmp_path / "settings.json").write_text('{"everyone": ["nope", "%s"]}' % EVENT)
    assert et.events_for_everyone() == {EVENT}
    with pytest.raises(ValueError):
        et.set_event_for_everyone("nope", True)


def test_each_block_repeats_escapes_and_supports_nested_if():
    source = (
        "<ul>{{#each items}}"
        "<li>{{title}}{{#if year}} ({{year}}){{/if}} - {{app_url}}</li>"
        "{{/each}}</ul>"
    )
    rendered = et.render_string(
        source,
        _values(app_url="https://r.example.com"),
        html=True,
        collections={
            "items": [
                {"title": "<b>A & B</b>", "year": "2020"},
                {"title": "C", "year": ""},
            ]
        },
    )

    assert rendered == (
        "<ul>"
        "<li>&lt;b&gt;A &amp; B&lt;/b&gt; (2020) - https://r.example.com</li>"
        "<li>C - https://r.example.com</li>"
        "</ul>"
    )


def test_each_block_handles_empty_collection_and_unclosed_marker():
    assert (
        et.render_string(
            "pre{{#each items}}<li>{{title}}</li>{{/each}}post",
            _values(),
            html=True,
            collections={"items": []},
        )
        == "prepost"
    )
    assert (
        et.render_string(
            "pre{{#each items}}<li>{{title}}</li>{{/each}}post",
            _values(),
            html=True,
            collections=None,
        )
        == "prepost"
    )
    assert (
        et.render_string(
            "{{#each items}}{{recipient_name}}",
            _values(recipient_name="Alex"),
            html=True,
            collections={"items": [{"title": "Dune"}]},
        )
        == "{{#each items}}Alex"
    )


def test_outer_if_can_wrap_each_without_double_interpolating_item_text():
    source = (
        "{{#if shown_count}}<ul>{{#each items}}<li>{{title}}</li>{{/each}}</ul>{{/if}}"
    )
    items = [{"title": "Literal {{recipient_name}} & <b>tag</b>"}]

    kept = et.render_string(
        source,
        _values(shown_count="1", recipient_name="Alex"),
        html=True,
        collections={"items": items},
    )
    dropped = et.render_string(
        source,
        _values(shown_count="", recipient_name="Alex"),
        html=True,
        collections={"items": items},
    )

    assert (
        kept
        == "<ul><li>Literal {{recipient_name}} &amp; &lt;b&gt;tag&lt;/b&gt;</li></ul>"
    )
    assert dropped == ""


def test_each_sentinel_cannot_collide_with_values_or_other_loops():
    bypass = et.render_string(
        "{{media_title}}{{#if is_protection}}{{#each items}}SECRET{{/each}}{{/if}}",
        _values(media_title="\x00each_0\x00", is_protection=""),
        html=True,
        collections={"items": [{"title": "x"}]},
    )
    assert bypass == "\x00each_0\x00"

    two_loops = et.render_string(
        "{{#each a}}{{title}}{{/each}}|{{#each b}}{{title}}{{/each}}",
        _values(),
        html=True,
        collections={"a": [{"title": "\x00each_1\x00"}], "b": [{"title": "B"}]},
    )
    assert two_loops == "\x00each_1\x00|B"


def test_poster_url_drops_case_insensitive_protocol_relative_and_other_schemes():
    assert et._poster_url("HTTP://192.168.1.5:8096/Items/1/Primary") == ""
    assert et._poster_url("//192.168.1.5:8096/Items/1/Primary") == ""
    assert et._poster_url("ftp://internal.local/poster.jpg") == ""
    assert et._poster_url("javascript:alert(1)") == ""
    assert et._poster_url("HTTPS://image.tmdb.org/t/p/w500/p.jpg").endswith("/p.jpg")


def test_new_cleanup_candidates_template_groups_items_and_respects_max_items(
    monkeypatch, tmp_path
):
    (tmp_path / "new_cleanup_candidates.html").write_text(
        (EXAMPLES / "new_cleanup_candidates.html").read_text(encoding="utf-8")
    )
    monkeypatch.setattr(et, "template_dir", lambda: tmp_path)

    context = {
        "created_count": 4,
        "total_reclaimable_bytes": 16 * 1024**3,
        "candidates": [
            {
                "media_type": "movie",
                "media_id": 1,
                "media_title": "Movie <One>",
                "media_year": 2018,
                "poster_path": "/m1.jpg",
                "estimated_space_bytes": 10 * 1024**3,
                "reasons": [{"short": ["Old"], "full": ["Days since watched > 180"]}],
            },
            {
                "media_type": "series",
                "media_id": 2,
                "media_title": "Show Two",
                "media_year": 2022,
                "poster_path": "http://192.168.1.5:8096/private.jpg",
                "season_number": 1,
                "episode_number": 1,
                "estimated_space_bytes": 2 * 1024**3,
                "reasons": [{"short": ["Unwatched"], "full": ["Unwatched 1"]}],
            },
            {
                "media_type": "series",
                "media_id": 2,
                "media_title": "Show Two",
                "media_year": 2022,
                "poster_path": "http://192.168.1.5:8096/private.jpg",
                "season_number": 1,
                "episode_number": 2,
                "estimated_space_bytes": 2 * 1024**3,
                "reasons": [{"short": ["Unwatched"], "full": ["Unwatched 2"]}],
            },
            {
                "media_type": "movie",
                "media_id": 3,
                "media_title": "Movie Three",
                "media_year": 2015,
                "poster_path": "/m3.jpg",
                "estimated_space_bytes": 2 * 1024**3,
                "reasons": [],
            },
        ],
    }

    setting = SimpleNamespace(
        channel=NotificationChannel.SYSTEM_EMAIL,
        preferences={"new_cleanup_candidates": {"detail": "template", "max_items": 2}},
    )
    rendered = asyncio.run(
        notifications._compose_email_template(
            setting=setting,
            notification_type=NotificationType.NEW_CLEANUP_CANDIDATES,
            context=context,
            application_url="https://reclaimerr.example.com/",
            recipient=SimpleNamespace(display_name="Alex"),
        )
    )

    assert rendered is not None
    subject, html, fmt = rendered
    assert fmt is apprise.NotifyFormat.HTML
    assert subject == "4 new cleanup candidates (16.0 GB reclaimable)"
    assert "Movie &lt;One&gt;" in html
    assert "https://image.tmdb.org/t/p/w342/m1.jpg" in html
    assert "Days since watched &gt; 180" in html
    assert "Show Two" in html and "S01E01-E02" in html and "4.0 GB" in html
    assert "192.168.1.5" not in html
    assert "Movie Three" not in html
    assert "and 1 more title" in html
    assert "https://reclaimerr.example.com/#/candidates" in html
    assert "{{" not in html

    # Missing <title> falls back to the caller's notification title
    (tmp_path / "new_cleanup_candidates.html").write_text("<p>{{created_count}}</p>")
    no_title = asyncio.run(
        notifications._compose_email_template(
            setting=setting,
            notification_type=NotificationType.NEW_CLEANUP_CANDIDATES,
            context=context,
            application_url=None,
            recipient=SimpleNamespace(display_name="Alex"),
            fallback_title="New Cleanup Candidates Found",
        )
    )
    assert no_title is not None and no_title[0] == "New Cleanup Candidates Found"

    # Apprise destinations still ignore email templates
    apprise_setting = SimpleNamespace(
        channel=NotificationChannel.APPRISE,
        preferences={"new_cleanup_candidates": {"detail": "template", "max_items": 2}},
    )
    assert (
        asyncio.run(
            notifications._compose_email_template(
                setting=apprise_setting,
                notification_type=NotificationType.NEW_CLEANUP_CANDIDATES,
                context=context,
                application_url=None,
                recipient=None,
            )
        )
        is None
    )


def test_new_cleanup_candidates_accepts_template_detail_preference():
    from backend.models.settings import normalize_notification_preferences

    prefs = normalize_notification_preferences(
        {"new_cleanup_candidates": {"detail": "template", "max_items": 12}}
    )
    assert prefs["new_cleanup_candidates"] == {"detail": "template", "max_items": 12}


@pytest.mark.anyio
async def test_sample_context_includes_movie_and_grouped_tv_episodes():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as db:
        # Series-only DB still supplies real series poster in cleanup preview
        db.add(Series(title="Beta Show", tmdb_id=20, year=2023, poster_url="/s.jpg"))
        await db.commit()
        tv_only = await et.sample_context(db, seed=0, event="new_cleanup_candidates")

        db.add_all(
            [
                Movie(title="Alpha Film", tmdb_id=10, year=2020, poster_url="/m1.jpg"),
                Movie(title="Gamma Film", tmdb_id=11, year=2021, poster_url="/m2.jpg"),
            ]
        )
        await db.commit()
        ctx_first = await et.sample_context(db, seed=0, event="new_cleanup_candidates")
        ctx_wrap = await et.sample_context(db, seed=1, event="new_cleanup_candidates")
    await engine.dispose()

    tv_items = et.build_items(tv_only)
    assert any(
        i["title"] == "Beta Show"
        and i["scope"] == "S01E01-E03"
        and i["poster_url"] == "https://image.tmdb.org/t/p/w342/s.jpg"
        for i in tv_items
    )

    items_first = et.build_items(ctx_first)
    items_wrap = et.build_items(ctx_wrap)
    assert len(items_first) == 3 and len(items_wrap) == 3
    assert {i["title"] for i in items_wrap} == {"Alpha Film", "Gamma Film", "Beta Show"}
    assert ctx_first["extra_count"] == 2


@pytest.mark.anyio
@pytest.mark.parametrize(
    "poster_base",
    ["https://image.tmdb.org/t/p/w342", "https://img.example.com/tmdb"],
    ids=["tmdb", "custom-proxy"],
)
async def test_build_cleanup_context_end_to_end_sanitizes_posters(
    monkeypatch, tmp_path, poster_base
):
    from contextlib import asynccontextmanager

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    @asynccontextmanager
    async def fake_async_db():
        async with factory() as session:
            yield session

    async with factory() as db:
        movie = Movie(
            title="Public Poster Film",
            tmdb_id=101,
            year=2020,
            poster_url="/tmdb_movie.jpg",
        )
        show = Series(
            title="Private Poster Show",
            tmdb_id=202,
            year=2023,
            poster_url="http://192.168.1.5:8096/Items/1/Primary",
        )
        db.add_all([movie, show])
        await db.flush()
        season = Season(series_id=show.id, season_number=1)
        db.add(season)
        await db.flush()
        ep1 = Episode(season_id=season.id, episode_number=1)
        ep2 = Episode(season_id=season.id, episode_number=2)
        db.add_all([ep1, ep2])
        await db.flush()
        c1 = ReclaimCandidate(
            media_type=MediaType.MOVIE,
            movie_id=movie.id,
            matched_rule_ids=[1],
            matched_criteria={},
            reason="Old",
            estimated_space_bytes=8 * 1024**3,
            reason_data=[{"text": "Old"}],
        )
        c2 = ReclaimCandidate(
            media_type=MediaType.SERIES,
            series_id=show.id,
            season_id=season.id,
            episode_id=ep1.id,
            matched_rule_ids=[1],
            matched_criteria={},
            reason="Unwatched",
            estimated_space_bytes=2 * 1024**3,
            reason_data=[{"text": "Unwatched"}],
        )
        c3 = ReclaimCandidate(
            media_type=MediaType.SERIES,
            series_id=show.id,
            season_id=season.id,
            episode_id=ep2.id,
            matched_rule_ids=[1],
            matched_criteria={},
            reason="Unwatched",
            estimated_space_bytes=2 * 1024**3,
            reason_data=[{"text": "Unwatched"}],
        )
        db.add_all([c1, c2, c3])
        await db.commit()
        ids = [c1.id, c2.id, c3.id]

    monkeypatch.setattr(notifications, "async_db", fake_async_db)
    monkeypatch.setattr(et, "template_dir", lambda: tmp_path)
    monkeypatch.setattr(et.settings, "email_poster_base_url", poster_base)
    context = await notifications.build_cleanup_notification_context(ids)
    await engine.dispose()

    # Private media-server URLs must never leak into the shared context/JSON payload
    for cand in context["candidates"]:
        assert "192.168.1.5" not in str(cand.get("poster_path") or "")

    (tmp_path / "new_cleanup_candidates.html").write_text(
        (EXAMPLES / "new_cleanup_candidates.html").read_text(encoding="utf-8")
    )
    setting = SimpleNamespace(
        channel=NotificationChannel.SYSTEM_EMAIL,
        preferences={"new_cleanup_candidates": {"detail": "template", "max_items": 5}},
    )
    rendered = await notifications._compose_email_template(
        setting=setting,
        notification_type=NotificationType.NEW_CLEANUP_CANDIDATES,
        context=context,
        application_url="https://reclaimerr.example.com/",
        recipient=SimpleNamespace(display_name="Alex"),
        fallback_title="New Cleanup Candidates Found",
    )
    assert rendered is not None
    subject, html, _ = rendered
    assert subject == "3 new cleanup candidates (12.0 GB reclaimable)"
    assert f"{poster_base}/tmdb_movie.jpg" in html
    assert "Private Poster Show" in html and "S01E01-E02" in html
    assert "192.168.1.5" not in html


@pytest.mark.anyio
async def test_new_cleanup_candidates_delivery_limit_escaping_and_fallback(
    monkeypatch, tmp_path
):
    from contextlib import asynccontextmanager

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    @asynccontextmanager
    async def fake_async_db():
        async with factory() as session:
            yield session

    async with factory() as db:
        admin = User(
            username="admin",
            password_hash="h",
            role=UserRole.ADMIN,
            email="admin@example.com",
            is_active=True,
        )
        db.add(admin)
        await db.flush()
        db.add(
            SMTPSettings(
                enabled=True,
                host="smtp.example.com",
                port=587,
                security="starttls",
                from_address="reclaimerr@example.com",
                from_name="Reclaimerr",
            )
        )
        db.add(
            NotificationSetting(
                user_id=admin.id,
                enabled=True,
                name="Email",
                channel=NotificationChannel.SYSTEM_EMAIL,
                new_cleanup_candidates=True,
                preferences={
                    "new_cleanup_candidates": {"detail": "template", "max_items": 2}
                },
            )
        )
        await db.commit()

    delivered: list[dict[str, object]] = []

    async def fake_send_notification(**kwargs):
        delivered.append(kwargs)
        return True

    monkeypatch.setattr(notifications, "async_db", fake_async_db)
    monkeypatch.setattr(notifications, "send_notification", fake_send_notification)
    monkeypatch.setattr(et, "template_dir", lambda: tmp_path)

    context = {
        "created_count": 4,
        "total_reclaimable_bytes": 16 * 1024**3,
        "candidates": [
            {
                "media_type": "movie",
                "media_id": 1,
                "media_title": "<script>Bad & Title</script>",
                "media_year": 2021,
                "poster_path": None,
                "estimated_space_bytes": 10 * 1024**3,
                "reasons": [{"short": ["Old"], "full": ["Days > 180 & unwatched"]}],
            },
            {
                "media_type": "series",
                "media_id": 2,
                "media_title": "Grouped Show",
                "media_year": 2022,
                "poster_path": "/show.jpg",
                "season_number": 1,
                "episode_number": 1,
                "estimated_space_bytes": 2 * 1024**3,
                "reasons": [{"short": ["Unwatched"], "full": ["Unwatched 1"]}],
            },
            {
                "media_type": "series",
                "media_id": 2,
                "media_title": "Grouped Show",
                "media_year": 2022,
                "poster_path": "/show.jpg",
                "season_number": 1,
                "episode_number": 2,
                "estimated_space_bytes": 2 * 1024**3,
                "reasons": [{"short": ["Unwatched"], "full": ["Unwatched 2"]}],
            },
            {
                "media_type": "movie",
                "media_id": 3,
                "media_title": "Trimmed Movie",
                "media_year": 2015,
                "poster_path": "/trimmed.jpg",
                "estimated_space_bytes": 2 * 1024**3,
                "reasons": [],
            },
        ],
    }

    # 1. With a saved template: HTML format, escaping, missing poster handled, max_items=2
    template_path = tmp_path / "new_cleanup_candidates.html"
    template_path.write_text(
        (EXAMPLES / "new_cleanup_candidates.html").read_text(encoding="utf-8")
    )
    result = await notifications.notify_all_users(
        notification_type=NotificationType.NEW_CLEANUP_CANDIDATES,
        title="New Cleanup Candidates Found",
        message="There are 4 new cleanup candidates",
        context=context,
    )
    assert result == {"sent": 1, "failed": 0}
    assert len(delivered) == 1
    first = delivered[0]
    assert first["body_format"] is apprise.NotifyFormat.HTML
    html_body = str(first["message"])
    assert "&lt;script&gt;Bad &amp; Title&lt;/script&gt;" in html_body
    assert "<script>" not in html_body
    assert "Days &gt; 180 &amp; unwatched" in html_body
    assert "Grouped Show" in html_body and "S01E01-E02" in html_body
    assert "https://image.tmdb.org/t/p/w342/show.jpg" in html_body
    assert "Trimmed Movie" not in html_body
    assert "and 1 more title" in html_body

    # 2. Use for everyone overrides a non-template dropdown while keeping max_items
    async with factory() as db:
        row = (await db.execute(select(NotificationSetting))).scalars().one()
        row.preferences = {
            "new_cleanup_candidates": {"detail": "top_n_summary", "max_items": 1}
        }
        await db.commit()
    et.set_event_for_everyone("new_cleanup_candidates", True)
    delivered.clear()
    forced = await notifications.notify_all_users(
        notification_type=NotificationType.NEW_CLEANUP_CANDIDATES,
        title="New Cleanup Candidates Found",
        message="There are 4 new cleanup candidates",
        context=context,
    )
    assert forced == {"sent": 1, "failed": 0}
    assert delivered[0]["body_format"] is apprise.NotifyFormat.HTML
    forced_html = str(delivered[0]["message"])
    assert "&lt;script&gt;Bad &amp; Title&lt;/script&gt;" in forced_html
    assert "Grouped Show" not in forced_html
    assert "and 2 more titles" in forced_html
    et.set_event_for_everyone("new_cleanup_candidates", False)

    # 3. Without a saved template: falls back to the default Markdown digest
    async with factory() as db:
        row = (await db.execute(select(NotificationSetting))).scalars().one()
        row.preferences = {
            "new_cleanup_candidates": {"detail": "template", "max_items": 2}
        }
        await db.commit()
    template_path.unlink()
    delivered.clear()
    fallback = await notifications.notify_all_users(
        notification_type=NotificationType.NEW_CLEANUP_CANDIDATES,
        title="New Cleanup Candidates Found",
        message="There are 4 new cleanup candidates",
        context=context,
    )
    await engine.dispose()

    assert fallback == {"sent": 1, "failed": 0}
    assert len(delivered) == 1
    second = delivered[0]
    assert second["body_format"] is apprise.NotifyFormat.MARKDOWN
    md_body = str(second["message"])
    assert "reclaimable" in md_body
    assert "Grouped Show" in md_body
    assert "Trimmed Movie" not in md_body
    assert "and 1 more title" in md_body
