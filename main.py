from urllib.parse import urlparse
from typing import Optional, List
import asyncio
import os

from dotenv import load_dotenv
import httpx
from fastapi import FastAPI, HTTPException, Query as Q
from fastapi.middleware.cors import CORSMiddleware

load_dotenv()

app = FastAPI(title="SERP Rank API")

app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"http://localhost:\d+",
    allow_methods=["GET"],
    allow_headers=["*"],
)

OPENSERP = "http://localhost:7000"

# Google Custom Search API (bypasses captcha, 100 free queries/day)
GOOGLE_CSE_KEY = os.getenv("GOOGLE_CSE_KEY", "")
GOOGLE_CSE_CX  = os.getenv("GOOGLE_CSE_CX", "")
GOOGLE_CSE_URL = "https://www.googleapis.com/customsearch/v1"

# Confirmed URL slugs from OpenSERP source (duckduckgo → duck)
# Google is handled via CSE, not OpenSERP
ENGINE_PATHS = {
    "bing":       "bing",
    "yandex":     "yandex",
    "baidu":      "baidu",
    "duckduckgo": "duck",
    "ecosia":     "ecosia",
}


# ── Helpers ──────────────────────────────────────────────────────────────────

def _remove_www(h: str) -> str:
    return h[4:] if h.startswith("www.") else h

def _normalize(raw: str) -> str:
    raw = raw.strip()
    if "://" in raw:
        raw = urlparse(raw).netloc or raw
    return _remove_www(raw.split("/")[0].lower())

def _matches(url: str, target: str) -> bool:
    try:
        full = url if "://" in url else f"https://{url}"
        host = _remove_www(urlparse(full).netloc.lower())
        return host == target or host.endswith(f".{target}")
    except Exception:
        return False

def _flatten_position(r: dict) -> dict:
    pos = r.get("position")
    return {**r, "position": pos["absolute"] if isinstance(pos, dict) else pos}

def _find_rank(results: list, target: str):
    for r in results:
        if r.get("type") == "ad":
            continue
        if _matches(r.get("url", ""), target) or _matches(r.get("domain", ""), target):
            pos_raw = r.get("position")
            pos = pos_raw["absolute"] if isinstance(pos_raw, dict) else pos_raw or r.get("rank")
            return pos, r.get("url", ""), _flatten_position(r)
    return None, None, None

async def _query_engine(client: httpx.AsyncClient, engine: str, params: dict) -> dict:
    path = ENGINE_PATHS.get(engine, engine)
    try:
        r = await client.get(f"{OPENSERP}/{path}/search", params=params, timeout=30)
        r.raise_for_status()
        return {"engine": engine, "data": r.json(), "error": None}
    except httpx.HTTPStatusError as e:
        return {"engine": engine, "data": None, "error": f"{e.response.status_code} {e.response.text[:200]}"}
    except Exception as e:
        return {"engine": engine, "data": None, "error": str(e)}

async def _query_google_cse(client: httpx.AsyncClient, keyword: str, limit: int = 10) -> dict:
    """Fetch Google results via official Custom Search API (no captcha)."""
    limit = min(limit, 10)  # CSE max is 10 per request
    try:
        r = await client.get(GOOGLE_CSE_URL, params={
            "key": GOOGLE_CSE_KEY,
            "cx":  GOOGLE_CSE_CX,
            "q":   keyword,
            "num": limit,
        }, timeout=15)
        r.raise_for_status()
        data = r.json()
        results = []
        for i, item in enumerate(data.get("items", []), start=1):
            domain = urlparse(item.get("link", "")).netloc.lower()
            domain = _remove_www(domain)
            results.append({
                "id":       item.get("cacheId", f"cse_{i}"),
                "rank":     i,
                "position": i,
                "type":     "organic",
                "title":    item.get("title", ""),
                "url":      item.get("link", ""),
                "display_url": item.get("displayLink", ""),
                "snippet":  item.get("snippet", ""),
                "domain":   domain,
                "favicon":  f"https://{domain}/favicon.ico",
                "engine":   "google",
                "domain_info": {"tld": domain.split(".")[-1], "sld": domain.split(".")[0], "category": ""},
            })
        return {
            "engine": "google",
            "data": {
                "results": results,
                "meta": {
                    "request_id":    data.get("searchInformation", {}).get("searchTime", ""),
                    "requested_at":  "",
                    "took_ms":       int(float(data.get("searchInformation", {}).get("searchTime", 0)) * 1000),
                    "engines_failed": [],
                    "version":       "cse",
                    "total_results": data.get("searchInformation", {}).get("totalResults", "0"),
                },
                "pagination": {"page": 1, "has_more": False, "next_start": 11},
            },
            "error": None,
        }
    except httpx.HTTPStatusError as e:
        return {"engine": "google", "data": None, "error": f"CSE {e.response.status_code}: {e.response.text[:200]}"}
    except Exception as e:
        return {"engine": "google", "data": None, "error": str(e)}


async def _query_image(client: httpx.AsyncClient, engine: str, params: dict) -> dict:
    path = ENGINE_PATHS.get(engine, engine)
    try:
        r = await client.get(f"{OPENSERP}/{path}/image", params=params, timeout=30)
        r.raise_for_status()
        return {"engine": engine, "data": r.json(), "error": None}
    except httpx.HTTPStatusError as e:
        return {"engine": engine, "data": None, "error": f"{e.response.status_code} {e.response.text[:200]}"}
    except Exception as e:
        return {"engine": engine, "data": None, "error": str(e)}


# ── Endpoints ─────────────────────────────────────────────────────────────────

@app.get("/health")
async def health():
    """Check if OpenSERP is reachable."""
    async with httpx.AsyncClient() as client:
        try:
            r = await client.get(f"{OPENSERP}/health", timeout=5)
            return r.json()
        except Exception:
            return {"status": "openserp_unreachable"}


@app.get("/engines")
async def list_engines():
    """List engines available in this OpenSERP instance."""
    async with httpx.AsyncClient() as client:
        try:
            r = await client.get(f"{OPENSERP}/mega/engines", timeout=10)
            return r.json()
        except Exception:
            return {"engines": list(ENGINE_PATHS.keys())}


@app.get("/stats")
async def stats():
    """OpenSERP runtime stats — cache, proxy, circuit breaker."""
    async with httpx.AsyncClient() as client:
        try:
            general, cache, proxy, cb = await asyncio.gather(
                client.get(f"{OPENSERP}/stats", timeout=10),
                client.get(f"{OPENSERP}/stats/cache", timeout=10),
                client.get(f"{OPENSERP}/stats/proxy", timeout=10),
                client.get(f"{OPENSERP}/stats/cb", timeout=10),
            )
            return {
                "general": general.json() if general.is_success else None,
                "cache":   cache.json()   if cache.is_success   else None,
                "proxy":   proxy.json()   if proxy.is_success   else None,
                "circuit_breaker": cb.json() if cb.is_success   else None,
            }
        except Exception as e:
            raise HTTPException(status_code=502, detail=str(e))


@app.get("/check")
async def check_rank(
    keyword:  str        = Q(...,              description="Search query"),
    domain:   str        = Q(...,              description="Target domain or full URL"),
    engines:  List[str]  = Q(default=["duckduckgo"], description="Engines to check"),
    lang:     Optional[str] = Q(default=None, description="Language code e.g. EN, DE"),
    date:     Optional[str] = Q(default=None, description="Date range e.g. 20250101..20251231"),
    file:     Optional[str] = Q(default=None, description="File type filter e.g. pdf"),
    site:     Optional[str] = Q(default=None, description="Restrict to site"),
    limit:    int           = Q(default=100,  le=100, description="Results per engine"),
    start:    int           = Q(default=0,    description="Pagination offset"),
):
    """
    Check where `domain` ranks for `keyword` across one or more engines.
    Returns per-engine: rank, found URL, matched result, full organic list, meta.
    """
    target = _normalize(domain)
    params: dict = {"text": keyword, "limit": limit, "start": start}
    if lang: params["lang"] = lang
    if date: params["date"] = date
    if file: params["file"] = file
    if site: params["site"] = site

    async with httpx.AsyncClient() as client:
        tasks = []
        for eng in engines:
            if eng == "google":
                tasks.append(_query_google_cse(client, keyword, min(limit, 10)))
            else:
                tasks.append(_query_engine(client, eng, params))
        raw_responses = await asyncio.gather(*tasks)

    engine_results = []
    for resp in raw_responses:
        eng = resp["engine"]
        if resp["error"]:
            engine_results.append({"engine": eng, "error": resp["error"]})
            continue

        data = resp["data"]
        if data is None:
            engine_results.append({"engine": eng, "error": "Empty response from OpenSERP"})
            continue
        all_results = data.get("results", [])
        organic = [_flatten_position(r) for r in all_results if r.get("type") != "ad"]
        ads     = [_flatten_position(r) for r in all_results if r.get("type") == "ad"]

        rank, found_url, matched = _find_rank(organic, target)

        engine_results.append({
            "engine":         eng,
            "rank":           rank,
            "found_url":      found_url,
            "matched_result": matched,
            "total_organic":  len(organic),
            "total_ads":      len(ads),
            "meta":           data.get("meta", {}),
            "pagination":     data.get("pagination", {}),
            "results":        organic,
            "ads":            ads,
        })

    return {
        "keyword":        keyword,
        "domain":         target,
        "engine_results": engine_results,
    }


@app.get("/serp")
async def raw_serp(
    keyword: str           = Q(...,             description="Search query"),
    engine:  str           = Q(default="duckduckgo"),
    lang:    Optional[str] = Q(default=None),
    date:    Optional[str] = Q(default=None),
    file:    Optional[str] = Q(default=None),
    site:    Optional[str] = Q(default=None),
    limit:   int           = Q(default=100, le=100),
    start:   int           = Q(default=0),
    format:  Optional[str] = Q(default=None, description="json|markdown|text|ndjson"),
):
    """Raw SERP results for a query — no domain matching."""
    path = ENGINE_PATHS.get(engine, engine)
    params: dict = {"text": keyword, "limit": limit, "start": start}
    if lang:   params["lang"]   = lang
    if date:   params["date"]   = date
    if file:   params["file"]   = file
    if site:   params["site"]   = site
    if format: params["format"] = format

    async with httpx.AsyncClient() as client:
        try:
            r = await client.get(f"{OPENSERP}/{path}/search", params=params, timeout=30)
            r.raise_for_status()
            return r.json()
        except httpx.HTTPStatusError as e:
            raise HTTPException(status_code=e.response.status_code, detail=e.response.text)
        except Exception as e:
            raise HTTPException(status_code=502, detail=str(e))


@app.get("/image")
async def image_search(
    keyword:  str          = Q(...),
    engines:  List[str]    = Q(default=["duckduckgo"]),
    lang:     Optional[str] = Q(default=None),
    limit:    int           = Q(default=20, le=100),
):
    """Image search across one or more engines."""
    params: dict = {"text": keyword, "limit": limit}
    if lang: params["lang"] = lang

    async with httpx.AsyncClient() as client:
        raw = await asyncio.gather(
            *[_query_image(client, eng, params) for eng in engines]
        )

    return {
        "keyword": keyword,
        "engines": [
            {
                "engine": r["engine"],
                "error":  r["error"],
                "results": (r["data"] or {}).get("results", []) if not r["error"] else [],
                "meta":    (r["data"] or {}).get("meta", {})    if not r["error"] else {},
            }
            for r in raw
        ],
    }


@app.get("/mega")
async def mega_search(
    keyword: str           = Q(...),
    domain:  Optional[str] = Q(default=None, description="Highlight this domain in clusters"),
    mode:    str           = Q(default="balanced", description="fast|any|balanced"),
    limit:   int           = Q(default=10, le=100),
    dedupe:  bool          = Q(default=True),
    merge:   bool          = Q(default=True),
):
    """
    Cross-engine aggregated search with deduplication clusters.
    Optionally highlights where `domain` appears across engines.
    """
    params = {
        "text":   keyword,
        "limit":  limit,
        "mode":   mode,
        "dedupe": str(dedupe).lower(),
        "merge":  str(merge).lower(),
    }
    async with httpx.AsyncClient() as client:
        try:
            r = await client.get(f"{OPENSERP}/mega/search", params=params, timeout=60)
            r.raise_for_status()
            data = r.json()

            if domain:
                target = _normalize(domain)
                domain_clusters = []
                for cluster in data.get("clusters", []):
                    if _matches(cluster.get("canonical_url", ""), target) or \
                       _matches(cluster.get("domain", ""), target):
                        domain_clusters.append(cluster)
                data["domain_hits"] = domain_clusters

            return data
        except httpx.HTTPStatusError as e:
            raise HTTPException(status_code=e.response.status_code, detail=e.response.text)
        except Exception as e:
            raise HTTPException(status_code=502, detail=str(e))
