from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

TMDB_API_URL = "https://api.themoviedb.org/3"


@dataclass(frozen=True)
class SeriesSearchResult:
    tmdb_id: int
    name: str
    original_name: str
    first_air_date: str
    overview: str
    poster_url: str

    @property
    def slug(self) -> str:
        base = self.original_name or self.name
        chars = []
        previous_dash = False
        for char in base.lower():
            if char.isascii() and char.isalnum():
                chars.append(char)
                previous_dash = False
            elif not previous_dash:
                chars.append("-")
                previous_dash = True
        return "".join(chars).strip("-") or f"tmdb-{self.tmdb_id}"


def _tmdb_get(
    url: str,
    *,
    token: str,
    proxy: str = "",
    params: dict[str, str] | None = None,
    timeout: int = 20,
    follow_redirects: bool = False,
) -> httpx.Response:
    headers = {"Authorization": f"Bearer {token}"}
    kwargs: dict[str, Any] = {
        "params": params,
        "headers": headers,
        "timeout": timeout,
        "follow_redirects": follow_redirects,
        "trust_env": False,
    }
    try:
        return httpx.get(url, **kwargs)
    except httpx.TransportError:
        if not proxy:
            raise
    try:
        return httpx.get(url, **kwargs, proxy=proxy)
    except ValueError as exc:
        raise RuntimeError("TMDB_PROXY 配置无效,代理地址必须包含 http:// 或 https://") from exc


def _parse_result(item: dict[str, Any]) -> SeriesSearchResult:
    poster_path = str(item.get("poster_path") or "")
    return SeriesSearchResult(
        tmdb_id=int(item.get("id") or 0),
        name=str(item.get("name") or ""),
        original_name=str(item.get("original_name") or ""),
        first_air_date=str(item.get("first_air_date") or ""),
        overview=str(item.get("overview") or ""),
        poster_url=(f"https://image.tmdb.org/t/p/w342{poster_path}" if poster_path else ""),
    )


def search_tv_series(
    query: str, token: str, *, limit: int = 8, proxy: str = ""
) -> list[SeriesSearchResult]:
    clean = query.strip()
    if not clean:
        return []
    if not token:
        raise RuntimeError("未配置 TMDB_API_TOKEN")
    results: list[SeriesSearchResult] = []
    seen: set[int] = set()
    for language in ("zh-CN", "en-US"):
        response = _tmdb_get(
            f"{TMDB_API_URL}/search/tv",
            token=token,
            proxy=proxy,
            params={"query": clean, "include_adult": "false", "language": language},
        )
        response.raise_for_status()
        payload = response.json()
        for item in payload.get("results", []):
            if not isinstance(item, dict):
                continue
            parsed = _parse_result(item)
            if parsed.tmdb_id and parsed.tmdb_id not in seen:
                seen.add(parsed.tmdb_id)
                results.append(parsed)
            if len(results) >= limit:
                return results
    return results


def ensure_series_poster(tmdb_id: int, token: str, cache_dir: Path, proxy: str = "") -> Path:
    cache_dir.mkdir(parents=True, exist_ok=True)
    target = cache_dir / f"{tmdb_id}.jpg"
    if target.exists() and target.stat().st_size > 10_000:
        return target
    if not token:
        raise RuntimeError("未配置 TMDB_API_TOKEN")
    detail = _tmdb_get(
        f"{TMDB_API_URL}/tv/{tmdb_id}",
        token=token,
        proxy=proxy,
        params={"language": "zh-CN"},
    )
    detail.raise_for_status()
    try:
        payload = detail.json()
    except ValueError as exc:
        raise RuntimeError(f"TMDB {tmdb_id} 返回了无效剧集数据") from exc
    if not isinstance(payload, dict):
        raise RuntimeError(f"TMDB {tmdb_id} 返回了无效剧集数据")
    poster_path = str(payload.get("poster_path") or "")
    if not poster_path:
        raise RuntimeError(f"TMDB {tmdb_id} 没有剧集海报")
    image = _tmdb_get(
        f"https://image.tmdb.org/t/p/w780{poster_path}",
        token=token,
        proxy=proxy,
        timeout=30,
        follow_redirects=True,
    )
    image.raise_for_status()
    target.write_bytes(image.content)
    if target.stat().st_size <= 10_000:
        target.unlink(missing_ok=True)
        raise RuntimeError(f"TMDB {tmdb_id} 海报下载内容无效")
    return target
