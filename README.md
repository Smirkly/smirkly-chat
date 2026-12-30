# smirkly-chat

Chat service for Smirkly built with C++20 and userver.

Authenticated WebSocket clients can send messages and receive live updates
from other connections on the same Chat instance.

## Development

Open `.devcontainer/devcontainer.json` with CLion Remote Development.
The devcontainer starts PostgreSQL and applies pending migrations before the
workspace becomes available.

Before connecting, make Auth's JWKS and private monitor listener reachable
from Chat. In the devcontainer, `smirkly-auth` resolves to the host gateway.
Set `auth-jwks-url` and `auth-access-url` in `configs/config_vars.yaml` for
your network. Chat already publishes host port 8081, so use a separate
private port for Auth's monitor or run both services on a shared network.
For two native processes, use loopback addresses and distinct listener ports.

Build and run the tests inside the devcontainer:

```bash
cmake --preset debug
cmake --build --preset debug --parallel
ctest --preset debug
```

Run the service:

```bash
./build-debug/smirkly-chat --config ./configs/static_config.yaml
```

Apply migrations manually outside the devcontainer:

```bash
docker compose --profile dev run --rm smirkly-chat-migrate-dev
```

Local ports:

| Service | Port |
| --- | ---: |
| Chat API | `8081` |
| Monitor API | `8082` |
| PostgreSQL | `5433` |
| Redis | `6380` |

## WebSocket protocol

WebSocket endpoint:

```text
GET /chat/v0/ws
```

The handshake requires an access token:

```http
Authorization: Bearer <access-token>
```

Client events use a common JSON envelope:

```json
{
  "type": "ping",
  "request_id": "request-123",
  "payload": {}
}
```

The server returns the same `request_id` in its response:

```json
{
  "type": "pong",
  "request_id": "request-123",
  "payload": {}
}
```

See [live delivery](docs/real-time-message-delivery.md) for `message.send`,
`message.created` and `message.new`. Other valid client event types return
`chat.unsupported_event`.

## Session revocation

Deploy Auth with its private Chat access endpoint first. Set
`auth-access-url` to the trusted monitor listener. Existing production
configs default to `http://smirkly-auth:8081/internal/v1/chat/access`.
For a native loopback setup use, for example,
`http://127.0.0.1:8081/internal/v1/chat/access` and run Chat on another port.
Keep this endpoint off public ingress, restrict monitor access to trusted
peers, and protect the transport outside isolated development networks.
Disable request/header capture on this route.

After local JWT verification Chat sends an empty POST with only the access
credential in the Authorization header. Only HTTP 204 permits a handshake.
HTTP 401 rejects the JWT. Connection errors, timeouts, redirects and all
other responses fail closed with HTTP 503. Each reconnect and each Chat
instance checks independently, including after a restart.

Each socket keeps its own JWT in memory. It rechecks after 20 seconds,
even while idle or reading an incomplete frame. A request has at most
two seconds to return. Chat measures the 30-second freshness limit
from the start of the last successful request using a monotonic clock.
Late replies cannot extend the window or move the original JWT expiry.
A routine refresh or password reauthentication can leave the old JWT
usable until expiry while its family remains active.

The handler checks access before dispatching client events, returning
responses and delivering each queued message. It pauses these operations
during a recheck. When Auth is unavailable, Chat discards the mailbox,
returns an error with code `chat.access_unavailable` for client commands
and retries the check after one second. A fresh 204 restores delivery on
the same socket without replaying missed events. Denial and JWT expiry
remain terminal. An already committed message stays committed. Retry a
send with the same client message ID to avoid duplicates. Other sessions
of the same user have independent checks.

| Condition | Handshake | Open socket | Client action |
| --- | --- | --- | --- |
| JWT expired | 401 | 1008 | Refresh if allowed and reconnect |
| Auth denied access | 401 | 4401 | Stop retrying this token |
| Status unavailable | 503 | Suspended | Back off and retry the command on the same socket |

Old Chat instances validate JWTs offline until expiry (normally up to
900 seconds). The 30-second limit requires upgrading every Chat instance.
Rolling back Chat restores that window. Rolling back Auth first prevents
updated instances from authorizing access.

## Kafka

Kafka is disabled by default. Start the local broker with the Docker Compose
profile when it is needed:

```bash
docker compose -f docker-compose.devcontainer.yml --profile kafka up -d
```
