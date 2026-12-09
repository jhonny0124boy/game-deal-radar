"""Dual-mode storage: Supabase REST API (cloud persistent) with automatic local JSON fallback."""

import json
import os
from pathlib import Path
from typing import Any

import httpx

from src.game_radar.schemas import EpicFreeGame, GameDealSnapshot, WatchlistItem


def _default_local_store_path() -> Path:
    if os.getenv("VERCEL"):
        return Path("/tmp/game_deal_radar_store.json")
    return Path("data/local_store.json")


class CloudStorage:
    """Persist watchlist, price history, and Epic free games in Supabase or local JSON."""

    def __init__(self) -> None:
        self.supabase_url = (os.getenv("SUPABASE_URL") or "").rstrip("/")
        self.supabase_key = os.getenv("SUPABASE_KEY") or ""
        self.use_supabase = bool(self.supabase_url and self.supabase_key)
        self.local_path = _default_local_store_path()
        self.mode = "supabase" if self.use_supabase else "local"

    def _sb_headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {
            "apikey": self.supabase_key,
            "Content-Type": "application/json",
        }
        # Only attach Bearer header for legacy JWT keys (new sb_publishable_/sb_secret_ keys use apikey only)
        if self.supabase_key.startswith("eyJ"):
            headers["Authorization"] = f"Bearer {self.supabase_key}"
        if extra:
            headers.update(extra)
        return headers

    def _load_local(self) -> dict[str, Any]:
        if self.local_path.exists():
            return json.loads(self.local_path.read_text(encoding="utf-8"))
        # Seed from watchlist.json if present
        wl_file = Path("watchlist.json")
        seed_wl = []
        if wl_file.exists():
            try:
                raw = json.loads(wl_file.read_text(encoding="utf-8"))
                seed_wl = [{"title": x["title"], "enabled": x.get("enabled", True)} for x in raw]
            except Exception:
                seed_wl = []
        if not seed_wl:
            seed_wl = [
                {"title": "Elden Ring", "enabled": True},
                {"title": "Cyberpunk 2077", "enabled": True},
                {"title": "Hollow Knight", "enabled": True},
            ]
        return {"watchlist": seed_wl, "price_snapshots": [], "epic_free_games": []}

    def _save_local(self, data: dict[str, Any]) -> None:
        self.local_path.parent.mkdir(parents=True, exist_ok=True)
        self.local_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    # ---------- Watchlist ----------
    def get_watchlist(self) -> list[dict[str, Any]]:
        if self.use_supabase:
            with httpx.Client(timeout=10.0) as client:
                r = client.get(
                    f"{self.supabase_url}/rest/v1/watchlist?select=title,enabled&order=created_at.asc",
                    headers=self._sb_headers(),
                )
                r.raise_for_status()
                return r.json()
        return self._load_local()["watchlist"]

    def upsert_watchlist_item(self, title: str, enabled: bool = True) -> None:
        clean_title = title.strip()
        if not clean_title:
            return
        if self.use_supabase:
            with httpx.Client(timeout=10.0) as client:
                r = client.post(
                    f"{self.supabase_url}/rest/v1/watchlist",
                    headers=self._sb_headers({"Prefer": "resolution=merge-duplicates"}),
                    json={"title": clean_title, "enabled": enabled},
                )
                r.raise_for_status()
            return
        data = self._load_local()
        wl = [w for w in data["watchlist"] if w["title"].lower() != clean_title.lower()]
        wl.append({"title": clean_title, "enabled": enabled})
        data["watchlist"] = wl
        self._save_local(data)

    def delete_watchlist_item(self, title: str) -> None:
        if self.use_supabase:
            with httpx.Client(timeout=10.0) as client:
                client.delete(
                    f"{self.supabase_url}/rest/v1/watchlist",
                    params={"title": f"eq.{title}"},
                    headers=self._sb_headers(),
                )
                client.delete(
                    f"{self.supabase_url}/rest/v1/price_snapshots",
                    params={"query_title": f"eq.{title}"},
                    headers=self._sb_headers(),
                )
            return
        data = self._load_local()
        data["watchlist"] = [w for w in data["watchlist"] if w["title"] != title]
        data["price_snapshots"] = [s for s in data["price_snapshots"] if s["query_title"] != title]
        self._save_local(data)

    # ---------- Price Snapshots ----------
    def insert_price_snapshots(self, snapshots: list[GameDealSnapshot]) -> int:
        if not snapshots:
            return 0
        rows = [
            {
                "query_title": s.query_title,
                "matched_title": s.matched_title,
                "store": s.store,
                "current_price_usd": s.current_price_usd,
                "normal_price_usd": s.normal_price_usd,
                "historical_low_usd": s.historical_low_usd,
                "discount_pct": s.discount_pct,
                "deal_url": s.deal_url,
                "thumb_url": s.thumb_url,
                "fetched_at": s.fetched_at.isoformat(),
            }
            for s in snapshots
        ]
        if self.use_supabase:
            with httpx.Client(timeout=15.0) as client:
                r = client.post(
                    f"{self.supabase_url}/rest/v1/price_snapshots",
                    headers=self._sb_headers(),
                    json=rows,
                )
                r.raise_for_status()
            return len(rows)
        data = self._load_local()
        data["price_snapshots"].extend(rows)
        self._save_local(data)
        return len(rows)

    def get_latest_deals(self) -> list[dict[str, Any]]:
        if self.use_supabase:
            with httpx.Client(timeout=10.0) as client:
                r = client.get(
                    f"{self.supabase_url}/rest/v1/price_snapshots?select=*&order=fetched_at.desc&limit=500",
                    headers=self._sb_headers(),
                )
                r.raise_for_status()
                all_rows = r.json()
        else:
            all_rows = sorted(
                self._load_local()["price_snapshots"],
                key=lambda x: x["fetched_at"],
                reverse=True,
            )

        seen: set[tuple[str, str]] = set()
        latest: list[dict[str, Any]] = []
        for row in all_rows:
            key = (row["query_title"], row["store"])
            if key in seen:
                continue
            seen.add(key)
            latest.append(row)
        return latest

    def get_price_history(self, query_title: str, store: str = "Steam") -> list[dict[str, Any]]:
        if self.use_supabase:
            with httpx.Client(timeout=10.0) as client:
                r = client.get(
                    f"{self.supabase_url}/rest/v1/price_snapshots",
                    params={
                        "query_title": f"eq.{query_title}",
                        "store": f"eq.{store}",
                        "select": "fetched_at,current_price_usd,normal_price_usd,discount_pct",
                        "order": "fetched_at.asc",
                    },
                    headers=self._sb_headers(),
                )
                r.raise_for_status()
                return r.json()
        rows = [
            s
            for s in self._load_local()["price_snapshots"]
            if s["query_title"] == query_title and s["store"] == store
        ]
        return sorted(rows, key=lambda x: x["fetched_at"])

    # ---------- Epic Free Games ----------
    def replace_epic_free_games(self, games: list[EpicFreeGame]) -> int:
        rows = [
            {
                "title": g.title,
                "status": g.status,
                "start_date": g.start_date,
                "end_date": g.end_date,
                "store_url": g.store_url,
                "thumb_url": g.thumb_url,
                "fetched_at": g.fetched_at.isoformat(),
            }
            for g in games
        ]
        if self.use_supabase:
            with httpx.Client(timeout=15.0) as client:
                client.delete(
                    f"{self.supabase_url}/rest/v1/epic_free_games",
                    params={"title": "neq.__none__"},
                    headers=self._sb_headers(),
                )
                if rows:
                    r = client.post(
                        f"{self.supabase_url}/rest/v1/epic_free_games",
                        headers=self._sb_headers({"Prefer": "resolution=merge-duplicates"}),
                        json=rows,
                    )
                    r.raise_for_status()
            return len(rows)
        data = self._load_local()
        data["epic_free_games"] = rows
        self._save_local(data)
        return len(rows)

    def get_epic_free_games(self) -> list[dict[str, Any]]:
        if self.use_supabase:
            with httpx.Client(timeout=10.0) as client:
                r = client.get(
                    f"{self.supabase_url}/rest/v1/epic_free_games?select=*",
                    headers=self._sb_headers(),
                )
                r.raise_for_status()
                rows = r.json()
        else:
            rows = self._load_local()["epic_free_games"]
        return sorted(rows, key=lambda x: (0 if x["status"] == "FREE_NOW" else 1, x["title"]))
