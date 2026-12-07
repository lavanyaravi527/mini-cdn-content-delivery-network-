"""
load_balancer.py — Mini CDN Router / Load Balancer
=====================================================
Sits in front of the 3 edge servers and distributes client requests
using nearest-edge (Dijkstra), hash or round-robin routing.

Run:
    uvicorn load_balancer:app --port 9000
or via the __main__ block:
    python router/load_balancer.py
"""

import asyncio
import heapq
import json
import threading
import zlib
from pathlib import Path

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Response, Request
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware

# ---------------------------------------------------------------------------
# Bootstrap — locate config.json (walk up from this file's directory)
# ---------------------------------------------------------------------------

def _find_config() -> Path:
    """Walk up the directory tree from this file until config.json is found."""
    candidate = Path(__file__).resolve().parent
    for _ in range(5):  # search at most 5 levels up
        cfg = candidate / "config.json"
        if cfg.exists():
            return cfg
        candidate = candidate.parent
    raise FileNotFoundError(
        "config.json not found in any ancestor of the router directory."
    )


_config_path = _find_config()
with _config_path.open() as _f:
    _config = json.load(_f)

# Edge servers come from config.json under the "edge_servers" key.
# Each entry has host + port; we build a "url" field for convenience.
EDGE_SERVERS: list[dict] = _config["edge_servers"]
for _e in EDGE_SERVERS:
    if "url" not in _e:
        _e["url"] = f"http://{_e['host']}:{_e['port']}"
ROUTER_PORT: int = _config.get("router", {}).get("port", 9000)
TIMEOUT: float = _config.get("router", {}).get("timeout_seconds", 10.0)

# "hash"        -> the same file always goes to the same edge, so the 2nd request
#                  for a file is a cache HIT (how real CDNs keep caches warm).
# "round-robin" -> cycles edge-1 -> edge-2 -> edge-3. Every edge has its OWN cache,
#                  so a file only becomes a HIT on the 4th request (if still within TTL).
# "nearest"     -> (default) route the client to the edge with the lowest network
#                  cost (Dijkstra over the region graph in config.json "topology").
#                  1st request = MISS on the closest edge (fetched from origin),
#                  2nd request = HIT on that SAME edge. Once every edge holds the
#                  file, each client is still served by the edge closest to them.
STRATEGY: str = _config.get("router", {}).get("strategy", "nearest")
if STRATEGY not in ("nearest", "hash", "round-robin"):
    STRATEGY = "nearest"

# ---------------------------------------------------------------------------
# Network topology + Dijkstra (used by the "nearest" strategy)
# ---------------------------------------------------------------------------
# Each edge lives in a region. Regions are connected by weighted links (RTT in
# ms). A client says which region it is in (X-Client-Region header or ?region=),
# and Dijkstra finds the cheapest path from that region to every edge's region.
_topo = _config.get("topology", {})
DEFAULT_REGION: str = _topo.get(
    "default_client_region", EDGE_SERVERS[0].get("region", "US-East")
)
_GRAPH: dict[str, dict[str, float]] = {}
for _link in _topo.get("links", []):
    _GRAPH.setdefault(_link["a"], {})[_link["b"]] = float(_link["ms"])
    _GRAPH.setdefault(_link["b"], {})[_link["a"]] = float(_link["ms"])
for _e in EDGE_SERVERS:
    _GRAPH.setdefault(_e.get("region", _e["id"]), {})
KNOWN_REGIONS = sorted(_GRAPH)


def dijkstra(source: str) -> tuple[dict[str, float], dict[str, str]]:
    """Classic Dijkstra. Returns (distance_ms, previous_hop) for every region."""
    dist = {node: float("inf") for node in _GRAPH}
    prev: dict[str, str] = {}
    dist[source] = 0.0
    heap = [(0.0, source)]
    while heap:
        d, node = heapq.heappop(heap)
        if d > dist[node]:
            continue
        for nxt, w in _GRAPH[node].items():
            nd = d + w
            if nd < dist[nxt]:
                dist[nxt] = nd
                prev[nxt] = node
                heapq.heappush(heap, (nd, nxt))
    return dist, prev


def _path(prev: dict[str, str], source: str, target: str) -> list[str]:
    hops = [target]
    while hops[-1] != source and hops[-1] in prev:
        hops.append(prev[hops[-1]])
    return list(reversed(hops))


def rank_edges_by_distance(client_region: str) -> list[dict]:
    """
    Every edge, cheapest first.
    cost = network path (Dijkstra) + the edge's own simulated latency_ms.
    """
    if client_region not in _GRAPH:
        client_region = DEFAULT_REGION
    dist, prev = dijkstra(client_region)
    ranked = []
    for e in EDGE_SERVERS:
        region = e.get("region", e["id"])
        net = dist.get(region, float("inf"))
        ranked.append({
            "edge": e,
            "network_ms": net,
            "cost_ms": net + float(e.get("latency_ms", 0)),
            "path": _path(prev, client_region, region) if net != float("inf") else [],
        })
    ranked.sort(key=lambda r: r["cost_ms"])
    return ranked

# ---------------------------------------------------------------------------
# Round-robin counter (thread-safe, works for async too since GIL protects
# simple integer reads; we add a threading.Lock for explicit safety)
# ---------------------------------------------------------------------------

_rr_lock = threading.Lock()
_rr_index = 0  # mutable state protected by _rr_lock


def _next_edge() -> dict:
    """Return the next edge server dict in round-robin order."""
    global _rr_index
    with _rr_lock:
        edge = EDGE_SERVERS[_rr_index % len(EDGE_SERVERS)]
        _rr_index += 1
    return edge


def _edge_order(filename: str, client_region: str = "") -> list[dict]:
    """
    Return edges in the order they should be tried for this request.
    The first one is the preferred edge; the rest are failover candidates.
    """
    n = len(EDGE_SERVERS)
    if STRATEGY == "nearest":
        return [r["edge"] for r in rank_edges_by_distance(client_region)]
    if STRATEGY == "hash":
        start = zlib.crc32(filename.encode()) % n   # deterministic per filename
    else:
        start = EDGE_SERVERS.index(_next_edge())
    return [EDGE_SERVERS[(start + i) % n] for i in range(n)]


# ---------------------------------------------------------------------------
# Stats (simple in-memory counters)
# ---------------------------------------------------------------------------

router_stats: dict = {
    "total_requests": 0,
    "requests_per_edge": {e["id"]: 0 for e in EDGE_SERVERS},
    "strategy": STRATEGY,
}

_stats_lock = threading.Lock()


def _record_request(edge_id: str) -> None:
    """Increment in-memory counters for a completed proxy request."""
    with _stats_lock:
        router_stats["total_requests"] += 1
        router_stats["requests_per_edge"][edge_id] = (
            router_stats["requests_per_edge"].get(edge_id, 0) + 1
        )


# ---------------------------------------------------------------------------
# FastAPI application
# ---------------------------------------------------------------------------

# One shared client: re-uses connections instead of opening a new one per request.
# trust_env=False stops httpx from consulting Windows proxy settings, which was
# adding ~1 second to every local request.
client = httpx.AsyncClient(timeout=TIMEOUT, trust_env=False)

app = FastAPI(
    title="Mini CDN Router",
    description="Load balancer for the mini CDN edge servers.",
    version="1.0.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Cache", "X-Cache-Source", "X-Peer-ID", "X-Edge-ID", "X-Router",
                    "X-Latency-Simulated", "Content-Type",
                    "X-Client-Region", "X-Route-Path", "X-Route-Cost-ms"],
)


# ---------------------------------------------------------------------------
# Helper: fetch a single edge's /stats (used by GET /stats)
# ---------------------------------------------------------------------------

async def _fetch_edge_stats(client: httpx.AsyncClient, edge: dict) -> dict:
    """
    Attempt to GET /stats from the given edge server.
    Returns the parsed JSON dict, or {"error": "unreachable"} on failure.
    """
    try:
        url = f"{edge['url']}/stats"
        resp = await client.get(url, timeout=TIMEOUT)
        resp.raise_for_status()
        return resp.json()
    except Exception:
        return {"error": "unreachable"}


# ---------------------------------------------------------------------------
# Helper: POST invalidation to a single edge
# ---------------------------------------------------------------------------

async def _post_invalidate(
    client: httpx.AsyncClient, edge: dict, path: str
) -> dict:
    """
    POST to /invalidate/<path> on one edge.
    Returns the edge id and either the JSON body or an error marker.
    """
    try:
        url = f"{edge['url']}/{path}"
        resp = await client.post(url, timeout=TIMEOUT)
        resp.raise_for_status()
        return {"edge_id": edge["id"], "result": resp.json()}
    except Exception as exc:
        return {"edge_id": edge["id"], "error": str(exc)}


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

def _client_region(request: Request) -> str:
    """Region the client says it is in (header or ?region=), else the default."""
    region = request.headers.get("X-Client-Region") or request.query_params.get("region")
    return region if region in _GRAPH else DEFAULT_REGION


@app.get("/files/{filename}", summary="Proxy file request to an edge")
async def proxy_file(filename: str, request: Request):
    """
    Pick the edge (nearest / hash / round-robin, see config.json), forward the
    request and return the edge's response. Falls over to the next-best edge if
    one is down.

    With the default "nearest" strategy the edge is chosen with Dijkstra from
    the client's region, so the same client always lands on the same edge:
    request 1 -> MISS (edge pulls from origin), request 2 -> HIT on that edge.

    Preserved response headers: X-Cache, X-Cache-Source, X-Peer-ID, X-Edge-ID, X-Latency-Simulated, Content-Type.
    Added response headers: X-Router, X-Client-Region, X-Route-Path, X-Route-Cost-ms.
    """
    region = _client_region(request)
    ranking = {r["edge"]["id"]: r for r in rank_edges_by_distance(region)}

    edge_resp = None
    edge = None
    last_exc = None
    for edge in _edge_order(filename, region):
        try:
            edge_resp = await client.get(f"{edge['url']}/files/{filename}")
            break
        except httpx.RequestError as exc:
            last_exc = exc

    if edge_resp is None:
        raise HTTPException(status_code=502, detail=f"No edge server reachable: {last_exc}")

    _record_request(edge["id"])

    route = ranking[edge["id"]]
    headers_to_forward = {
        "X-Cache": edge_resp.headers.get("X-Cache", "UNKNOWN"),
        "X-Cache-Source": edge_resp.headers.get("X-Cache-Source", ""),
        "X-Peer-ID": edge_resp.headers.get("X-Peer-ID", ""),
        "X-Edge-ID": edge_resp.headers.get("X-Edge-ID", edge["id"]),
        "X-Latency-Simulated": edge_resp.headers.get("X-Latency-Simulated", ""),
        "Content-Type": edge_resp.headers.get("Content-Type", "application/octet-stream"),
        "X-Router": "mini-cdn-router",
        "X-Client-Region": region,
        "X-Route-Path": ">".join(route["path"]),
        "X-Route-Cost-ms": str(round(route["cost_ms"])),
    }

    return Response(
        content=edge_resp.content,
        status_code=edge_resp.status_code,
        headers=headers_to_forward,
    )


@app.get("/route", summary="Show which edge each client region would be routed to")
async def show_routes(region: str = ""):
    """Debug helper: Dijkstra ranking of all edges (optionally for one region)."""
    regions = [region] if region in _GRAPH else KNOWN_REGIONS
    return {
        "strategy": STRATEGY,
        "routes": {
            r: [
                {"edge": x["edge"]["id"], "cost_ms": round(x["cost_ms"]),
                 "path": ">".join(x["path"])}
                for x in rank_edges_by_distance(r)
            ]
            for r in regions
        },
    }


@app.get("/stats", summary="Aggregated stats from router + all edges")
async def get_stats():
    """
    Return the router's own statistics merged with stats fetched from
    every edge server.  Parallel requests are made via asyncio.gather so
    a slow / unreachable edge doesn't block the others.
    """
    edge_results = await asyncio.gather(
        *[_fetch_edge_stats(client, edge) for edge in EDGE_SERVERS]
    )

    edge_stats_map = {
        EDGE_SERVERS[i]["id"]: edge_results[i]
        for i in range(len(EDGE_SERVERS))
    }

    return JSONResponse(
        content={
            "total_requests": router_stats["total_requests"],
            "requests_per_edge": router_stats["requests_per_edge"],
            "strategy": router_stats["strategy"],
            "regions": KNOWN_REGIONS,
            "edge_stats": edge_stats_map,
            "router": router_stats,
            "edges": edge_stats_map,
        }
    )


@app.get("/health", summary="Router health check")
async def health():
    """Simple liveness check — always returns 200 if the router is running."""
    return {"status": "ok", "server": "router", "strategy": STRATEGY}


@app.post("/invalidate/{filename}", summary="Broadcast cache invalidation for one file")
async def invalidate_file(filename: str):
    """
    Broadcast a POST /invalidate/<filename> to ALL edge servers in parallel.
    Returns a per-edge result map so the caller can see which edges acknowledged.
    """
    results = await asyncio.gather(
        *[_post_invalidate(client, edge, f"invalidate/{filename}") for edge in EDGE_SERVERS]
    )

    return {
        "filename": filename,
        "invalidated_on": results,
    }


@app.post("/invalidate-all", summary="Broadcast full cache flush to all edges")
async def invalidate_all():
    """
    Broadcast a POST /invalidate-all to every edge server in parallel.
    Useful for flushing the entire cache after a content deployment.
    """
    results = await asyncio.gather(
        *[_post_invalidate(client, edge, "invalidate-all") for edge in EDGE_SERVERS]
    )

    return {"invalidated_on": results}


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    uvicorn.run(
        app,
        host="127.0.0.1",
        port=ROUTER_PORT,
        reload=False,
        log_level="info",
    )
