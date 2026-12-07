# 🌐 Mini CDN — Computer Networks Project

A simulated **Content Delivery Network (CDN)** built using Python and FastAPI. This project demonstrates important CDN concepts such as edge caching, cache TTL, cache invalidation, load balancing, peer fetching, and network latency simulation.

## 🏗️ Architecture

The Mini CDN consists of a client, router/load balancer, three edge servers, and an origin server.

```text
                    Client
                       |
                       v
              Router / Load Balancer
                    Port 9000
                       |
          +------------+------------+
          |            |            |
          v            v            v
       Edge-1       Edge-2       Edge-3
       10 ms        25 ms        50 ms
      Port 8001    Port 8002    Port 8003
          |            |            |
          +------------+------------+
                       |
                       v
                 Origin Server
                   Port 8000
```

- **Client:** Sends requests for files through the router.
- **Router / Load Balancer:** Selects the appropriate edge server based on the routing strategy.
- **Edge Servers:** Cache frequently requested files to reduce response time.
- **Origin Server:** Stores the original files and provides them when they are unavailable in edge caches.

## 📁 Project Structure

| File / Directory | Description |
|---|---|
| `config.json` | Central configuration for ports, TTL, latency, and edge servers |
| `origin/app.py` | Origin server that serves files from `origin/files/` |
| `edge/edge_server.py` | Edge server implementation with caching and latency simulation |
| `router/load_balancer.py` | Router and load balancing implementation |
| `dashboard/` | Real-time monitoring dashboard |
| `tests/benchmark.py` | Performance benchmarking script |
| `run_all.py` | One-click launcher for all services |
| `start.bat` | Windows batch launcher |

## ⚙️ Key Features and Computer Network Concepts

### 1. Edge Caching
Frequently requested files are stored in edge servers, allowing subsequent requests to be served without repeatedly contacting the origin server.

### 2. Cache Hit and Cache Miss
- **Cache HIT:** Requested file is available in the edge cache.
- **Cache MISS:** Requested file is not available in the serving edge's cache and must be fetched.

### 3. Time-To-Live (TTL)
Cached files automatically expire after a configured period. The default TTL is 30 seconds.

### 4. Cache Invalidation
Allows cached files to be manually removed from edge servers to ensure updated content can be retrieved.

### 5. Simulated Network Latency
Each edge server represents a different geographical region with simulated latency:

| Edge Server | Region | Latency |
|---|---|---|
| Edge-1 | US-East | 10 ms |
| Edge-2 | EU-West | 25 ms |
| Edge-3 | AP-South | 50 ms |

### 6. Load Balancing Strategies

The router supports three strategies:

- **Nearest Edge (Default):** Uses Dijkstra's shortest-path algorithm to select the edge with the lowest network cost, including the edge's simulated latency.
- **Hash-Based Routing:** Routes the same file to the same edge server.
- **Round-Robin Routing:** Distributes requests across edge servers sequentially.

If the nearest edge is unavailable, the router attempts to use the next-closest available edge.

### 7. Peer Fetching (Tiered Caching)

When an edge server experiences a cache miss, it first checks peer edge servers for a fresh cached copy before contacting the origin server.

- Reduces unnecessary requests to the origin.
- Uses Dijkstra-based peer selection.
- Preserves the original cache age and TTL.
- Skips unavailable or slow peers.

Peer fetching can be enabled or disabled through `config.json`.

### 8. Parallel Statistics Aggregation

The router collects monitoring statistics from all edge servers concurrently, improving the efficiency of statistics collection.

## 🛠️ Technologies Used

- **Programming Language:** Python
- **Backend Framework:** FastAPI
- **Server:** Uvicorn
- **HTTP Client:** HTTPX
- **Frontend:** HTML, CSS, JavaScript (dashboard)
- **Networking Concepts:** CDN, caching, load balancing, routing, latency simulation
- **Algorithm:** Dijkstra's Shortest Path Algorithm

## 🚀 Installation and Setup

### Prerequisites

- Python 3.x
- pip package manager

### Install Dependencies

```bash
pip install fastapi uvicorn httpx
```

## ▶️ Running the Project

### Option 1: Run All Services (Recommended)

Execute the orchestrator:

```bash
python run_all.py
```

Alternatively, on Windows, double-click:

```text
start.bat
```

The launcher automatically:

- Checks and frees occupied ports (8000, 8001, 8002, 8003, 9000, and 5000).
- Starts the Origin Server.
- Starts all three Edge Servers.
- Starts the Router / Load Balancer.
- Launches the interactive dashboard in your browser at `http://127.0.0.1:5000`.
- Gracefully stops background services when `Ctrl + C` is pressed.

### Option 2: Run Services Manually

Open five separate terminal windows.

**Terminal 1 – Origin Server**

```bash
cd origin
python app.py
```

**Terminal 2 – Edge Server 1**

```bash
cd edge
python edge_server.py --edge-id edge-1
```

**Terminal 3 – Edge Server 2**

```bash
cd edge
python edge_server.py --edge-id edge-2
```

**Terminal 4 – Edge Server 3**

```bash
cd edge
python edge_server.py --edge-id edge-3
```

**Terminal 5 – Router**

```bash
cd router
python load_balancer.py
```

Open the dashboard using:

```text
dashboard/index.html
```

## 🧪 Testing and Demonstration

### 1. Basic File Request

```bash
curl http://127.0.0.1:9000/files/index.html
```

### 2. Simulate a Client in Asia

```bash
curl -I -H "X-Client-Region: AP-South" http://127.0.0.1:9000/files/index.html
```

### 3. Check Cache Status

```bash
curl -I http://127.0.0.1:9000/files/index.html
```

Expected behavior:

- First request: `X-Cache: MISS`
- Subsequent request: `X-Cache: HIT` (provided the cached entry is still valid).

### 4. Run Performance Benchmark

```bash
cd tests
python benchmark.py --requests 100
```

### 5. View Server Statistics

```bash
curl http://127.0.0.1:9000/stats
```

### 6. Invalidate a Cached File

```bash
curl -X POST http://127.0.0.1:9000/invalidate/index.html
```

## 📊 Response Headers

Every response provides useful information about caching and routing.

| Header | Description |
|---|---|
| `X-Cache` | Indicates HIT or MISS |
| `X-Cache-Source` | Identifies the source: edge-cache, peer, or origin |
| `X-Peer-ID` | Identifies the peer edge when peer fetching is used |
| `X-Edge-ID` | Identifies the edge server handling the request |
| `X-Latency-Simulated` | Displays the simulated regional latency |
| `X-Router` | Identifies the Mini CDN router |

## 🔧 Configuration

The `config.json` file controls the CDN's behavior.

Example configuration:

```json
{
  "router": {
    "strategy": "nearest"
  },
  "topology": {
    "default_client_region": "US-East",
    "links": [
      {
        "a": "US-East",
        "b": "EU-West",
        "ms": 80
      }
    ]
  },
  "cache": {
    "ttl_seconds": 30
  },
  "peering": {
    "enabled": true,
    "timeout_seconds": 2
  },
  "edge_servers": [
    {
      "latency_ms": 10
    }
  ]
}
```

Supported routing strategies:

- `nearest`
- `hash`
- `round-robin`

## 🎯 Learning Outcomes

This project demonstrates the practical implementation of:

- Content Delivery Network architecture.
- Distributed caching mechanisms.
- Cache expiration and invalidation.
- Load balancing techniques.
- Dijkstra's shortest-path routing algorithm.
- Peer-to-peer communication between edge servers.
- Network latency simulation.
- Parallel monitoring and statistics aggregation.

## 👩‍💻 Project Information

**Project Name:** Mini CDN – Content Delivery Network  
**Domain:** Computer Networks  
**Language:** Python  
**Framework:** FastAPI

---

*This project is developed for academic purposes to demonstrate the working principles and fundamental concepts of a Content Delivery Network.*
