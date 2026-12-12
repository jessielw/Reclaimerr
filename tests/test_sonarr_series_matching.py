from __future__ import annotations

import pytest

from backend.tasks.sync import match_sonarr_series

BY_TMDB = {100: 1}
BY_TVDB = {"555": 1, "777": 2}
TVDB_OF = {1: "555", 2: "777"}


def _match(tmdb, tvdb, by_tmdb=BY_TMDB, by_tvdb=BY_TVDB, tvdb_of=TVDB_OF):
    return match_sonarr_series(tmdb, tvdb, by_tmdb, by_tvdb, tvdb_of)


def test_tmdb_and_tvdb_agree() -> None:
    assert _match(100, 555) == 1


def test_tmdb_collision_with_different_tvdb_is_not_a_match() -> None:
    # A second show filed under the same TMDB id must not attach to series 1.
    assert _match(100, 999) is None


def test_tmdb_collision_resolves_to_the_show_with_that_tvdb() -> None:
    assert _match(100, 777) == 2


@pytest.mark.parametrize(
    "tmdb,tvdb,tvdb_of,expected",
    [
        (100, None, TVDB_OF, 1),  # Sonarr has no tvdb: trust tmdb
        (100, 0, TVDB_OF, 1),
        (100, 999, {}, 1),  # local series has no tvdb: trust tmdb
    ],
)
def test_missing_tvdb_falls_back_to_tmdb(tmdb, tvdb, tvdb_of, expected) -> None:
    assert _match(tmdb, tvdb, tvdb_of=tvdb_of) == expected


def test_sonarr_without_tmdb_matches_by_tvdb() -> None:
    assert _match(0, 555) == 1
    assert _match(None, 777) == 2


def test_nothing_known_is_unmatched() -> None:
    assert _match(0, 0) is None
    assert _match(404, 404) is None
