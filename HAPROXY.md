# Running FlareSolverr in a Cluster with HAProxy

FlareSolverr stores browser sessions in the memory of the instance that created them. Cluster routing therefore has to be deterministic: after a session exists, every request for that session must reach its owning instance or fail. It must never silently open a replacement browser on another instance.

The current session protocol uses canonical owner-encoded session IDs:

```text
<owner>.v1.<32 lowercase hex characters>
```

Example:

```text
fs1.v1.9d3c5e0a2f534f4f9a8c3e2e46d78010
```

The owner is the instance's `FLARESOLVERR_INSTANCE_ID`. The random suffix is generated with `uuid4` and makes replacement sessions distinct.

## Required client workflow

1. Call `sessions.create` **without** a session ID.
2. Read the canonical ID from the response `session` field.
3. Send that exact ID on every later session-scoped request in both:
   - `X-FlareSolverr-Session`
   - JSON field `session` when the request has a JSON body
4. Destroy the session when finished.

Example:

```bash
CREATE_RESPONSE=$(curl -fsS -X POST http://localhost:8191/v1/sessions/create \
  -H 'Content-Type: application/json' \
  -d '{}')

SESSION_ID=$(printf '%s' "$CREATE_RESPONSE" | python -c 'import json,sys; print(json.load(sys.stdin)["session"])')

curl -fsS -X POST http://localhost:8191/v1/request/get \
  -H 'Content-Type: application/json' \
  -H "X-FlareSolverr-Session: $SESSION_ID" \
  -d "{\"cmd\":\"request.get\",\"session\":\"$SESSION_ID\",\"url\":\"https://example.com\"}"

curl -fsS -X DELETE "http://localhost:8191/v1/sessions/$SESSION_ID" \
  -H "X-FlareSolverr-Session: $SESSION_ID"
```

The Python client performs this body/header mirroring automatically after `client.sessions.create()` returns the server-generated ID.

Legacy arbitrary IDs such as `my-workflow-1` are rejected. Requests that reference a missing session return HTTP 404. A wrong-owner request returns HTTP 400 rather than creating an empty replacement browser. See [HAPROXY-API-MIGRATION.md](HAPROXY-API-MIGRATION.md) for migration examples.

## Backend configuration

Give every independently addressable FlareSolverr process a unique stable owner ID. Replicas with separate in-memory session stores must not share one owner ID.

```yaml
environment:
  - FLARESOLVERR_INSTANCE_ID=fs1
  - FLARESOLVERR_REQUIRE_SESSION_HEADER=true
  - AGENT_CHECK_HOST=0.0.0.0
  - AGENT_CHECK_PORT=8085
  - SESSION_MAX_COUNT=8
  - MAX_PARALLEL_REQUESTS=8
```

- `FLARESOLVERR_INSTANCE_ID` must match `^[a-z0-9][a-z0-9-]{0,23}$` and should normally match the owner-map key and HAProxy server name.
- `FLARESOLVERR_REQUIRE_SESSION_HEADER=true` is recommended in clusters. It rejects body/path-only session requests because HAProxy cannot route on a JSON body it does not inspect.
- `SESSION_MAX_COUNT` is required for capacity-aware placement.
- Size `MAX_PARALLEL_REQUESTS` separately; application concurrency, health state and HAProxy connection limits are related but not identical concepts.

## HAProxy architecture

Use two logical backends over the same physical instances:

- `placement`: headerless creates and stateless requests. Entries use normal weights plus agent-check, so new creates prefer instances with free session capacity.
- `owned`: established sessions. Entries have static weight zero and are selected only through the owner map. If the owner is unavailable there is no eligible fallback server, so HAProxy fails closed instead of redispatching the request to a wrong backend.

This architecture avoids stick tables entirely. Routing state does not expire, does not depend on HAProxy peers, and survives HAProxy reloads as long as every load balancer uses the same configuration and map.

### `haproxy.cfg`

```haproxy
global
    maxconn 4096

defaults
    mode http
    timeout connect 5s
    timeout client 180s
    timeout server 180s
    option httpchk GET /health
    http-check expect status 200

frontend fs
    bind *:8191
    acl has_id req.fhdr_cnt(X-FlareSolverr-Session) gt 0
    acl one_id req.fhdr_cnt(X-FlareSolverr-Session) eq 1
    acl valid_id req.fhdr(X-FlareSolverr-Session) -m reg ^[a-z0-9][a-z0-9-]{0,23}[.]v1[.][0-9a-f]{32}$
    http-request deny deny_status 400 if has_id !one_id
    http-request deny deny_status 400 if has_id !valid_id
    http-request set-var(txn.fs_server) req.fhdr(X-FlareSolverr-Session),field(1,.),map_str(/usr/local/etc/haproxy/flaresolverr-owners.map) if has_id
    http-request deny deny_status 400 if has_id !{ var(txn.fs_server) -m found }
    use_backend owned if has_id
    default_backend placement

backend placement
    balance random
    server fs1 flaresolverr-1:8191 check weight 100 agent-check agent-port 8085
    server fs2 flaresolverr-2:8191 check weight 100 agent-check agent-port 8085

backend owned
    no option redispatch
    retries 0
    use-server %[var(txn.fs_server)] if { var(txn.fs_server) -m found }
    server fs1 flaresolverr-1:8191 check weight 0
    server fs2 flaresolverr-2:8191 check weight 0
```

### `flaresolverr-owners.map`

```text
fs1 fs1
fs2 fs2
```

The first field is the owner embedded in session IDs. The second field is the HAProxy server name in the `owned` backend. Mount the map read-only in the HAProxy container at `/usr/local/etc/haproxy/flaresolverr-owners.map` or adjust the path in the configuration.

Every HAProxy instance must use the same server list and map. When adding or removing backends, update both and reload HAProxy. Existing sessions remain owned by their original backend; there is no implicit browser-state migration.

## Failure semantics

| Case | Result |
| --- | --- |
| Malformed, duplicate or unknown-owner session header | HAProxy 400 |
| Valid owner is down or health-checking badly | HAProxy 503; no wrong-backend redispatch |
| Owner is reachable but the session was destroyed/expired/restarted away | FlareSolverr 404 |
| Header/body/path IDs differ | FlareSolverr 400 |
| Legacy noncanonical ID | HAProxy 400 in the reference cluster, or FlareSolverr 400 direct |
| All placement backends are drained | Headerless creates/stateless requests receive 503 |
| Existing session for a drained owner | Still routed to that owner explicitly |

Proxy-generated 400/503 responses may not use the FlareSolverr JSON error envelope. Clients should handle both proxy and application errors.

## Agent-check behavior

When `AGENT_CHECK_PORT` is enabled, the agent reports:

| State | Meaning |
| --- | --- |
| `ready <weight>%` | capacity exists; weight is proportional to free session slots |
| `drain` | `SESSION_MAX_COUNT` reached; do not place new sessions here |

`ready` is required after a drained instance has capacity again. HAProxy administrative DRAIN is not cleared reliably by `up`. The agent reports session capacity only; it is not a general readiness or concurrency signal.

Existing owner-routed traffic can still reach a drained backend. Drain affects placement of new headerless creates, not access to already-owned sessions.

## Docker Compose example

```yaml
services:
  haproxy:
    image: haproxy:2.9-alpine
    ports:
      - "8191:8191"
    volumes:
      - ./haproxy.cfg:/usr/local/etc/haproxy/haproxy.cfg:ro
      - ./flaresolverr-owners.map:/usr/local/etc/haproxy/flaresolverr-owners.map:ro
    depends_on:
      - flaresolverr-1
      - flaresolverr-2

  flaresolverr-1:
    image: ghcr.io/smeinecke/flaresolverr:latest
    environment:
      - LOG_LEVEL=info
      - FLARESOLVERR_INSTANCE_ID=fs1
      - FLARESOLVERR_REQUIRE_SESSION_HEADER=true
      - AGENT_CHECK_HOST=0.0.0.0
      - AGENT_CHECK_PORT=8085
      - SESSION_MAX_COUNT=8
      - MAX_PARALLEL_REQUESTS=8

  flaresolverr-2:
    image: ghcr.io/smeinecke/flaresolverr:latest
    environment:
      - LOG_LEVEL=info
      - FLARESOLVERR_INSTANCE_ID=fs2
      - FLARESOLVERR_REQUIRE_SESSION_HEADER=true
      - AGENT_CHECK_HOST=0.0.0.0
      - AGENT_CHECK_PORT=8085
      - SESSION_MAX_COUNT=8
      - MAX_PARALLEL_REQUESTS=8
```

Use the `haproxy.cfg` and `flaresolverr-owners.map` shown above. For three backends, add matching `FLARESOLVERR_INSTANCE_ID=fs3`, map line, and server entries in both HAProxy backends.

## Operational notes

- Do not reuse one `FLARESOLVERR_INSTANCE_ID` for horizontally scaled replicas. Session storage is not shared.
- Direct health checks on each container continue to work when all placement entries are drained. A health request sent through HAProxy is headerless traffic and may receive 503 in that condition.
- To remove a physical backend, account for both its placement and owned entries. Existing sessions on that owner are not migrated.
- HAProxy connection limits are per server entry. Because the same physical instance appears in both pools, they do not form one shared connection limit.
- Set HAProxy timeouts above realistic challenge-solving and queueing time. The examples use 180 seconds.
