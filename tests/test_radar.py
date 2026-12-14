"""Offline unit tests for Game Deal Radar (Vercel + FastAPI + CloudStorage)."""

from pathlib import Path

from src.game_radar.auth import create_session_token, hash_password, is_valid_session, verify_password
from src.game_radar.cloud_storage import CloudStorage
from src.game_radar.fetchers import (
    _parse_twd_int,
    get_cached_historical_lows,
    parse_cheapshark_deals,
    parse_epic_free_payload,
    resolve_steam_tag_ids,
    translate_steam_rating,
)


def test_parse_epic_free_payload() -> None:
    fake_payload = {
        "data": {
            "Catalog": {
                "searchStore": {
                    "elements": [
                        {
                            "title": "Demo Free Game",
                            "productSlug": "demo-free-game",
                            "keyImages": [{"url": "https://example.com/img.jpg"}],
                            "promotions": {
                                "promotionalOffers": [
                                    {
                                        "promotionalOffers": [
                                            {
                                                "startDate": "2026-11-20T16:00:00.000Z",
                                                "endDate": "2026-11-27T16:00:00.000Z",
                                                "discountSetting": {"discountPercentage": 0},
                                            }
                                        ]
                                    }
                                ]
                            },
                        }
                    ]
                }
            }
        }
    }
    games = parse_epic_free_payload(fake_payload)
    assert len(games) == 1
    assert games[0].title == "Demo Free Game"
    assert games[0].status == "FREE_NOW"


def test_parse_cheapshark_and_cloud_storage_local(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    monkeypatch.delenv("SUPABASE_KEY", raising=False)

    fake_deals = [
        {
            "storeID": "1",
            "title": "Hollow Knight",
            "salePrice": "7.49",
            "normalPrice": "14.99",
            "savings": "50.03",
            "dealID": "abc123",
        }
    ]
    snaps = parse_cheapshark_deals("Hollow Knight", fake_deals, historical_low=7.49)
    assert len(snaps) == 1
    assert translate_steam_rating("Overwhelmingly Positive") == "壓倒性好評"

    store = CloudStorage()
    store.local_path = tmp_path / "test_store.json"
    assert store.insert_price_snapshots(snaps) == 1
    latest = store.get_latest_deals()
    assert len(latest) == 1
    assert latest[0]["store"] == "Steam"
    assert latest[0]["current_price_usd"] == 7.49


def test_resolve_steam_tag_ids_and_parse_twd() -> None:
    assert resolve_steam_tag_ids("all") == ""
    assert resolve_steam_tag_ids("online_coop") == "3843"
    assert resolve_steam_tag_ids("online_coop, horror, online_coop, unknown_tag") == "3843,1667"
    many_tags = "online_coop,coop,party,multiplayer,horror,survival,rpg"
    assert len(resolve_steam_tag_ids(many_tags).split(",")) == 5

    assert _parse_twd_int("NT$ 1,290.00") == 1290
    assert _parse_twd_int("免費遊玩") == 0
    assert _parse_twd_int(None) is None


def test_cached_historical_lows(monkeypatch) -> None:
    import time
    from src.game_radar import fetchers

    monkeypatch.setattr(fetchers, "_HIST_LOW_CACHE", {5589670: (time.time(), 2.5)})
    lows = get_cached_historical_lows([5589670, 9999999, 5589670], fx_rate=32.0)
    assert lows == {5589670: 80}


def test_fetch_deals_prefers_steam_tw_price_and_title(monkeypatch) -> None:
    import httpx
    from src.game_radar import fetchers

    monkeypatch.setattr(
        fetchers,
        "search_steam_game_zh",
        lambda title, timeout=15.0: {
            "id": 3695460,
            "name": "PUKEY GODDESS SHOT TRICK",
            "price": {"final": 9900, "initial": 9900},
        },
    )
    monkeypatch.setattr(fetchers, "fetch_usd_to_twd_rate", lambda: 32.5)

    class _FakeResp:
        def __init__(self, payload):
            self.status_code = 200
            self._payload = payload

        def json(self):
            return self._payload

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, params=None):
            if "deals" in url:
                return _FakeResp(
                    [
                        {
                            "storeID": "1",
                            "title": "Drunken Goddess Reflux",
                            "salePrice": "4.99",
                            "normalPrice": "4.99",
                            "savings": "0",
                            "dealID": "xyz",
                            "gameID": "999",
                        }
                    ]
                )
            return _FakeResp({"cheapestPriceEver": {"price": "4.99"}})

    monkeypatch.setattr(httpx, "Client", _FakeClient)
    snaps = fetchers.fetch_deals_for_game("PUKEY GODDESS SHOT TRICK")
    assert len(snaps) == 1
    assert snaps[0].matched_title == "PUKEY GODDESS SHOT TRICK"
    assert round(snaps[0].current_price_usd * 32.5) == 99
    assert snaps[0].historical_low_usd is not None
    assert round(snaps[0].historical_low_usd * 32.5) == 99
    assert snaps[0].discount_pct == 0
    assert snaps[0].deal_url == "https://store.steampowered.com/app/3695460"


def test_admin_auth_and_write_protection(monkeypatch) -> None:
    monkeypatch.setenv("SESSION_SECRET", "test-secret-key-at-least-32-bytes-long")
    pwd_hash = hash_password("MyStrongPass123!")
    monkeypatch.setenv("ADMIN_PASSWORD_HASH", pwd_hash)

    assert verify_password("MyStrongPass123!", pwd_hash) is True
    assert verify_password("wrong-pass", pwd_hash) is False

    token = create_session_token()
    assert is_valid_session(token) is True
    assert is_valid_session(token + "tampered") is False

    try:
        from fastapi.testclient import TestClient
        from api.index import app
    except ImportError:
        return

    client = TestClient(app)
    boot_res = client.get("/api/bootstrap")
    assert boot_res.status_code == 200
    assert "last_synced_at" in boot_res.json()
    assert client.get("/api/charts/historical-lows?ids=invalid").json() == {"lows": {}}

    # Unauthenticated visitor cannot write or sync
    assert client.post("/api/watchlist", json={"title": "Hades"}).status_code == 401
    assert client.delete("/api/watchlist?title=Hades").status_code == 401
    assert client.post("/api/sync").status_code == 401

    # Wrong password rejected
    assert client.post("/api/auth/login", json={"password": "wrong"}).status_code == 401

    # Correct password sets HttpOnly session cookie
    login_res = client.post("/api/auth/login", json={"password": "MyStrongPass123!"})
    assert login_res.status_code == 200
    assert client.get("/api/auth/status").json()["authenticated"] is True

    # Logout invalidates access
    client.post("/api/auth/logout")
    assert client.post("/api/watchlist", json={"title": "Hades"}).status_code == 401
