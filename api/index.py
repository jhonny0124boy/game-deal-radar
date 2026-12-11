"""FastAPI backend for Game Deal Radar (Vercel Serverless + Local Dev)."""

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import sys
import time
from typing import Any

ROOT_DIR = str(Path(__file__).resolve().parents[1])
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from fastapi import APIRouter, Cookie, Depends, FastAPI, HTTPException, Query, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from src.game_radar.auth import (
    COOKIE_NAME,
    SESSION_TTL_SECONDS,
    create_session_token,
    is_valid_session,
    require_admin,
    require_admin_or_sync_token,
    verify_password,
)

from src.game_radar.cloud_storage import CloudStorage
from src.game_radar.fetchers import (
    _enrich_historical_lows_only,
    fetch_deals_for_game,
    fetch_epic_free_games,
    fetch_steam_store_infinite,
    fetch_usd_to_twd_rate,
    search_steam_candidates,
)

app = FastAPI(title="Game Deal Radar API", version="2.0.0")
router = APIRouter()
storage = CloudStorage()


class WatchlistPayload(BaseModel):
    title: str
    enabled: bool = True


class LoginPayload(BaseModel):
    password: str


@router.get("/auth/status")
def auth_status(admin_session: str | None = Cookie(default=None)) -> dict[str, bool]:
    configured = bool(os.getenv("ADMIN_PASSWORD_HASH") and os.getenv("SESSION_SECRET"))
    return {
        "authenticated": is_valid_session(admin_session),
        "auth_configured": configured,
    }


@router.post("/auth/login")
def auth_login(payload: LoginPayload, response: Response) -> dict[str, bool]:
    encoded_hash = os.getenv("ADMIN_PASSWORD_HASH") or ""
    if not encoded_hash or not os.getenv("SESSION_SECRET"):
        raise HTTPException(status_code=503, detail="管理員登入尚未在伺服器設定")

    if not verify_password(payload.password, encoded_hash):
        time.sleep(0.4)
        raise HTTPException(status_code=401, detail="密碼錯誤")

    token = create_session_token()
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        httponly=True,
        secure=bool(os.getenv("VERCEL")),
        samesite="lax",
        path="/",
        max_age=SESSION_TTL_SECONDS,
    )
    return {"authenticated": True}


@router.post("/auth/logout")
def auth_logout(response: Response) -> dict[str, bool]:
    response.delete_cookie(key=COOKIE_NAME, path="/")
    return {"authenticated": False}


@router.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "storage_mode": storage.mode}


AUTO_SYNC_HOURS = 6


def _is_stale(deals: list[dict[str, Any]], epic_free: list[dict[str, Any]]) -> bool:
    timestamps = [x.get("fetched_at") for x in (deals + epic_free) if x.get("fetched_at")]
    if not timestamps:
        return True
    try:
        latest_dt = datetime.fromisoformat(max(timestamps).replace("Z", "+00:00"))
        if latest_dt.tzinfo is None:
            latest_dt = latest_dt.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc) - latest_dt > timedelta(hours=AUTO_SYNC_HOURS)
    except Exception:
        return False


@router.get("/bootstrap")
def bootstrap() -> dict[str, Any]:
    fx_rate = fetch_usd_to_twd_rate()
    watchlist = storage.get_watchlist()
    active_titles = {w["title"] for w in watchlist if w.get("enabled", True)}
    deals = [
        d
        for d in storage.get_latest_deals()
        if d["store"] == "Steam" and d["query_title"] in active_titles
    ]
    epic_free = storage.get_epic_free_games()

    if _is_stale(deals, epic_free):
        try:
            sync_all()
            deals = [
                d
                for d in storage.get_latest_deals()
                if d["store"] == "Steam" and d["query_title"] in active_titles
            ]
            epic_free = storage.get_epic_free_games()
        except Exception:
            pass

    seen_queries = {d["query_title"] for d in deals}
    for w in watchlist:
        if w.get("enabled", True) and w["title"] not in seen_queries:
            deals.append(
                {
                    "query_title": w["title"],
                    "matched_title": w["title"],
                    "store": "Steam",
                    "current_price_usd": 0.0,
                    "normal_price_usd": 0.0,
                    "historical_low_usd": None,
                    "discount_pct": 0,
                    "deal_url": f"https://store.steampowered.com/search/?term={w['title']}",
                    "thumb_url": None,
                    "fetched_at": "",
                }
            )
    return {
        "fx_rate": fx_rate,
        "storage_mode": storage.mode,
        "watchlist": watchlist,
        "deals": deals,
        "epic_free": epic_free,
    }


@router.post("/sync", dependencies=[Depends(require_admin_or_sync_token)])
def sync_all() -> dict[str, Any]:
    watchlist = storage.get_watchlist()
    all_snapshots = []
    for item in watchlist:
        if not item.get("enabled", True):
            continue
        try:
            all_snapshots.extend(fetch_deals_for_game(item["title"]))
        except Exception:
            continue

    saved_deals = storage.insert_price_snapshots(all_snapshots)
    epic_free = fetch_epic_free_games()
    saved_free = storage.replace_epic_free_games(epic_free)
    return {
        "deals_saved": saved_deals,
        "epic_free_saved": saved_free,
        "storage_mode": storage.mode,
    }


@router.get("/cron-sync", dependencies=[Depends(require_admin_or_sync_token)])
def cron_sync() -> dict[str, Any]:
    """GET endpoint for Vercel Native Cron Jobs."""
    return sync_all()


@router.post("/watchlist", dependencies=[Depends(require_admin)])
def add_or_update_watchlist(payload: WatchlistPayload) -> dict[str, Any]:
    title = payload.title.strip()
    if not title:
        raise HTTPException(status_code=400, detail="遊戲名稱不可為空")
    storage.upsert_watchlist_item(title, enabled=payload.enabled)
    synced = 0
    if payload.enabled:
        try:
            snaps = fetch_deals_for_game(title)
            synced = storage.insert_price_snapshots(snaps)
        except Exception:
            synced = 0
    return {"status": "ok", "title": title, "synced": synced}


@router.delete("/watchlist", dependencies=[Depends(require_admin)])
def remove_watchlist(title: str = Query(..., min_length=1)) -> dict[str, str]:
    storage.delete_watchlist_item(title)
    return {"status": "deleted", "title": title}


TW_TZ = timezone(timedelta(hours=8))


def _to_tw_time_str(iso_str: str) -> str:
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        return dt.astimezone(TW_TZ).strftime("%m/%d %H:%M")
    except Exception:
        return iso_str[:16].replace("T", " ")


@router.get("/history")
def price_history(title: str = Query(..., min_length=1)) -> dict[str, Any]:
    fx_rate = fetch_usd_to_twd_rate()
    rows = storage.get_price_history(title, store="Steam")
    return {
        "title": title,
        "fx_rate": fx_rate,
        "points": [
            {
                "time": _to_tw_time_str(r["fetched_at"]),
                "price_twd": round(float(r["current_price_usd"]) * fx_rate),
                "discount_pct": r.get("discount_pct", 0),
            }
            for r in rows
        ],
    }


@router.get("/search")
def search_games(q: str = Query(..., min_length=1)) -> dict[str, Any]:
    return {"items": search_steam_candidates(q, limit=5)}


def _attach_historical_lows(items: list[dict[str, Any]]) -> bool:
    """Attach clamped historical_low_twd and is_hist_low to top paid items. Returns True if any enriched."""
    paid_ids = [x["id"] for x in items if (x.get("final_price_twd") or 0) > 0][:16]
    if not paid_ids:
        return False
    fx_rate = fetch_usd_to_twd_rate()
    lows = _enrich_historical_lows_only(paid_ids, fx_rate)
    enriched_any = False
    for x in items:
        hist_raw = lows.get(x["id"])
        if hist_raw is not None and x.get("final_price_twd"):
            hist_twd = min(hist_raw, x["final_price_twd"])
            x["historical_low_twd"] = hist_twd
            x["is_hist_low"] = x["final_price_twd"] <= hist_twd + 5
            enriched_any = True
    return enriched_any


@router.get("/charts/top-sellers")
def charts_top_sellers(response: Response, page: int = Query(0, ge=0)) -> dict[str, Any]:
    all_items = fetch_steam_store_infinite(limit=100, page=0, filter_mode="topsellers")
    start = page * 8
    items = all_items[start : start + 8]
    ok = _attach_historical_lows(items)
    response.headers["Cache-Control"] = "public, s-maxage=300, stale-while-revalidate=900" if ok else "no-store"
    return {"page": page, "items": items}


@router.get("/charts/specials")
def charts_specials(
    response: Response,
    page: int = Query(0, ge=0),
    sort: str = Query("default"),
    desc: bool = Query(True),
    genre: str = Query("all"),
) -> dict[str, Any]:
    global_start = page * 8
    block_page = global_start // 48
    offset = global_start % 48
    block_items = fetch_steam_store_infinite(
        limit=48,
        page=block_page,
        specials=True,
        genre=genre,
        sort=sort,
    )
    items = block_items[offset : offset + 8]
    ok = _attach_historical_lows(items)
    response.headers["Cache-Control"] = "public, s-maxage=300, stale-while-revalidate=900" if ok else "no-store"
    return {"page": page, "sort": sort, "desc": desc, "genre": genre, "items": items}


# Mount under both /api and root so local dev and Vercel rewrites both resolve cleanly
app.include_router(router, prefix="/api")
app.include_router(router)


# Local development static serving (Vercel CDN serves public/ automatically)
PUBLIC_DIR = Path(__file__).resolve().parents[1] / "public"
if not os.getenv("VERCEL") and PUBLIC_DIR.exists():
    @app.get("/")
    def serve_index() -> FileResponse:
        return FileResponse(PUBLIC_DIR / "index.html")

    app.mount("/", StaticFiles(directory=str(PUBLIC_DIR)), name="public")
