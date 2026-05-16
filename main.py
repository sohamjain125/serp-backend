from urllib.parse import urlparse

import requests
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"http://localhost:\d+",
    allow_methods=["GET"],
    allow_headers=["*"],
)

OPENSERP_BASE = "http://localhost:7000"
LIMIT = 100

_ENGINE_PATH = {"duckduckgo": "duck", "bing": "bing"}


def _remove_www(host: str) -> str:
    return host[4:] if host.startswith("www.") else host


def _normalize_domain(raw: str) -> str:
    raw = raw.strip()
    if "://" in raw:
        raw = urlparse(raw).netloc or raw
    return _remove_www(raw.split("/")[0])


def _domain_matches(url: str, target: str) -> bool:
    try:
        full = url if "://" in url else f"https://{url}"
        host = _remove_www(urlparse(full).netloc.lower())
        return host == target or host.endswith(f".{target}")
    except Exception:
        return False


@app.get("/check")
def check_rank(
    keyword: str = Query(...),
    domain: str = Query(...),
    engine: str = Query("duckduckgo"),
):
    path = _ENGINE_PATH.get(engine, engine)
    try:
        resp = requests.get(
            f"{OPENSERP_BASE}/{path}/search",
            params={"text": keyword, "limit": LIMIT},
            timeout=30,
        )
        resp.raise_for_status()
    except requests.RequestException as e:
        raise HTTPException(status_code=502, detail=str(e))

    raw_results = resp.json().get("results", [])
    normalized = _normalize_domain(domain)

    rank = None
    found_url = None
    organic = []

    for r in raw_results:
        if r.get("type") == "ad":
            continue
        organic.append({
            "position": (r.get("position") or {}).get("absolute"),
            "title": r.get("title", ""),
            "url": r.get("url", ""),
            "domain": r.get("domain", ""),
            "snippet": r.get("snippet", ""),
        })
        if rank is None:
            if _domain_matches(r.get("url", ""), normalized) or _domain_matches(r.get("domain", ""), normalized):
                rank = (r.get("position") or {}).get("absolute") or r.get("rank")
                found_url = r.get("url", "")

    return {
        "keyword": keyword,
        "domain": normalized,
        "engine": engine,
        "rank": rank,
        "found_url": found_url,
        "total_checked": len(organic),
        "results": organic,
    }
