"""FastAPI backend for Game Deal Radar (Vercel Serverless + Local Dev)."""

import os
from pathlib import Path
import sys
from typing import Any

ROOT_DIR = str(Path(__file__).resolve().parents[1])
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from src.game_radar.cloud_storage import CloudStorage
from src.game_radar.fetchers import (
    fetch_deals_for_game,
    fetch_epic_free_games,
    fetch_steam_charts,
    fetch_steam_specials_expanded,
    fetch_usd_to_twd_rate,
)

app = FastAPI(title="Game Deal Radar API", version="2.0.0")
storage = CloudStorage()


class WatchlistPayload(BaseModel):
    title: str
    enabled: bool = True


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok", "storage_mode": storage.mode}


@app.get("/api/bootstrap")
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
    return {
        "fx_rate": fx_rate,
        "storage_mode": storage.mode,
        "watchlist": watchlist,
        "deals": deals,
        "epic_free": epic_free,
    }


@app.post("/api/sync")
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


@app.post("/api/watchlist")
def add_or_update_watchlist(payload: WatchlistPayload) -> dict[str, str]:
    if not payload.title.strip():
        raise HTTPException(status_code=400, detail="遊戲名稱不可為空")
    storage.upsert_watchlist_item(payload.title.strip(), enabled=payload.enabled)
    return {"status": "ok", "title": payload.title.strip()}


@app.delete("/api/watchlist")
def remove_watchlist(title: str = Query(..., min_length=1)) -> dict[str, str]:
    storage.delete_watchlist_item(title)
    return {"status": "deleted", "title": title}


@app.get("/api/history")
def price_history(title: str = Query(..., min_length=1)) -> dict[str, Any]:
    fx_rate = fetch_usd_to_twd_rate()
    rows = storage.get_price_history(title, store="Steam")
    return {
        "title": title,
        "fx_rate": fx_rate,
        "points": [
            {
                "time": r["fetched_at"][:16].replace("T", " "),
                "price_twd": round(float(r["current_price_usd"]) * fx_rate),
                "discount_pct": r.get("discount_pct", 0),
            }
            for r in rows
        ],
    }


@app.get("/api/charts/top-sellers")
def charts_top_sellers() -> dict[str, Any]:
    charts = fetch_steam_charts(limit=30)
    return {"items": charts["top_sellers"]}


@app.get("/api/charts/specials")
def charts_specials() -> dict[str, Any]:
    fx_rate = fetch_usd_to_twd_rate()
    items = fetch_steam_specials_expanded(fx_rate=fx_rate, limit=60)
    return {"items": items}


# Local development static serving (Vercel CDN serves public/ automatically)
PUBLIC_DIR = Path(__file__).resolve().parents[1] / "public"
if not os.getenv("VERCEL") and PUBLIC_DIR.exists():
    @app.get("/")
    def serve_index() -> FileResponse:
        return FileResponse(PUBLIC_DIR / "index.html")

    app.mount("/", StaticFiles(directory=str(PUBLIC_DIR)), name="public")
