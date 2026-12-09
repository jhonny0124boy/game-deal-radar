"""FastAPI backend for Game Deal Radar (Vercel Serverless + Local Dev)."""

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import sys
from typing import Any

ROOT_DIR = str(Path(__file__).resolve().parents[1])
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from fastapi import APIRouter, FastAPI, HTTPException, Query, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from src.game_radar.cloud_storage import CloudStorage
from src.game_radar.fetchers import (
    _enrich_app_ratings_and_lows,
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


@router.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "storage_mode": storage.mode}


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
    epic_free = storage.get_epic_free_games()
    return {
        "fx_rate": fx_rate,
        "storage_mode": storage.mode,
        "watchlist": watchlist,
        "deals": deals,
        "epic_free": epic_free,
    }


@router.post("/sync")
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


@router.post("/watchlist")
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


@router.delete("/watchlist")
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


@router.get("/charts/top-sellers")
def charts_top_sellers(response: Response) -> dict[str, Any]:
    items = fetch_steam_store_infinite(limit=100, page=0, filter_mode="topsellers")
    paid_ids = [x["id"] for x in items if (x.get("final_price_twd") or 0) > 0][:16]
    if paid_ids:
        fx_rate = fetch_usd_to_twd_rate()
        lows = _enrich_app_ratings_and_lows(paid_ids, fx_rate)
        for x in items:
            e = lows.get(x["id"])
            if e and e.get("historical_low_twd") is not None and x.get("final_price_twd"):
                hist_twd = min(e["historical_low_twd"], x["final_price_twd"])
                x["historical_low_twd"] = hist_twd
                x["is_hist_low"] = x["final_price_twd"] <= hist_twd + 5
    response.headers["Cache-Control"] = "public, s-maxage=600, stale-while-revalidate=1800"
    return {"items": items}


@router.get("/charts/specials")
def charts_specials(
    response: Response,
    page: int = Query(0, ge=0),
    sort: str = Query("default"),
    desc: bool = Query(True),
    genre: str = Query("all"),
) -> dict[str, Any]:
    items = fetch_steam_store_infinite(
        limit=20,
        page=page,
        specials=True,
        genre=genre,
        sort=sort,
    )
    paid_ids = [x["id"] for x in items if (x.get("final_price_twd") or 0) > 0][:16]
    if paid_ids:
        fx_rate = fetch_usd_to_twd_rate()
        lows = _enrich_app_ratings_and_lows(paid_ids, fx_rate)
        for x in items:
            e = lows.get(x["id"])
            if e and e.get("historical_low_twd") is not None and x.get("final_price_twd"):
                hist_twd = min(e["historical_low_twd"], x["final_price_twd"])
                x["historical_low_twd"] = hist_twd
                x["is_hist_low"] = x["final_price_twd"] <= hist_twd + 5
    response.headers["Cache-Control"] = "public, s-maxage=600, stale-while-revalidate=1800"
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
