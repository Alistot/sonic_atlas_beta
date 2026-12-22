"""架构审计 G14：外部 provider 层加固。

覆盖三件事（全部只 mock HTTP 层，绝不真实联网）：
1. Spotify token 401 后刷新缓存 token 并重试一次；
2. iTunes / Discogs / Spotify 请求遇 429 时按 Retry-After（上限 2s）等待后重试一次；
3. provider_status() 不再硬编码失真，musicbrainz 可用性可通过参数传入。
"""
from __future__ import annotations

import httpx
import pytest

from src import config
from src.music import providers
from src.music.providers import (
    DiscogsProvider,
    ITunesProvider,
    ProviderError,
    SpotifyProvider,
    provider_status,
)


# ---------- mock 基础设施 ----------

class FakeResponse:
    """httpx.Response 的最小替身。status_code / headers / json() 三件套。"""

    def __init__(self, status_code: int = 200, payload: dict | None = None,
                 headers: dict | None = None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.headers = headers or {}

    def json(self) -> dict:
        return self._payload


def patch_sleep(monkeypatch) -> list[float]:
    """把 time.sleep 换成记录器，避免测试真实等待；返回 sleep 序列。"""
    slept: list[float] = []
    monkeypatch.setattr(providers.time, "sleep", lambda s: slept.append(s))
    return slept


# ---------- 1. Spotify token 401 刷新 ----------

def test_spotify_401_refreshes_token_and_retries_once(monkeypatch):
    """请求 401 后必须清空缓存 token、重新鉴权并重试一次，最终成功。"""
    sp = SpotifyProvider(client_id="cid", client_secret="csecret")
    tokens = iter(["token-1", "token-2"])
    auth_calls: list[dict] = []

    def fake_post_form(url, data, headers=None, timeout=providers.TIMEOUT):
        auth_calls.append(data)
        return {"access_token": next(tokens)}

    search_payloads = [FakeResponse(401), FakeResponse(200, {
        "albums": {"items": [{"id": "alb1", "name": "Ok Album",
                              "album_type": "album", "artists": [{"name": "A"}]}]}})]
    seen_auth: list[str] = []

    def fake_get(url, params=None, headers=None, timeout=None, follow_redirects=False):
        seen_auth.append((headers or {}).get("Authorization", ""))
        resp = search_payloads.pop(0)
        if resp.status_code == 401:
            raise providers.ProviderHTTPError("HTTP 401", status_code=401, headers={})
        return resp

    monkeypatch.setattr(providers, "http_post_form", fake_post_form)
    monkeypatch.setattr(providers.httpx, "get", fake_get)

    out = sp.search("Some Album", "A")
    assert [c.external_id for c in out] == ["alb1"]
    # 鉴权两次（旧 token 失效后重取），第一次用旧 token、第二次用新 token
    assert len(auth_calls) == 2
    assert seen_auth[0] == "Bearer token-1"
    assert seen_auth[1] == "Bearer token-2"


def test_spotify_401_retry_only_once_then_providererror(monkeypatch):
    """刷新重试后仍 401 → 按 ProviderError 失败，不进入刷新死循环。"""
    sp = SpotifyProvider(client_id="cid", client_secret="csecret")
    auth_calls: list[dict] = []

    def fake_post_form(url, data, headers=None, timeout=providers.TIMEOUT):
        auth_calls.append(data)
        return {"access_token": f"token-{len(auth_calls)}"}

    def fake_get(url, params=None, headers=None, timeout=None, follow_redirects=False):
        raise providers.ProviderHTTPError("HTTP 401", status_code=401, headers={})

    monkeypatch.setattr(providers, "http_post_form", fake_post_form)
    monkeypatch.setattr(providers.httpx, "get", fake_get)

    with pytest.raises(ProviderError):
        sp.search("X")
    # 旧 token 1 次 + 刷新后重试 1 次 = 恰好 2 次请求、2 次鉴权
    assert len(auth_calls) == 2


def test_spotify_non_401_error_does_not_refresh(monkeypatch):
    """非 401（如 500）不得触发 token 刷新，直接按 ProviderError 失败。"""
    sp = SpotifyProvider(client_id="cid", client_secret="csecret")
    auth_calls: list[dict] = []

    def fake_post_form(url, data, headers=None, timeout=providers.TIMEOUT):
        auth_calls.append(data)
        return {"access_token": "token-1"}

    def fake_get(url, params=None, headers=None, timeout=None, follow_redirects=False):
        raise providers.ProviderHTTPError("HTTP 500", status_code=500, headers={})

    monkeypatch.setattr(providers, "http_post_form", fake_post_form)
    monkeypatch.setattr(providers.httpx, "get", fake_get)

    with pytest.raises(ProviderError):
        sp.search("X")
    assert len(auth_calls) == 1  # 只鉴权一次，没有刷新


def test_spotify_album_401_refreshes_and_succeeds(monkeypatch):
    """album 详情请求 401 后同样走刷新重试。"""
    sp = SpotifyProvider(client_id="cid", client_secret="csecret")
    tokens = iter(["t1", "t2"])

    def fake_post_form(url, data, headers=None, timeout=providers.TIMEOUT):
        return {"access_token": next(tokens)}

    payloads = [FakeResponse(401), FakeResponse(200, {
        "id": "alb9", "name": "Detail", "album_type": "album",
        "tracks": {"items": [{"disc_number": 1, "track_number": 1,
                              "name": "Song", "duration_ms": 1000, "id": "s1"}]}})]

    def fake_get(url, params=None, headers=None, timeout=None, follow_redirects=False):
        resp = payloads.pop(0)
        if resp.status_code == 401:
            raise providers.ProviderHTTPError("HTTP 401", status_code=401, headers={})
        return resp

    monkeypatch.setattr(providers, "http_post_form", fake_post_form)
    monkeypatch.setattr(providers.httpx, "get", fake_get)

    got = sp.album("alb9")
    assert got is not None and got["candidate"].external_id == "alb9"
    assert got["tracks"][0]["title"] == "Song"


# ---------- 2. 429 / Retry-After ----------

def _patch_429_flow(monkeypatch, payloads, fake_sleep=True):
    """把 httpx.get 换成按序吐 payloads 的假实现，返回 sleep 记录器。"""
    slept = patch_sleep(monkeypatch) if fake_sleep else []

    def fake_get(url, params=None, headers=None, timeout=None, follow_redirects=False):
        return payloads.pop(0)  # 429 分支交给真实 http_get_json 处理

    monkeypatch.setattr(providers.httpx, "get", fake_get)
    return slept


def test_itunes_search_429_waits_retry_after_and_succeeds(monkeypatch):
    """iTunes search 429 → 读 Retry-After（上限 2s）等待后重试一次。"""
    payloads = [FakeResponse(429, headers={"Retry-After": "1"}),
                FakeResponse(200, {"results": [{
                    "wrapperType": "collection", "collectionId": 42,
                    "collectionName": "Back Album", "artistName": "B",
                    "trackCount": 10}]})]
    slept = _patch_429_flow(monkeypatch, payloads)

    out = ITunesProvider().search("Back Album", "B")
    assert [c.external_id for c in out] == ["42"]
    assert slept == [1.0]  # 等了 Retry-After 指示的 1 秒
    assert len(payloads) == 0  # 恰好重试了一次


def test_itunes_album_429_retry_after_capped_at_2s(monkeypatch):
    """Retry-After=99 超上限，必须被压到 2 秒，防长阻塞。"""
    payloads = [FakeResponse(429, headers={"Retry-After": "99"}),
                FakeResponse(200, {"results": [
                    {"wrapperType": "collection", "collectionId": 7,
                     "collectionName": "Capped", "trackCount": 3},
                    {"wrapperType": "track", "collectionId": 7, "trackName": "S1",
                     "trackNumber": 1, "trackTimeMillis": 1000, "trackId": "s1"}]})]
    slept = _patch_429_flow(monkeypatch, payloads)

    got = ITunesProvider().album("7")
    assert got is not None and got["candidate"].external_id == "7"
    assert slept == [2.0]


def test_discogs_search_429_retry_once_then_providererror(monkeypatch):
    """Discogs 60/min 配额同理：重试一次仍 429 → ProviderError（语义不变）。"""
    payloads = [FakeResponse(429, headers={"Retry-After": "2"}),
                FakeResponse(429, headers={"Retry-After": "2"})]
    slept = _patch_429_flow(monkeypatch, payloads)

    with pytest.raises(ProviderError):
        DiscogsProvider(token="tok").search("X")
    assert slept == [2.0]


def test_spotify_search_429_retry_once_then_providererror(monkeypatch):
    payloads = [FakeResponse(429, headers={"Retry-After": "0"}),
                FakeResponse(429, headers={"Retry-After": "0"})]
    slept = _patch_429_flow(monkeypatch, payloads)

    def fake_post_form(url, data, headers=None, timeout=providers.TIMEOUT):
        return {"access_token": "tok"}

    monkeypatch.setattr(providers, "http_post_form", fake_post_form)
    with pytest.raises(ProviderError):
        SpotifyProvider(client_id="cid", client_secret="cs").search("X")
    assert slept == [0.0]


def test_429_without_retry_after_uses_small_default(monkeypatch):
    """没有 Retry-After 头时也要重试一次，等待取一个短的默认值（<2s）。"""
    payloads = [FakeResponse(429), FakeResponse(200, {"results": []})]
    slept = _patch_429_flow(monkeypatch, payloads)

    out = ITunesProvider().search("No Header")
    assert out == []
    assert len(slept) == 1 and 0 < slept[0] <= 2.0


# ---------- 3. provider_status 真实状态 ----------

def test_provider_status_reflects_keys(monkeypatch):
    """Discogs/Spotify 按密钥存在与否报告，iTunes 恒 True（免密钥兜底）。"""
    monkeypatch.setattr(config, "DISCOGS_TOKEN", "")
    monkeypatch.setattr(config, "SPOTIFY_CLIENT_ID", "")
    monkeypatch.setattr(config, "SPOTIFY_CLIENT_SECRET", "")
    st = provider_status()
    assert st["discogs"] is False and st["spotify"] is False
    assert st["itunes"] is True

    monkeypatch.setattr(config, "DISCOGS_TOKEN", "dtok")
    monkeypatch.setattr(config, "SPOTIFY_CLIENT_ID", "cid")
    monkeypatch.setattr(config, "SPOTIFY_CLIENT_SECRET", "csec")
    st2 = provider_status()
    assert st2["discogs"] is True and st2["spotify"] is True
    # 与 build_providers 的启用条件一致
    names = [p.name for p in providers.build_providers(None)]
    assert ("discogs" in names) is st2["discogs"]
    assert ("spotify" in names) is st2["spotify"]


def test_provider_status_musicbrainz_param(monkeypatch):
    """传入 mb 可用性时如实反映；未传（无法判断）保持 True 并在 note 说明口径。"""
    monkeypatch.setattr(config, "DISCOGS_TOKEN", "")
    monkeypatch.setattr(config, "SPOTIFY_CLIENT_ID", "")

    st = provider_status(mb_available=False)
    assert st["musicbrainz"] is False
    st2 = provider_status(mb_available=True)
    assert st2["musicbrainz"] is True

    st3 = provider_status()
    assert st3["musicbrainz"] is True
    assert "口径" in st3["note"]


def test_provider_status_shape_unchanged(monkeypatch):
    """无参调用必须继续工作，键集合与现有 /api/health 消费方兼容。"""
    monkeypatch.setattr(config, "DISCOGS_TOKEN", "t")
    monkeypatch.setattr(config, "SPOTIFY_CLIENT_ID", "i")
    monkeypatch.setattr(config, "SPOTIFY_CLIENT_SECRET", "s")
    st = provider_status()
    assert set(st) >= {"musicbrainz", "itunes", "discogs", "spotify", "note"}
    assert isinstance(st["note"], str) and st["note"]
