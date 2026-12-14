"""Free public API fetchers for Steam/Epic prices (CheapShark) and Epic weekly free games."""

from concurrent.futures import ThreadPoolExecutor
from html import unescape
import re
import time
from typing import Any

import httpx

from src.game_radar.schemas import EpicFreeGame, GameDealSnapshot

CHEAPSHARK_GAMES_URL = "https://www.cheapshark.com/api/1.0/games"
CHEAPSHARK_DEALS_URL = "https://www.cheapshark.com/api/1.0/deals"
EPIC_FREE_GAMES_URL = (
    "https://store-site-backend-static.ak.epicgames.com/freeGamesPromotions"
    "?locale=zh-Hant&country=TW&allowCountries=TW"
)

# CheapShark Store IDs: 1 = Steam, 25 = Epic Games Store
STORE_ID_MAP = {
    "1": "Steam",
    "25": "Epic Games",
}


def parse_epic_free_payload(payload: dict[str, Any]) -> list[EpicFreeGame]:
    """Parse Epic Games Store freeGamesPromotions JSON payload."""
    elements = (
        payload.get("data", {})
        .get("Catalog", {})
        .get("searchStore", {})
        .get("elements", [])
    )
    results: list[EpicFreeGame] = []
    for item in elements:
        promotions = item.get("promotions") or {}
        current_promos = promotions.get("promotionalOffers") or []
        upcoming_promos = promotions.get("upcomingPromotionalOffers") or []

        status = None
        start_date = None
        end_date = None

        if current_promos:
            for group in current_promos:
                for offer in group.get("promotionalOffers") or []:
                    pct = offer.get("discountSetting", {}).get("discountPercentage")
                    discount_price = item.get("price", {}).get("totalPrice", {}).get("discountPrice")
                    if pct == 0 or discount_price == 0:
                        status = "FREE_NOW"
                        start_date = offer.get("startDate")
                        end_date = offer.get("endDate")
                        break
                if status:
                    break

        if not status and upcoming_promos:
            for group in upcoming_promos:
                for offer in group.get("promotionalOffers") or []:
                    pct = offer.get("discountSetting", {}).get("discountPercentage")
                    if pct == 0:
                        status = "UPCOMING"
                        start_date = offer.get("startDate")
                        end_date = offer.get("endDate")
                        break
                if status:
                    break

        if not status:
            continue

        slug = item.get("productSlug") or item.get("urlSlug") or ""
        if not slug:
            mappings = item.get("catalogNs", {}).get("mappings") or item.get("offerMappings") or []
            if mappings and mappings[0].get("pageSlug"):
                slug = mappings[0]["pageSlug"]
        store_url = f"https://store.epicgames.com/zh-Hant/p/{slug}" if slug else "https://store.epicgames.com/zh-Hant/free-games"
        thumb_url = None
        for img in item.get("keyImages") or []:
            if img.get("url"):
                thumb_url = img["url"]
                break

        results.append(
            EpicFreeGame(
                title=item.get("title", "Unknown"),
                status=status,
                start_date=start_date,
                end_date=end_date,
                store_url=store_url,
                thumb_url=thumb_url,
            )
        )
    return results


DEFAULT_HEADERS = {
    "User-Agent": "GameDealRadar/1.0 (+https://github.com/game-deal-radar)",
    "Accept": "application/json",
}

FX_RATE_URL = "https://open.er-api.com/v6/latest/USD"
STEAM_SEARCH_URL = "https://store.steampowered.com/api/storesearch/"
STEAM_STORE_SEARCH_RESULTS_URL = "https://store.steampowered.com/search/results/"

RATING_ZH_MAP = {
    "Overwhelmingly Positive": "壓倒性好評",
    "Very Positive": "極度好評",
    "Positive": "好評",
    "Mostly Positive": "大多好評",
    "Mixed": "褒貶不一",
    "Mostly Negative": "大多負評",
    "Negative": "負評",
    "Very Negative": "極度負評",
    "Overwhelmingly Negative": "壓倒性負評",
}


def translate_steam_rating(rating_text: str | None) -> str:
    if not rating_text:
        return ""
    return RATING_ZH_MAP.get(rating_text, rating_text)


def _get_with_429_retry(client: httpx.Client, url: str, params: dict[str, Any]) -> httpx.Response:
    """Perform GET with one short retry on HTTP 429 rate-limit."""
    resp = client.get(url, params=params)
    if resp.status_code == 429:
        time.sleep(0.8)
        resp = client.get(url, params=params)
    return resp


def _batch_fetch_historical_lows(client: httpx.Client, game_ids: list[str]) -> dict[str, float]:
    """Batch-fetch cheapestPriceEver for up to N CheapShark gameIDs (25 per call)."""
    lows: dict[str, float] = {}
    unique_ids = [gid for gid in dict.fromkeys(game_ids) if gid]
    for i in range(0, len(unique_ids), 25):
        chunk = unique_ids[i : i + 25]
        try:
            resp = _get_with_429_retry(client, CHEAPSHARK_GAMES_URL, {"ids": ",".join(chunk)})
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, dict):
                    for gid, info in data.items():
                        price = (info.get("cheapestPriceEver") or {}).get("price")
                        if price is not None:
                            lows[str(gid)] = float(price)
        except Exception:
            continue
    return lows


def search_steam_candidates(query: str, limit: int = 5, timeout: float = 10.0) -> list[dict[str, Any]]:
    """Search Steam Taiwan store (ZH/EN) and return top candidate matches for user selection."""
    if not query.strip():
        return []
    try:
        with httpx.Client(timeout=timeout, follow_redirects=True, headers=DEFAULT_HEADERS) as client:
            resp = client.get(
                STEAM_SEARCH_URL,
                params={"term": query.strip(), "l": "tchinese", "cc": "tw"},
            )
            if resp.status_code == 200:
                items = resp.json().get("items") or []
                results = []
                for it in items[:limit]:
                    app_id = it.get("id")
                    price_info = it.get("price") or {}
                    final_twd = round((price_info.get("final") or 0) / 100)
                    results.append(
                        {
                            "id": app_id,
                            "name": it.get("name", ""),
                            "price_twd": final_twd,
                            "image": it.get("tiny_image")
                            or (
                                f"https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/{app_id}/header.jpg"
                                if app_id
                                else None
                            ),
                        }
                    )
                return results
    except Exception:
        pass
    return []


def search_steam_game_zh(query: str, timeout: float = 10.0) -> dict[str, Any] | None:
    """Search Steam Taiwan store in Traditional Chinese or English and return top match."""
    candidates_to_try = [query.strip()]
    cleaned = re.sub(r"[-–—:：]+", " ", query).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    if cleaned and cleaned != candidates_to_try[0]:
        candidates_to_try.append(cleaned)

    try:
        with httpx.Client(timeout=timeout, follow_redirects=True, headers=DEFAULT_HEADERS) as client:
            for term in candidates_to_try:
                resp = client.get(
                    STEAM_SEARCH_URL,
                    params={"term": term, "l": "tchinese", "cc": "tw"},
                )
                if resp.status_code == 200:
                    items = resp.json().get("items") or []
                    if items:
                        # Prefer exact case-insensitive title match if present
                        for it in items:
                            if (it.get("name") or "").strip().lower() == query.strip().lower():
                                return it
                        return items[0]
    except Exception:
        pass
    return None


_HIST_LOW_CACHE: dict[int, tuple[float, float]] = {}
_HIST_LOW_TTL_SEC = 21600.0  # 6 hours


def get_cached_historical_lows(app_ids: list[int], fx_rate: float) -> dict[int, int]:
    """Return cached CheapShark historical lows (TWD) without performing network calls."""
    now = time.time()
    result: dict[int, int] = {}
    for aid in dict.fromkeys(app_ids):
        if not aid:
            continue
        cached = _HIST_LOW_CACHE.get(aid)
        if cached and (now - cached[0]) < _HIST_LOW_TTL_SEC:
            result[aid] = round(cached[1] * fx_rate)
    return result


def enrich_historical_lows(
    app_ids: list[int],
    fx_rate: float,
    timeout: float = 8.0,
) -> dict[int, int]:
    """Cached CheapShark historical-low lookup (max 12 uncached per call with timeout retry)."""
    unique_ids = [aid for aid in dict.fromkeys(app_ids) if aid][:16]
    if not unique_ids:
        return {}

    now = time.time()
    result = get_cached_historical_lows(unique_ids, fx_rate)
    to_fetch = [aid for aid in unique_ids if aid not in result][:12]

    if not to_fetch:
        return result

    deal_info: dict[int, str] = {}

    def _lookup_one(aid: int) -> tuple[int, str | None]:
        for attempt in range(2):
            try:
                with httpx.Client(timeout=timeout, headers=DEFAULT_HEADERS) as c:
                    r = _get_with_429_retry(c, CHEAPSHARK_DEALS_URL, {"steamAppID": str(aid), "storeID": "1"})
                    if r.status_code == 200:
                        arr = r.json()
                        if arr and arr[0].get("gameID"):
                            return aid, str(arr[0]["gameID"])
                    return aid, None
            except httpx.TimeoutException:
                if attempt == 0:
                    time.sleep(0.5)
                    continue
            except Exception:
                return aid, None
        return aid, None

    with ThreadPoolExecutor(max_workers=4) as pool:
        for aid, gid in pool.map(_lookup_one, to_fetch):
            if gid:
                deal_info[aid] = gid

    if deal_info:
        with httpx.Client(timeout=timeout, headers=DEFAULT_HEADERS) as client:
            lows_map = _batch_fetch_historical_lows(client, list(deal_info.values()))
        if len(_HIST_LOW_CACHE) > 2000:
            expired = [k for k, (ts, _) in _HIST_LOW_CACHE.items() if (now - ts) >= _HIST_LOW_TTL_SEC]
            for k in expired:
                _HIST_LOW_CACHE.pop(k, None)
            if len(_HIST_LOW_CACHE) > 2000:
                _HIST_LOW_CACHE.clear()
        for aid, gid in deal_info.items():
            hist_usd = lows_map.get(gid)
            if hist_usd is not None:
                _HIST_LOW_CACHE[aid] = (now, hist_usd)
                result[aid] = round(hist_usd * fx_rate)

    return result


STEAM_GENRE_TAGS: dict[str, str] = {
    # Co-op / Multiplayer / Social
    "online_coop": "3843",
    "coop": "1685",
    "party": "7178",
    "multiplayer": "3859",
    "local_coop": "3841",
    "funny": "4136",
    # Popular Genres & Moods
    "horror": "1667",
    "survival": "1662",
    "open_world": "1695",
    "roguelike": "1716",
    "rpg": "122",
    "action": "19",
    "adventure": "21",
    "indie": "492",
    "strategy": "9",
    "simulation": "599",
    "fps": "1663",
    "puzzle": "1664",
    "sandbox": "3810",
    "base_building": "7332",
    "card_game": "1666",
    "souls_like": "29482",
    "story_rich": "1742",
    "anime": "4085",
    "casual": "597",
    "racing": "699",
}


def resolve_steam_tag_ids(genres: str, max_tags: int = 5) -> str:
    """Resolve comma-separated genre keys into deduplicated Steam tag IDs (AND intersection)."""
    if not genres:
        return ""
    resolved: list[str] = []
    seen: set[str] = set()
    for raw in genres.split(","):
        key = raw.strip()
        if not key or key == "all":
            continue
        tag_id = STEAM_GENRE_TAGS.get(key)
        if tag_id and tag_id not in seen:
            seen.add(tag_id)
            resolved.append(tag_id)
            if len(resolved) >= max_tags:
                break
    return ",".join(resolved)


STEAM_SORT_MAP = {
    "default": "",
    "recent": "Released_DESC",
    "price": "Price_ASC",
    "rating": "Reviews_DESC",
    "discount": "",
}


def _parse_twd_int(text: str | None) -> int | None:
    if not text:
        return None
    if "免費" in text or "Free" in text:
        return 0
    m = re.search(r"([\d,]+)(?:\.\d+)?", text)
    return int(m.group(1).replace(",", "")) if m else None


def fetch_steam_store_infinite(
    limit: int = 20,
    page: int = 0,
    specials: bool = False,
    filter_mode: str = "",
    genre: str = "all",
    sort: str = "default",
    timeout: float = 15.0,
) -> list[dict[str, Any]]:
    """Unified, ultra-fast Steam Taiwan store fetcher (prices, discounts, and ratings in 1 request, zero 429)."""
    params: dict[str, str] = {
        "query": "",
        "start": str(max(page, 0) * limit),
        "count": str(min(limit, 100)),
        "cc": "tw",
        "l": "tchinese",
        "infinite": "1",
    }
    if specials:
        params["specials"] = "1"
    if filter_mode:
        params["filter"] = filter_mode
    tag_ids = resolve_steam_tag_ids(genre)
    if tag_ids:
        params["tags"] = tag_ids
    sort_by = STEAM_SORT_MAP.get(sort, "")
    if sort_by:
        params["sort_by"] = sort_by

    with httpx.Client(timeout=timeout, follow_redirects=True, headers=DEFAULT_HEADERS) as client:
        resp = client.get(STEAM_STORE_SEARCH_RESULTS_URL, params=params)
        resp.raise_for_status()
        html = resp.json().get("results_html") or ""

    # Split into individual search result rows
    blocks = re.split(r'(?=<a\s+href="https://store\.steampowered\.com/)', html)
    items: list[dict[str, Any]] = []
    start_rank = max(page, 0) * limit
    seen_ids: set[int] = set()

    for block in blocks:
        if "search_result_row" not in block:
            continue
        href_m = re.search(r'href="([^"]+)"', block)
        appid_m = re.search(r'data-ds-appid="(\d+)', block)
        title_m = re.search(r'<span class="title">([^<]+)</span>', block)
        img_m = re.search(r'<img[^>]+src="([^"]+)"', block)
        if not title_m:
            continue

        app_id = int(appid_m.group(1)) if appid_m else None
        if app_id and app_id in seen_ids:
            continue
        if app_id:
            seen_ids.add(app_id)

        name = unescape(title_m.group(1)).strip()
        fallback_img = img_m.group(1) if img_m else ""
        header_img = (
            f"https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/{app_id}/header.jpg"
            if app_id
            else fallback_img
        )

        # Discount & Prices
        disc_m = re.search(r'class="discount_pct"[^>]*>-?(\d+)%', block)
        orig_m = re.search(r'class="discount_original_price"[^>]*>([^<]+)<', block)
        final_m = re.search(r'class="discount_final_price[^"]*"[^>]*>([^<]+)<', block)

        discount_pct = int(disc_m.group(1)) if disc_m else 0
        final_twd = _parse_twd_int(final_m.group(1) if final_m else None)
        orig_twd = _parse_twd_int(orig_m.group(1) if orig_m else None)
        if orig_twd is None and final_twd is not None:
            orig_twd = final_twd

        # Reviews (e.g. "極度好評&lt;br&gt;10,145 篇使用者評論中有 84% 給予此遊戲好評。")
        rating_pct = 0
        rating_zh = ""
        tip_m = re.search(r'data-tooltip-html="([^"]+)"', block)
        if tip_m:
            tip_text = unescape(tip_m.group(1))
            pct_m = re.search(r"(\d+)%", tip_text)
            if pct_m:
                rating_pct = int(pct_m.group(1))
            label_part = tip_text.split("<br>")[0].strip()
            if label_part and len(label_part) <= 12:
                rating_zh = label_part

        item: dict[str, Any] = {
            "id": app_id or (start_rank + len(items) + 1),
            "name": name,
            "discount_pct": discount_pct,
            "final_price_twd": final_twd,
            "original_price_twd": orig_twd,
            "historical_low_twd": None,
            "is_hist_low": False,
            "rating_pct": rating_pct,
            "rating_zh": rating_zh,
            "image": header_img,
            "fallback_image": fallback_img,
            "url": f"https://store.steampowered.com/app/{app_id}" if app_id else (href_m.group(1).split("?")[0] if href_m else None),
        }
        if filter_mode == "topsellers":
            item["rank"] = start_rank + len(items) + 1
        items.append(item)

    if sort == "discount":
        items.sort(key=lambda x: x.get("discount_pct", 0), reverse=True)
    return items[:limit]


_FX_CACHE: tuple[float, float] | None = None
_FX_TTL_SEC = 3600.0  # 1 hour


def fetch_usd_to_twd_rate(default: float = 32.5, timeout: float = 8.0) -> float:
    """Fetch live USD -> TWD exchange rate with 1-hour cache (falls back to default if unavailable)."""
    global _FX_CACHE
    now = time.time()
    if _FX_CACHE and (now - _FX_CACHE[0]) < _FX_TTL_SEC:
        return _FX_CACHE[1]
    try:
        with httpx.Client(timeout=timeout, headers=DEFAULT_HEADERS) as client:
            resp = client.get(FX_RATE_URL)
            if resp.status_code == 200:
                rate = resp.json().get("rates", {}).get("TWD")
                if rate:
                    val = float(rate)
                    _FX_CACHE = (now, val)
                    return val
    except Exception:
        pass
    return _FX_CACHE[1] if _FX_CACHE else default


def fetch_epic_free_games(timeout: float = 15.0) -> list[EpicFreeGame]:
    """Fetch current and upcoming free games from Epic Games Store."""
    with httpx.Client(timeout=timeout, follow_redirects=True, headers=DEFAULT_HEADERS) as client:
        resp = client.get(EPIC_FREE_GAMES_URL)
        resp.raise_for_status()
        return parse_epic_free_payload(resp.json())


def parse_cheapshark_deals(
    query_title: str,
    deals_payload: list[dict[str, Any]],
    historical_low: float | None = None,
) -> list[GameDealSnapshot]:
    """Parse CheapShark deals response filtered to Steam and Epic Games."""
    seen_stores: set[str] = set()
    snapshots: list[GameDealSnapshot] = []

    for deal in deals_payload:
        store_id = str(deal.get("storeID", ""))
        if store_id not in STORE_ID_MAP or store_id in seen_stores:
            continue
        seen_stores.add(store_id)

        sale_price = float(deal.get("salePrice", 0.0))
        normal_price = float(deal.get("normalPrice", sale_price))
        savings = round(float(deal.get("savings", 0.0)))
        deal_id = deal.get("dealID")

        snapshots.append(
            GameDealSnapshot(
                query_title=query_title,
                matched_title=deal.get("title", query_title),
                store=STORE_ID_MAP[store_id],
                current_price_usd=sale_price,
                normal_price_usd=normal_price,
                historical_low_usd=historical_low,
                discount_pct=savings,
                deal_url=f"https://www.cheapshark.com/redirect?dealID={deal_id}" if deal_id else None,
                thumb_url=deal.get("thumb"),
            )
        )
    return snapshots


def fetch_deals_for_game(title: str, timeout: float = 15.0) -> list[GameDealSnapshot]:
    """Fetch Steam & Epic current prices and historical low for a game (supports Chinese & English)."""
    steam_match = search_steam_game_zh(title, timeout=timeout)
    steam_app_id = str(steam_match["id"]) if steam_match and steam_match.get("id") else None
    display_name = steam_match.get("name") if steam_match else title

    with httpx.Client(timeout=timeout, follow_redirects=True, headers=DEFAULT_HEADERS) as client:
        # 1. Fetch active deals on Steam (1) and Epic Games (25) — best-effort so DLCs/software still fall back to Steam
        deals_payload: list[dict[str, Any]] = []
        try:
            params: dict[str, Any] = {"storeID": "1,25"}
            if steam_app_id:
                params["steamAppID"] = steam_app_id
            else:
                params["title"] = title

            deals_resp = client.get(CHEAPSHARK_DEALS_URL, params=params)
            if deals_resp.status_code == 200:
                deals_payload = deals_resp.json()

            if not deals_payload and steam_app_id:
                deals_resp = client.get(CHEAPSHARK_DEALS_URL, params={"title": title, "storeID": "1,25"})
                if deals_resp.status_code == 200:
                    deals_payload = deals_resp.json()
        except httpx.HTTPError:
            deals_payload = []

        # 2. Lookup historical low via games endpoint (best-effort)
        historical_low: float | None = None
        try:
            game_id = deals_payload[0].get("gameID") if deals_payload else None
            if game_id:
                detail_resp = client.get(CHEAPSHARK_GAMES_URL, params={"id": game_id})
                if detail_resp.status_code == 200:
                    cheapest = detail_resp.json().get("cheapestPriceEver", {}).get("price")
                    if cheapest is not None:
                        historical_low = float(cheapest)
        except httpx.HTTPError:
            historical_low = None

        snapshots = parse_cheapshark_deals(title, deals_payload, historical_low=historical_low)

        # 3. Prefer official Steam Taiwan price & title when Steam store match is found;
        #    use CheapShark solely for historical-low enrichment and Epic Games deals.
        if steam_match and steam_app_id:
            price_info = steam_match.get("price") or {}
            has_tw_price = isinstance(price_info, dict) and ("final" in price_info or "initial" in price_info)
            has_cs_steam = any(s.store == "Steam" for s in snapshots)

            if has_tw_price or not has_cs_steam:
                final_twd = (price_info.get("final") or 0) / 100
                initial_twd = (price_info.get("initial") or price_info.get("final") or 0) / 100
                fx_rate = fetch_usd_to_twd_rate()
                discount_pct = (
                    round((1 - final_twd / initial_twd) * 100)
                    if initial_twd > 0 and final_twd < initial_twd
                    else 0
                )
                cur_usd = round(final_twd / fx_rate, 4)
                norm_usd = round(initial_twd / fx_rate, 4)
                clamped_hist = (
                    round(min(historical_low, cur_usd), 4)
                    if (historical_low is not None and final_twd > 0)
                    else None
                )
                steam_snap = GameDealSnapshot(
                    query_title=title,
                    matched_title=display_name or title,
                    store="Steam",
                    current_price_usd=cur_usd,
                    normal_price_usd=norm_usd,
                    historical_low_usd=clamped_hist,
                    discount_pct=discount_pct,
                    deal_url=f"https://store.steampowered.com/app/{steam_app_id}",
                    thumb_url=steam_match.get("tiny_image")
                    or f"https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/{steam_app_id}/header.jpg",
                )
                snapshots = [steam_snap, *(s for s in snapshots if s.store != "Steam")]
            else:
                for snap in snapshots:
                    if display_name:
                        snap.matched_title = display_name
                    if snap.historical_low_usd is not None and snap.current_price_usd > 0:
                        snap.historical_low_usd = min(snap.historical_low_usd, snap.current_price_usd)
        return snapshots
