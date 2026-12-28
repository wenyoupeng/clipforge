import pytest

from clipforge.tmdb import search_tv_series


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
