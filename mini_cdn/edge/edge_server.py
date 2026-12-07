"""
edge_server.py — FastAPI edge server for the mini CDN project.

Each edge server instance acts as a caching proxy between the client and the
origin server.  Multiple instances can be launched with different --edge-id
values (e.g. edge-1, edge-2, edge-3); each reads its own host/port/latency
from config.json.

Usage:
    python edge_server.py --edge-id edge-1
"""

import argparse
import asyncio
import heapq
import json
import time
from pathlib import Path

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse, Response

# ---------------------------------------------------------------------------
# Bootstrap: parse --edge-id early so the app can be configured at import time
# ---------------------------------------------------------------------------

def _parse_args() -> argparse.Namespace:
    """Parse command-line arguments.  Called once at module level."""
    parser = argparse.ArgumentParser(description="Mini-CDN edge server")
    parser.add_argument(
        "--edge-id",
        required=True,
        help="Identifier for this edge node (e.g. edge-1).  Must match an "
             "entry in config.json.",
    )
    return parser.parse_args()


def _find_config() -> Path:
    """Return the path to config.json, searching parent directories."""
    here = Path(__file__).resolve().parent
    for directory in [here, *here.parents]:
        candidate = directory / "config.json"
        if candidate.exists():
            return candidate
    raise FileNotFoundError(
        "config.json not found in any parent directory of edge_server.py"
    )


def _load_config(edge_id: str) -> dict:
    """
    Load config.json and extract the settings relevant to *this* edge node.

    Returns a dict with keys:
        edge_id, region, host, port, latency_ms, origin_url, ttl_seconds
    """
    config_path = _find_config()
    with config_path.open() as fh:
        config = json.load(fh)

    # Find the edge entry whose id matches the supplied --edge-id argument.
    # config.json uses the key "edge_servers" for the list of edge nodes.
    edge_cfg = None
    for entry in config.get("edge_servers", []):
        if entry["id"] == edge_id:
            edge_cfg = entry
            break

    if edge_cfg is None:
        raise ValueError(
            f"Edge ID '{edge_id}' not found in config.json.  "
            f"Available IDs: {[e['id'] for e in config.get('edge_servers', [])]}"
        )

    # Build the origin URL from host + port (config.json has no "url" key).
    origin_host = config["origin"]["host"]
    origin_port = config["origin"]["port"]
    origin_url: str = f"http://{origin_host}:{origin_port}"
    ttl_seconds: int = config["cache"]["ttl_seconds"]

    # ---- Peer edges (tiered caching) ----
    # Every OTHER edge in config.json is a peer.  They are sorted so the
    # cheapest (closest) peer in the region topology is asked first.
    my_region = edge_cfg.get("region", "unknown")
    peers = [
        {
            "id": e["id"],
            "region": e.get("region", "unknown"),
            "url": f"http://{e.get('host', '127.0.0.1')}:{int(e.get('port', 0))}",
        }
        for e in config.get("edge_servers", [])
        if e["id"] != edge_id
    ]
    peers = _sort_peers_by_distance(
        my_region, peers, config.get("topology", {}).get("links", [])
    )
    peering_cfg = config.get("peering", {})

    return {
        "edge_id": edge_cfg["id"],
        "region": my_region,
        "host": edge_cfg.get("host", "0.0.0.0"),
        "port": int(edge_cfg.get("port", 8001)),
        "latency_ms": int(edge_cfg.get("latency_ms", 0)),
        "origin_url": origin_url,
        "ttl_seconds": ttl_seconds,
        "peers": peers,
        "peering_enabled": bool(peering_cfg.get("enabled", True)),
        "peer_timeout": float(peering_cfg.get("timeout_seconds", 2)),
    }


def _sort_peers_by_distance(region: str, peers: list, links: list) -> list:
    """
    Order peer edges by network distance from *region* (Dijkstra over the
    topology links in config.json).  Peers in unknown regions go last.
    """
    graph: dict[str, dict[str, float]] = {}
    for link in links:
        graph.setdefault(link["a"], {})[link["b"]] = float(link["ms"])
        graph.setdefault(link["b"], {})[link["a"]] = float(link["ms"])

    dist = {region: 0.0}
    heap = [(0.0, region)]
    while heap:
        d, node = heapq.heappop(heap)
        if d > dist.get(node, float("inf")):
            continue
        for nxt, w in graph.get(node, {}).items():
            nd = d + w
            if nd < dist.get(nxt, float("inf")):
                dist[nxt] = nd
                heapq.heappush(heap, (nd, nxt))

    return sorted(peers, key=lambda p: dist.get(p["region"], float("inf")))


# Parse CLI args and load config at module level so that FastAPI can reference
# them when building routes.  When the module is imported (e.g. during testing)
# without the expected arguments, we fall back gracefully.
try:
    _args = _parse_args()
    CFG = _load_config(_args.edge_id)
except (SystemExit, ValueError, FileNotFoundError) as _exc:
    # Allows the module to be imported without crashing (useful for tests).
    CFG = {
        "edge_id": "unknown",
        "region": "unknown",
        "host": "0.0.0.0",
        "port": 8001,
        "latency_ms": 0,
        "origin_url": "http://localhost:8000",
        "ttl_seconds": 30,
        "peers": [],
        "peering_enabled": False,
        "peer_timeout": 2.0,
    }

# ---------------------------------------------------------------------------
# In-memory cache
# ---------------------------------------------------------------------------

# Structure: { filename: {"content": bytes, "content_type": str,
#                         "cached_at": float, "hits": int} }
cache: dict[str, dict] = {}

# ---------------------------------------------------------------------------
# In-memory stats
# ---------------------------------------------------------------------------

stats: dict = {
    "edge_id": CFG["edge_id"],
    "region": CFG["region"],
    "total_requests": 0,
    "cache_hits": 0,
    "cache_misses": 0,
    "peer_fetches": 0,    # local misses that were filled from a peer edge
    "origin_fetches": 0,  # local misses that had to go all the way to the origin
    "peer_served": 0,     # times this edge handed a file to a peer
    "latency_ms": CFG["latency_ms"],
}

# ---------------------------------------------------------------------------
# FastAPI application
# ---------------------------------------------------------------------------

# Shared client (connection re-use). trust_env=False skips Windows proxy lookups,
# which made every cache MISS take ~1 second.
http_client = httpx.AsyncClient(timeout=10.0, trust_env=False)

app = FastAPI(
    title="Mini-CDN Edge Server",
    description="Caching proxy edge node for the mini CDN project.",
    version="1.0.0",
)


# ---------------------------------------------------------------------------
# Helper utilities
# ---------------------------------------------------------------------------

def _is_cached(filename: str) -> bool:
    """Return True if *filename* is in the cache and its TTL has not expired."""
    if filename not in cache:
        return False
    age = time.time() - cache[filename]["cached_at"]
    return age < CFG["ttl_seconds"]


def _ttl_remaining(filename: str) -> float:
    """Return seconds remaining before the cached entry for *filename* expires."""
    if filename not in cache:
        return 0.0
    age = time.time() - cache[filename]["cached_at"]
    return max(0.0, CFG["ttl_seconds"] - age)


async def _fetch_from_peers(filename: str) -> dict | None:
    """
    Tiered caching: before bothering the origin, ask the other edges (closest
    first) whether they already hold a fresh copy of *filename*.

    Peers are queried through their /peer/<file> endpoint, which only ever
    answers from that peer's own cache (it never forwards to the origin or to
    other peers, so request loops are impossible).

    Returns {"peer_id", "content", "content_type", "age"} or None when no peer
    has it, a peer is down, or peering is disabled.
    """
    if not CFG["peering_enabled"]:
        return None

    for peer in CFG["peers"]:
        try:
            resp = await http_client.get(
                f"{peer['url']}/peer/{filename}", timeout=CFG["peer_timeout"]
            )
        except httpx.HTTPError:
            continue  # peer down / slow -> try the next one, then the origin
        if resp.status_code != 200:
            continue  # peer does not have it (404) -> try the next one
        try:
            age = float(resp.headers.get("X-Cache-Age", "0"))
        except ValueError:
            age = 0.0
        return {
            "peer_id": peer["id"],
            "content": resp.content,
            "content_type": resp.headers.get("content-type", "application/octet-stream"),
            "age": max(0.0, age),
        }
    return None


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.get("/files/{filename}", summary="Serve a file (cache-first)")
async def serve_file(filename: str) -> Response:
    """
    Main serving endpoint.

    1. Simulate network latency (asyncio.sleep).
    2. Check in-memory cache; return cached bytes on HIT.
    3. On MISS, ask the peer edges (closest first). If one has a fresh copy,
       copy it into this cache (keeping its age, so the TTL is not extended).
    4. Otherwise fetch from the origin server, populate cache, and return.

    Response headers added:
        X-Cache              : HIT | MISS   (MISS = not in THIS edge's cache)
        X-Cache-Source       : edge-cache | peer | origin
        X-Peer-ID            : <peer edge id>   (only when X-Cache-Source=peer)
        X-Edge-ID            : <edge_id>
        X-Latency-Simulated  : <latency_ms>ms
    """
    # Simulate edge-server network latency.
    if CFG["latency_ms"] > 0:
        await asyncio.sleep(CFG["latency_ms"] / 1000)

    stats["total_requests"] += 1

    # Common response headers present on every reply.
    base_headers = {
        "X-Edge-ID": CFG["edge_id"],
        "X-Latency-Simulated": f"{CFG['latency_ms']}ms",
    }

    # ---- Cache HIT ----
    if _is_cached(filename):
        entry = cache[filename]
        entry["hits"] += 1
        stats["cache_hits"] += 1

        return Response(
            content=entry["content"],
            media_type=entry["content_type"],
            headers={**base_headers, "X-Cache": "HIT", "X-Cache-Source": "edge-cache"},
        )

    # ---- Cache MISS ----
    stats["cache_misses"] += 1

    # ---- Tier 2: ask peer edges before going to the origin ----
    peer = await _fetch_from_peers(filename)
    if peer is not None:
        stats["peer_fetches"] += 1
        cache[filename] = {
            "content": peer["content"],
            "content_type": peer["content_type"],
            # Keep the peer's age so a copy of a copy never outlives the TTL
            # of the original fetch from the origin.
            "cached_at": time.time() - peer["age"],
            "hits": 0,
            "source": f"peer:{peer['peer_id']}",
        }
        return Response(
            content=peer["content"],
            media_type=peer["content_type"],
            headers={
                **base_headers,
                "X-Cache": "MISS",
                "X-Cache-Source": "peer",
                "X-Peer-ID": peer["peer_id"],
            },
        )

    # ---- Tier 3: fetch from origin ----
    origin_url = f"{CFG['origin_url']}/files/{filename}"

    err_headers = {**base_headers, "X-Cache": "MISS", "X-Cache-Source": "origin"}
    try:
        origin_resp = await http_client.get(origin_url)
    except httpx.RequestError as exc:
        return JSONResponse(
            status_code=502,
            content={"detail": f"Failed to reach origin server: {exc}"},
            headers=err_headers,
        )

    if origin_resp.status_code == 404:
        return JSONResponse(
            status_code=404,
            content={"detail": f"File '{filename}' not found on origin."},
            headers=err_headers,
        )

    if origin_resp.status_code != 200:
        return JSONResponse(
            status_code=502,
            content={"detail": f"Origin returned unexpected status {origin_resp.status_code}."},
            headers=err_headers,
        )

    # Preserve the Content-Type returned by the origin so the client receives
    # the same MIME type as if it had contacted the origin directly.
    content_type: str = origin_resp.headers.get(
        "content-type", "application/octet-stream"
    )
    content: bytes = origin_resp.content

    # Populate the cache entry for subsequent requests.
    stats["origin_fetches"] += 1
    cache[filename] = {
        "content": content,
        "content_type": content_type,
        "cached_at": time.time(),
        "hits": 0,
        "source": "origin",
    }

    return Response(
        content=content,
        media_type=content_type,
        headers={**base_headers, "X-Cache": "MISS", "X-Cache-Source": "origin"},
    )


@app.get("/peer/{filename}", summary="Serve a file to a PEER edge (cache only)")
async def peer_file(filename: str) -> Response:
    """
    Internal endpoint used by other edges for tiered caching.

    Answers ONLY from this edge's own cache: 200 with the bytes (plus the age of
    the entry in X-Cache-Age) if a fresh copy exists, otherwise 404.  It never
    contacts the origin or other peers, and it does not count as a client
    request in this edge's hit/miss statistics.
    """
    if not _is_cached(filename):
        return JSONResponse(status_code=404, content={"detail": "not cached on this edge"})

    entry = cache[filename]
    stats["peer_served"] += 1
    return Response(
        content=entry["content"],
        media_type=entry["content_type"],
        headers={
            "X-Edge-ID": CFG["edge_id"],
            "X-Cache-Age": f"{time.time() - entry['cached_at']:.3f}",
        },
    )


@app.get("/health", summary="Health check")
async def health() -> dict:
    """Return a simple liveness response indicating the server is running."""
    return {
        "status": "ok",
        "edge_id": CFG["edge_id"],
        "region": CFG["region"],
    }


@app.get("/stats", summary="Cache and request statistics")
async def get_stats() -> dict:
    """
    Return the current stats dict enriched with:
        - cache_size   : number of non-expired files currently in cache
        - cached_files : list of {filename, hits, ttl_remaining_seconds}
    """
    cached_files = [
        {
            "filename": fname,
            "hits": entry["hits"],
            "ttl_remaining_seconds": round(_ttl_remaining(fname), 2),
            "source": entry.get("source", "origin"),
        }
        for fname, entry in cache.items()
        if _is_cached(fname)  # omit stale entries from the listing
    ]

    return {
        **stats,
        "cache_size": len(cached_files),
        "cached_files": cached_files,
    }


@app.post("/invalidate/{filename}", summary="Invalidate a single cached file")
async def invalidate(filename: str) -> dict:
    """
    Remove *filename* from the in-memory cache.

    Idempotent: if the file is not cached on this edge, returns 200 with
    "was_cached": false (the router broadcasts to all edges, and most of them
    will not hold the file, so a 404 here was reported as an error).
    """
    was_cached = cache.pop(filename, None) is not None
    return {"invalidated": filename, "was_cached": was_cached}


@app.post("/invalidate-all", summary="Clear the entire cache")
async def invalidate_all() -> dict:
    """Remove every entry from the in-memory cache."""
    count = len(cache)
    cache.clear()
    return {"invalidated_count": count}


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    # Re-parse args to get the validated edge-id for this process.
    args = _parse_args()
    cfg = _load_config(args.edge_id)

    print(
        f"Starting edge server '{cfg['edge_id']}' "
        f"(region={cfg['region']}) on {cfg['host']}:{cfg['port']} "
        f"with {cfg['latency_ms']}ms simulated latency …"
    )

    uvicorn.run(
        "edge_server:app",
        host=cfg["host"],
        port=cfg["port"],
        reload=False,
    )
