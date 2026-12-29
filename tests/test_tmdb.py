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


def test_ensure_series_poster_downloads_and_caches(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    from clipforge.tmdb import ensure_series_poster

    calls: list[str] = []

    class Response:
        def __init__(self, payload: dict[str, object] | None = None, content: bytes = b"") -> None:
            self.payload = payload or {}
            self.content = content

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return self.payload

    def fake_get(url: str, **kwargs: object) -> Response:
        calls.append(url)
        if url.endswith("/tv/111803"):
            return Response({"poster_path": "/poster.jpg"})
        return Response(content=b"x" * 11_000)

    monkeypatch.setattr("clipforge.tmdb.httpx.get", fake_get)

    first = ensure_series_poster(111803, "token-value", tmp_path)
    second = ensure_series_poster(111803, "token-value", tmp_path)

    assert first == second == tmp_path / "111803.jpg"
    assert first.stat().st_size == 11_000
    assert len(calls) == 2


def test_ensure_series_poster_wraps_malformed_detail_payload(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    from clipforge.tmdb import ensure_series_poster

    class Response:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> list[object]:
            return []

    monkeypatch.setattr("clipforge.tmdb.httpx.get", lambda *args, **kwargs: Response())

    with pytest.raises(RuntimeError, match="无效剧集数据"):
        ensure_series_poster(111803, "token-value", tmp_path)


def test_tmdb_poster_falls_back_to_explicit_proxy(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    import httpx

    from clipforge.tmdb import ensure_series_poster

    proxies: list[str | None] = []

    class Response:
        def __init__(self, payload: dict[str, object] | None = None, content: bytes = b"") -> None:
            self.payload = payload or {}
            self.content = content

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return self.payload

    def fake_get(url: str, **kwargs: object) -> Response:
        proxy = kwargs.get("proxy")
        proxies.append(str(proxy) if proxy else None)
        if proxy != "http://squid:3128":
            raise httpx.ConnectError("network unreachable")
        if url.endswith("/tv/111803"):
            return Response({"poster_path": "/poster.jpg"})
        return Response(content=b"x" * 11_000)

    monkeypatch.setattr("clipforge.tmdb.httpx.get", fake_get)

    target = ensure_series_poster(111803, "token-value", tmp_path, proxy="http://squid:3128")

    assert target.exists()
    assert proxies == [None, "http://squid:3128", None, "http://squid:3128"]


def test_invalid_tmdb_proxy_is_runtime_error(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    from clipforge.tmdb import _tmdb_get

    def fake_get(url: str, **kwargs: object) -> object:
        if kwargs.get("proxy"):
            raise ValueError("Unknown scheme for proxy URL")
        raise httpx.ConnectError("network unreachable")

    monkeypatch.setattr("clipforge.tmdb.httpx.get", fake_get)

    credentials = {"token": "token-value"}
    with pytest.raises(RuntimeError, match="TMDB_PROXY 配置无效"):
        _tmdb_get("https://api.themoviedb.org/3/tv/1", **credentials, proxy="bad-proxy")
