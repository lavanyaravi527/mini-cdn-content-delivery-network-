# 🌐 Mini CDN — Computer Networks Project

A simulated Content Delivery Network (CDN) built with FastAPI and Python, demonstrating core CDN concepts: edge caching, cache TTL/invalidation, load balancing, and latency simulation.

---

## Architecture

```
Client
  │
  ▼
Router / Load Balancer  (port 9000)   ← nearest (default, Dijkstra) / hash / round-robin
  │           │           │
  ▼           ▼           ▼
Edge-1      Edge-2      Edge-3        ← caching layer (ports 8001–8003)
(10ms)      (25ms)      (50ms)        ← simulated latency per region
  │           │           │
  └─────┬─────┘           │
        └──────────────┬──┘
                       ▼
               Origin Server          (port 8000)  ← actual file storage
```

## Components

| File | Role |
|---|---|
| `config.json` | Central config — ports, TTL, latency, edge count |
| `origin/app.py` | Origin server — serves files from `origin/files/` |
| `edge/edge_server.py` | Edge server — caches files, simulates latency |
| `router/load_balancer.py` | Router — load balancer (hash / round-robin) |
| `dashboard/` | Real-time monitoring dashboard |
| `tests/benchmark.py` | Performance benchmarking script |
| `run_all.py` | One-click launcher for all services |

## Key Concepts Demonstrated

- **Cache Hit/Miss** — edge serves from cache vs. fetches from origin
- **TTL (Time-To-Live)** — cached entries expire after 30 seconds
- **Cache Invalidation** — manually evict files from edge caches
- **Simulated Latency** — each edge has a regional delay (10/25/50ms)
- **Nearest-Edge Routing (default)** — the router runs Dijkstra over the region graph in `config.json` (`topology.links`, RTT in ms) and sends the client to the edge with the lowest cost (network path + the edge's own latency). Request 1 = MISS on the closest edge (fetched from origin); request 2 = HIT on that same edge. Once every edge holds the file, each client is still served by its closest edge. If the closest edge is down, the next-closest is used. Pick a client location with the `X-Client-Region` header (or `?region=`) — the dashboard has a dropdown. `GET /route` shows the ranking per region.
- **Other strategies** — `hash`: same file always goes to the same edge, so repeat requests are HITs. `round-robin`: cycles across 3 edges; each edge has its own cache, so a file is only a HIT once the cycle returns to an edge that already has it (within the TTL)
- **Peer Fetch (tiered caching)** — when an edge misses, it asks its peer edges (closest first, by the same Dijkstra topology) for a fresh copy *before* going to the origin. If a peer has it, the edge copies it and the origin is never contacted; the copy keeps the original's age, so the TTL is not extended. Peers answer from their own cache only (`GET /peer/<file>` returns 404 if not cached), so there are no request loops, and a dead or slow peer is simply skipped. Try it: request a file from `US-East`, then from `EU-West` → `X-Cache-Source: peer`. Toggle it with `peering.enabled` in `config.json`.
- **Parallel Stats Aggregation** — router collects stats from all edges concurrently

## Setup

```bash
pip install fastapi uvicorn httpx
```

## Running the Project

### Option 1: Run All Services with One Command (Recommended)

Run the orchestrator script:

```bash
python run_all.py
```
*(Or simply double-click `start.bat` on Windows)*

This will:
- Check and free any occupied ports automatically (`8000`, `8001`, `8002`, `8003`, `9000`, and `5000`).
- Start the Origin server, all 3 Edge servers, the Router, and the Dashboard.
- Automatically launch the interactive dashboard in your browser at `http://127.0.0.1:5000`.
- Gracefully stop all background services when you press `Ctrl + C`.

---

### Option 2: Run Each Server Manually (5 Terminals)

If you prefer running each node in its own terminal window:

```bash
# Terminal 1 — Origin Server
cd origin
python app.py

# Terminal 2 — Edge Server 1 (US-East, 10ms)
cd edge
python edge_server.py --edge-id edge-1

# Terminal 3 — Edge Server 2 (EU-West, 25ms)
cd edge
python edge_server.py --edge-id edge-2

# Terminal 4 — Edge Server 3 (AP-South, 50ms)
cd edge
python edge_server.py --edge-id edge-3

# Terminal 5 — Router
cd router
python load_balancer.py
```

Then open `dashboard/index.html` in your browser.

## Testing

```bash
# Basic request (goes through router → edge → origin on first request)
curl http://127.0.0.1:9000/files/index.html

# Pretend to be a client in Asia (closest edge = edge-3)
curl -I -H "X-Client-Region: AP-South" http://127.0.0.1:9000/files/index.html

# Check cache headers
curl -I http://127.0.0.1:9000/files/index.html
# X-Cache: MISS (first request)
# X-Cache: HIT  (subsequent requests within TTL)

# Run benchmark
cd tests
python benchmark.py --requests 100

# View stats
curl http://127.0.0.1:9000/stats

# Invalidate a file from all edges
curl -X POST http://127.0.0.1:9000/invalidate/index.html
```

## Response Headers

Every response includes:
- `X-Cache: HIT` or `X-Cache: MISS` (MISS = not in the serving edge's own cache)
- `X-Cache-Source: edge-cache | peer | origin` (where the bytes really came from)
- `X-Peer-ID: edge-1` (only when `X-Cache-Source: peer`)
- `X-Edge-ID: edge-1` (which edge served the request)
- `X-Latency-Simulated: 10ms` (simulated regional delay)
- `X-Router: mini-cdn-router` (added by the router)

## Config Reference (`config.json`)

```json
{
  "router": { "strategy": "nearest" },   // or "hash" / "round-robin"
  "topology": { "default_client_region": "US-East",
                "links": [ { "a": "US-East", "b": "EU-West", "ms": 80 } ] },
  "cache": { "ttl_seconds": 30 },
  "peering": { "enabled": true, "timeout_seconds": 2 },   // peer fetch between edges
  "edge_servers": [
    { "latency_ms": 10 }
  ]
}
```
