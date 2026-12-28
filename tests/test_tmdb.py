import pytest

from clipforge.tmdb import SeriesSearchResult, search_tv_series


class FakeResponse:
    def __init__(self, payload: dict[str, object]) -> None:
        self.payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, object]:
        return self.payload


def test_search_tv_series_uses_bearer_token_and_deduplicates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, object]] = []

    def fake_get(url: str, **kwargs: object) -> FakeResponse:
        calls.append({"url": url, **kwargs})
        return FakeResponse(
            {
                "results": [
                    {
                        "id": 111803,
                        "name": "白莲花度假村",
                        "original_name": "The White Lotus",
                        "first_air_date": "2021-07-11",
                        "overview": "度假村里的事",
                        "poster_path": "/poster.jpg",
                    }
                ]
            }
        )

    monkeypatch.setattr("clipforge.tmdb.httpx.get", fake_get)
    results = search_tv_series("白莲花", "token-value")
    assert len(results) == 1
    assert results[0].tmdb_id == 111803
    assert results[0].slug == "the-white-lotus"
    headers = calls[0]["headers"]
    assert isinstance(headers, dict)
    assert headers["Authorization"] == "Bearer token-value"


def test_series_slug_uses_ascii_fallback_for_non_ascii_title() -> None:
    result = SeriesSearchResult(
        tmdb_id=42,
        name="暗黑荣耀",
        original_name="暗黑荣耀",
        first_air_date="2024-01-01",
        overview="",
        poster_url="",
    )

    assert result.slug == "tmdb-42"


def test_series_slug_discards_non_ascii_characters() -> None:
    result = SeriesSearchResult(
        tmdb_id=42,
        name="test",
        original_name="Aşk 101",
        first_air_date="2024-01-01",
        overview="",
        poster_url="",
    )

    assert result.slug == "a-k-101"
