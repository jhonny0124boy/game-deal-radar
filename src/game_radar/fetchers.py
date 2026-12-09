"""Free public API fetchers for Steam/Epic prices (CheapShark) and Epic weekly free games."""

from concurrent.futures import ThreadPoolExecutor
from html import unescape
import json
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
STEAM_FEATURED_URL = "https://store.steampowered.com/api/featuredcategories?cc=tw&l=tchinese"
STEAM_SEARCH_URL = "https://store.steampowered.com/api/storesearch/"
STEAM_CHART_SEARCH_URL = "https://store.steampowered.com/search/results/"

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


SORT_MAP = {
    "default": "Metacritic",
    "discount": "Savings",
    "price": "Price",
    "rating": "Reviews",
    "recent": "Recent",
}


def fetch_steam_specials_expanded(
    fx_rate: float = 32.5,
    limit: int = 16,
    page: int = 0,
    sort: str = "default",
    desc: bool = True,
    timeout: float = 15.0,
) -> list[dict[str, Any]]:
    """Fetch paginated, high-rated Steam discounted games with true backend asc/desc sorting."""
    sort_by = SORT_MAP.get(sort, "Metacritic")
    # CheapShark's default `desc=0` is high-to-low for Metacritic/Savings/Reviews/Recent,
    # and low-to-high for Price. Normalize so `desc=True` always means high-to-low.
    if sort_by == "Price":
        cs_desc = "1" if desc else "0"
    else:
        cs_desc = "0" if desc else "1"

    with httpx.Client(timeout=timeout, follow_redirects=True, headers=DEFAULT_HEADERS) as client:
        resp = _get_with_429_retry(
            client,
            CHEAPSHARK_DEALS_URL,
            {
                "storeID": "1",
                "onSale": "1",
                "steamRating": "75",
                "pageSize": str(min(limit, 25)),
                "pageNumber": str(max(page, 0)),
                "sortBy": sort_by,
                "desc": cs_desc,
            },
        )
        resp.raise_for_status()
        deals = resp.json()

        game_ids = [str(d.get("gameID", "")) for d in deals if d.get("gameID")]
        lows_map = _batch_fetch_historical_lows(client, game_ids)

    items: list[dict[str, Any]] = []
    seen_apps: set[str] = set()
    for d in deals:
        app_id = str(d.get("steamAppID") or "")
        if not app_id or app_id in seen_apps:
            continue
        seen_apps.add(app_id)

        sale_usd = float(d.get("salePrice") or 0.0)
        norm_usd = float(d.get("normalPrice") or sale_usd)
        gid = str(d.get("gameID") or "")
        hist_low_usd = lows_map.get(gid)
        is_hist_low = hist_low_usd is not None and sale_usd <= hist_low_usd + 0.05

        rating_pct = int(d.get("steamRatingPercent") or 0)
        rating_zh = translate_steam_rating(d.get("steamRatingText"))

        items.append(
            {
                "id": int(app_id),
                "name": d.get("title", "Unknown"),
                "discount_pct": round(float(d.get("savings") or 0.0)),
                "final_price_twd": round(sale_usd * fx_rate),
                "original_price_twd": round(norm_usd * fx_rate),
                "historical_low_twd": round(hist_low_usd * fx_rate) if hist_low_usd is not None else None,
                "is_hist_low": is_hist_low,
                "rating_pct": rating_pct,
                "rating_zh": rating_zh,
                "image": f"https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/{app_id}/header.jpg",
                "fallback_image": d.get("thumb") or "",
                "url": f"https://store.steampowered.com/app/{app_id}",
            }
        )
    return items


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


STEAM_TOP_SELLERS_SEARCH_URL = "https://store.steampowered.com/search/results/"
STEAM_APPDETAILS_URL = "https://store.steampowered.com/api/appdetails"


def _batch_fetch_steam_prices_tw(client: httpx.Client, app_ids: list[int]) -> dict[int, dict[str, int]]:
    """Batch-fetch Taiwan TWD prices & discounts from Steam appdetails (up to 50 per call)."""
    prices: dict[int, dict[str, int]] = {}
    unique_ids = [aid for aid in dict.fromkeys(app_ids) if aid]
    for i in range(0, min(len(unique_ids), 60), 30):
        chunk = unique_ids[i : i + 30]
        try:
            resp = client.get(
                STEAM_APPDETAILS_URL,
                params={
                    "appids": ",".join(str(x) for x in chunk),
                    "cc": "tw",
                    "filters": "price_overview",
                },
            )
            if resp.status_code == 200:
                payload = resp.json()
                for aid_str, info in payload.items():
                    if not isinstance(info, dict) or not info.get("success"):
                        continue
                    data = info.get("data")
                    if isinstance(data, dict) and "price_overview" in data:
                        po = data["price_overview"]
                        prices[int(aid_str)] = {
                            "final_price_twd": round((po.get("final") or 0) / 100),
                            "original_price_twd": round((po.get("initial") or 0) / 100),
                            "discount_pct": int(po.get("discount_percent") or 0),
                        }
                    else:
                        # Free-to-play or no price_overview
                        prices[int(aid_str)] = {
                            "final_price_twd": 0,
                            "original_price_twd": 0,
                            "discount_pct": 0,
                        }
        except Exception:
            continue
    return prices


STEAM_REVIEWS_URL = "https://store.steampowered.com/appreviews/{app_id}"


_HIST_LOW_CACHE: dict[int, tuple[float, float]] = {}
_HIST_LOW_TTL_SEC = 21600.0  # 6 hours


def _enrich_historical_lows_only(
    app_ids: list[int],
    fx_rate: float,
    timeout: float = 5.0,
) -> dict[int, int]:
    """Cached CheapShark historical-low lookup (max 8 uncached per call to stay under rate limits)."""
    unique_ids = [aid for aid in dict.fromkeys(app_ids) if aid][:16]
    if not unique_ids:
        return {}

    now = time.time()
    result: dict[int, int] = {}
    to_fetch: list[int] = []

    for aid in unique_ids:
        cached = _HIST_LOW_CACHE.get(aid)
        if cached and (now - cached[0]) < _HIST_LOW_TTL_SEC:
            result[aid] = round(cached[1] * fx_rate)
        elif len(to_fetch) < 8:
            to_fetch.append(aid)

    if not to_fetch:
        return result

    deal_info: dict[int, str] = {}

    def _lookup_one(aid: int) -> tuple[int, str | None]:
        try:
            with httpx.Client(timeout=timeout, headers=DEFAULT_HEADERS) as c:
                r = _get_with_429_retry(c, CHEAPSHARK_DEALS_URL, {"steamAppID": str(aid), "storeID": "1"})
                if r.status_code == 200:
                    arr = r.json()
                    if arr and arr[0].get("gameID"):
                        return aid, str(arr[0]["gameID"])
        except Exception:
            pass
        return aid, None

    with ThreadPoolExecutor(max_workers=2) as pool:
        for aid, gid in pool.map(_lookup_one, to_fetch):
            if gid:
                deal_info[aid] = gid

    if deal_info:
        with httpx.Client(timeout=timeout, headers=DEFAULT_HEADERS) as client:
            lows_map = _batch_fetch_historical_lows(client, list(deal_info.values()))
        for aid, gid in deal_info.items():
            hist_usd = lows_map.get(gid)
            if hist_usd is not None:
                _HIST_LOW_CACHE[aid] = (now, hist_usd)
                result[aid] = round(hist_usd * fx_rate)

    return result


def _enrich_app_ratings_and_lows(
    app_ids: list[int],
    fx_rate: float,
    timeout: float = 5.0,
) -> dict[int, dict[str, Any]]:
    """Concurrently fetch official Steam reviews (works for 100% of Steam games) + CheapShark historical lows."""
    target_ids = [aid for aid in dict.fromkeys(app_ids) if aid][:16]
    if not target_ids:
        return {}

    enriched: dict[int, dict[str, Any]] = {}
    deal_info: dict[int, dict[str, Any]] = {}

    def _lookup_one(aid: int) -> tuple[int, dict[str, Any], dict[str, Any] | None]:
        rating_pct = 0
        rating_zh = ""
        cs_deal = None
        with httpx.Client(timeout=timeout, headers=DEFAULT_HEADERS) as c:
            # 1. Official Steam Reviews API (100% coverage for all Steam games/indies)
            try:
                sr = c.get(
                    STEAM_REVIEWS_URL.format(app_id=aid),
                    params={"json": "1", "language": "all", "num_per_page": "0"},
                )
                if sr.status_code == 200:
                    qs = sr.json().get("query_summary") or {}
                    total = int(qs.get("total_reviews") or 0)
                    pos = int(qs.get("total_positive") or 0)
                    if total > 0:
                        rating_pct = round(pos / total * 100)
                        rating_zh = translate_steam_rating(qs.get("review_score_desc"))
            except Exception:
                pass

            # 2. CheapShark (best-effort for historical low)
            try:
                r = c.get(CHEAPSHARK_DEALS_URL, params={"steamAppID": str(aid), "storeID": "1"})
                if r.status_code == 200:
                    arr = r.json()
                    if arr:
                        cs_deal = arr[0]
            except Exception:
                pass

        return aid, {"rating_pct": rating_pct, "rating_zh": rating_zh}, cs_deal

    with ThreadPoolExecutor(max_workers=6) as pool:
        for aid, rev, cs_deal in pool.map(_lookup_one, target_ids):
            enriched[aid] = {
                "rating_pct": rev["rating_pct"],
                "rating_zh": rev["rating_zh"],
                "historical_low_twd": None,
            }
            if cs_deal:
                deal_info[aid] = cs_deal

    game_ids = [str(d.get("gameID", "")) for d in deal_info.values() if d.get("gameID")]
    if game_ids:
        with httpx.Client(timeout=timeout, headers=DEFAULT_HEADERS) as client:
            lows_map = _batch_fetch_historical_lows(client, game_ids)
        for aid, d in deal_info.items():
            gid = str(d.get("gameID") or "")
            hist_usd = lows_map.get(gid)
            if hist_usd is not None:
                enriched[aid]["historical_low_twd"] = round(hist_usd * fx_rate)

    return enriched


STEAM_GENRE_TAGS = {
    "online_coop": "3843",
    "party": "7178",
    "coop": "1685",
    "horror": "1667",
    "survival": "1662",
    "open_world": "1695",
    "roguelike": "1716",
    "rpg": "122",
    "action": "19",
    "indie": "492",
    "strategy": "9",
    "simulation": "599",
}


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
    tag_id = STEAM_GENRE_TAGS.get(genre)
    if tag_id:
        params["tags"] = tag_id
    sort_by = STEAM_SORT_MAP.get(sort, "")
    if sort_by:
        params["sort_by"] = sort_by

    with httpx.Client(timeout=timeout, follow_redirects=True, headers=DEFAULT_HEADERS) as client:
        resp = client.get(STEAM_TOP_SELLERS_SEARCH_URL, params=params)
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


def fetch_steam_specials_by_genre(
    genre: str,
    fx_rate: float = 32.5,
    limit: int = 20,
    page: int = 0,
    timeout: float = 15.0,
) -> list[dict[str, Any]]:
    """Fetch discounted Steam games filtered by official Steam genre tag (TW TWD + ratings + historical low)."""
    tag_id = STEAM_GENRE_TAGS.get(genre)
    if not tag_id:
        return []

    with httpx.Client(timeout=timeout, follow_redirects=True, headers=DEFAULT_HEADERS) as client:
        resp = client.get(
            STEAM_TOP_SELLERS_SEARCH_URL,
            params={
                "query": "",
                "start": str(max(page, 0) * limit),
                "count": str(limit),
                "specials": "1",
                "tags": tag_id,
                "cc": "tw",
                "l": "tchinese",
                "json": "1",
            },
        )
        resp.raise_for_status()
        raw_items = resp.json().get("items") or []

        parsed_ids: list[int] = []
        temp_entries = []
        for entry in raw_items[:limit]:
            logo = entry.get("logo") or ""
            match = re.search(r"/apps/(\d+)/", logo)
            app_id = int(match.group(1)) if match else None
            if app_id:
                parsed_ids.append(app_id)
                temp_entries.append((entry, app_id, logo))

        price_map = _batch_fetch_steam_prices_tw(client, parsed_ids)
        enrich_map = _enrich_app_ratings_and_lows(parsed_ids, fx_rate)

    items: list[dict[str, Any]] = []
    for entry, app_id, logo in temp_entries:
        p = price_map.get(app_id)
        e = enrich_map.get(app_id)
        final_twd = p["final_price_twd"] if p else None
        hist_twd = e["historical_low_twd"] if e else None
        if hist_twd is not None and final_twd is not None and final_twd > 0:
            hist_twd = min(hist_twd, final_twd)
        is_hist_low = (
            final_twd is not None
            and final_twd > 0
            and hist_twd is not None
            and final_twd <= hist_twd + 5
        )
        items.append(
            {
                "id": app_id,
                "name": entry.get("name", "Unknown"),
                "discount_pct": p["discount_pct"] if p else 0,
                "final_price_twd": final_twd,
                "original_price_twd": p["original_price_twd"] if p else None,
                "historical_low_twd": hist_twd,
                "is_hist_low": is_hist_low,
                "rating_pct": e["rating_pct"] if e else 0,
                "rating_zh": e["rating_zh"] if e else "",
                "image": f"https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/{app_id}/header.jpg",
                "fallback_image": logo,
                "url": f"https://store.steampowered.com/app/{app_id}",
            }
        )
    return items


def fetch_steam_top_sellers_tw(limit: int = 100, timeout: float = 15.0) -> list[dict[str, Any]]:
    """Fetch official Steam Taiwan Top 100 Sellers with real Taiwan TWD prices and discounts."""
    try:
        with httpx.Client(timeout=timeout, follow_redirects=True, headers=DEFAULT_HEADERS) as client:
            resp = client.get(
                STEAM_TOP_SELLERS_SEARCH_URL,
                params={
                    "query": "",
                    "start": "0",
                    "count": str(min(limit, 100)),
                    "filter": "topsellers",
                    "cc": "tw",
                    "l": "tchinese",
                    "json": "1",
                },
            )
            if resp.status_code == 200:
                raw_items = resp.json().get("items") or []
                parsed_ids: list[int] = []
                temp_entries = []
                for idx, entry in enumerate(raw_items[:limit], start=1):
                    logo = entry.get("logo") or ""
                    match = re.search(r"/apps/(\d+)/", logo)
                    app_id = int(match.group(1)) if match else None
                    if app_id:
                        parsed_ids.append(app_id)
                    temp_entries.append((idx, entry, app_id, logo))

                price_map = _batch_fetch_steam_prices_tw(client, parsed_ids)
                fx_rate = fetch_usd_to_twd_rate()
                paid_ids = [
                    aid for aid in parsed_ids if (price_map.get(aid) or {}).get("final_price_twd", 0) > 0
                ]
                enrich_map = _enrich_app_ratings_and_lows(paid_ids, fx_rate)
                items: list[dict[str, Any]] = []
                for idx, entry, app_id, logo in temp_entries:
                    p = price_map.get(app_id) if app_id else None
                    e = enrich_map.get(app_id) if app_id else None
                    final_twd = p["final_price_twd"] if p else None
                    hist_twd = e["historical_low_twd"] if e else None
                    if hist_twd is not None and final_twd is not None and final_twd > 0:
                        hist_twd = min(hist_twd, final_twd)
                    is_hist_low = (
                        final_twd is not None
                        and final_twd > 0
                        and hist_twd is not None
                        and final_twd <= hist_twd + 5
                    )
                    items.append(
                        {
                            "rank": idx,
                            "id": app_id or idx,
                            "name": entry.get("name", "Unknown"),
                            "discount_pct": p["discount_pct"] if p else 0,
                            "final_price_twd": final_twd,
                            "original_price_twd": p["original_price_twd"] if p else None,
                            "historical_low_twd": hist_twd,
                            "is_hist_low": is_hist_low,
                            "rating_pct": e["rating_pct"] if e else 0,
                            "rating_zh": e["rating_zh"] if e else "",
                            "image": f"https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/{app_id}/header.jpg"
                            if app_id
                            else logo,
                            "fallback_image": logo,
                            "url": f"https://store.steampowered.com/app/{app_id}" if app_id else None,
                        }
                    )
                if items:
                    return items
    except Exception:
        pass
    fallback = fetch_steam_charts(limit=limit)["top_sellers"]
    for idx, g in enumerate(fallback, start=1):
        g["rank"] = idx
    return fallback


def fetch_steam_charts(limit: int = 30, timeout: float = 15.0) -> dict[str, list[dict[str, Any]]]:
    """Fetch official Steam Taiwan Top Sellers and Specials (up to `limit` items each)."""
    with httpx.Client(timeout=timeout, follow_redirects=True, headers=DEFAULT_HEADERS) as client:
        resp = client.get(STEAM_FEATURED_URL)
        resp.raise_for_status()
        data = resp.json()

    def _parse_featured(raw_items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        parsed: list[dict[str, Any]] = []
        seen: set[int] = set()
        for item in raw_items:
            app_id = item.get("id")
            if app_id in seen:
                continue
            if app_id:
                seen.add(app_id)
            final_price = (item.get("final_price") or 0) / 100
            orig_price = (item.get("original_price") or 0) / 100
            parsed.append(
                {
                    "id": app_id,
                    "name": item.get("name", "Unknown"),
                    "discount_pct": int(item.get("discount_percent") or 0),
                    "final_price_twd": round(final_price),
                    "original_price_twd": round(orig_price),
                    "image": item.get("large_capsule_image") or item.get("small_capsule_image"),
                    "url": f"https://store.steampowered.com/app/{app_id}" if app_id else None,
                }
            )
        return parsed[:limit]

    top_sellers = _parse_featured(data.get("top_sellers", {}).get("items", []))
    specials = _parse_featured(data.get("specials", {}).get("items", []))

    return {
        "top_sellers": top_sellers,
        "specials": specials,
    }


def fetch_usd_to_twd_rate(default: float = 32.5, timeout: float = 8.0) -> float:
    """Fetch live USD -> TWD exchange rate (falls back to default if unavailable)."""
    try:
        with httpx.Client(timeout=timeout, headers=DEFAULT_HEADERS) as client:
            resp = client.get(FX_RATE_URL)
            if resp.status_code == 200:
                rate = resp.json().get("rates", {}).get("TWD")
                if rate:
                    return float(rate)
    except Exception:
        pass
    return default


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

        # 3. Fallback to official Steam Store Search result (covers Software like Wallpaper Engine & new releases)
        if not snapshots and steam_match and steam_app_id:
            price_info = steam_match.get("price") or {}
            final_twd = (price_info.get("final") or 0) / 100
            initial_twd = (price_info.get("initial") or final_twd * 100) / 100
            fx_rate = fetch_usd_to_twd_rate()
            discount_pct = (
                round((1 - final_twd / initial_twd) * 100)
                if initial_twd > 0 and final_twd < initial_twd
                else 0
            )
            snapshots.append(
                GameDealSnapshot(
                    query_title=title,
                    matched_title=display_name or title,
                    store="Steam",
                    current_price_usd=round(final_twd / fx_rate, 2),
                    normal_price_usd=round(initial_twd / fx_rate, 2),
                    historical_low_usd=None,
                    discount_pct=discount_pct,
                    deal_url=f"https://store.steampowered.com/app/{steam_app_id}",
                    thumb_url=steam_match.get("tiny_image"),
                )
            )
            return snapshots

        # Preserve Chinese display name if user searched in Chinese
        if display_name and any("\u4e00" <= ch <= "\u9fff" for ch in title):
            for snap in snapshots:
                snap.matched_title = display_name
        return snapshots
