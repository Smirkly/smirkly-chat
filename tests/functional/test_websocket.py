import asyncio
import json
import time
import uuid
from datetime import datetime

import pytest
import websockets


def _create_conversation(pgsql, user_id=None):
    connection = pgsql["chat"]
    cursor = connection.cursor()
    cursor.execute("INSERT INTO conversations DEFAULT VALUES RETURNING id")
    conversation_id = cursor.fetchone()[0]
    if user_id is not None:
        cursor.execute(
            """
            INSERT INTO conversation_members (conversation_id, user_id)
            VALUES (%s, %s)
            """,
            (conversation_id, user_id),
        )
    return conversation_id


async def _send_message(
    websocket, *, request_id, conversation_id, client_message_id, text
):
    await websocket.send(
        json.dumps(
            {
                "type": "message.send",
                "request_id": request_id,
                "payload": {
                    "conversation_id": conversation_id,
                    "client_message_id": client_message_id,
                    "text": text,
                },
            }
        )
    )
    return json.loads(await websocket.recv())


@pytest.fixture
def authenticated_identity(mockserver, jwt_keypair, access_token):
    _, _, jwks = jwt_keypair

    @mockserver.json_handler("/.well-known/jwks.json")
    def jwks_handler(_request):
        return jwks

    user_id = str(uuid.uuid4())
    session_id = str(uuid.uuid4())
    token = access_token(
        user_id,
        session_id,
        exp=int(time.time()) + 300,
    )
    return token, user_id, session_id


async def test_authenticated_transport(websocket_client, authenticated_identity):
    token, user_id, session_id = authenticated_identity

    async with websocket_client.get(
        "chat/v0/ws", extra_headers={"Authorization": f"Bearer {token}"}
    ) as websocket:
        assert json.loads(await websocket.recv()) == {
            "type": "system.connected",
            "payload": {"user_id": user_id, "session_id": session_id},
        }


async def test_ping_preserves_request_id(websocket_client, authenticated_identity):
    token, _, _ = authenticated_identity
    request_id = str(uuid.uuid4())

    async with websocket_client.get(
        "chat/v0/ws", extra_headers={"Authorization": f"Bearer {token}"}
    ) as websocket:
        await websocket.recv()
        await websocket.send(
            json.dumps(
                {
                    "type": "ping",
                    "request_id": request_id,
                    "payload": {},
                }
            )
        )

        assert json.loads(await websocket.recv()) == {
            "type": "pong",
            "request_id": request_id,
            "payload": {},
        }


async def test_unsupported_event_preserves_request_id(
    websocket_client, authenticated_identity
):
    token, _, _ = authenticated_identity
    request_id = str(uuid.uuid4())

    async with websocket_client.get(
        "chat/v0/ws", extra_headers={"Authorization": f"Bearer {token}"}
    ) as websocket:
        await websocket.recv()
        await websocket.send(
            json.dumps(
                {
                    "type": "future.unknown",
                    "request_id": request_id,
                    "payload": {},
                }
            )
        )

        assert json.loads(await websocket.recv()) == {
            "type": "error",
            "request_id": request_id,
            "payload": {
                "code": "chat.unsupported_event",
                "message": "event type is not supported",
            },
        }


async def test_malformed_event_has_no_request_id(
    websocket_client, authenticated_identity
):
    token, _, _ = authenticated_identity

    async with websocket_client.get(
        "chat/v0/ws", extra_headers={"Authorization": f"Bearer {token}"}
    ) as websocket:
        await websocket.recv()
        await websocket.send('{"type":')

        response = json.loads(await websocket.recv())
        assert response == {
            "type": "error",
            "payload": {
                "code": "chat.invalid_event",
                "message": "invalid event envelope",
            },
        }
        assert "request_id" not in response


async def test_message_send_delivers_to_other_member_connections(
    websocket_client, mockserver, jwt_keypair, access_token, pgsql
):
    _, _, jwks = jwt_keypair

    @mockserver.json_handler("/.well-known/jwks.json")
    def jwks_handler(_request):
        return jwks

    user_a, user_b = str(uuid.uuid4()), str(uuid.uuid4())
    token_a = access_token(user_a, str(uuid.uuid4()), exp=int(time.time()) + 300)
    token_b = access_token(user_b, str(uuid.uuid4()), exp=int(time.time()) + 300)
    conversation_id = _create_conversation(pgsql)
    cursor = pgsql["chat"].cursor()
    cursor.executemany(
        """
        INSERT INTO conversation_members (conversation_id, user_id)
        VALUES (%s, %s)
        """,
        [(conversation_id, user_a), (conversation_id, user_b)],
    )

    client_message_id = str(uuid.uuid4())
    async with websocket_client.get(
        "chat/v0/ws", extra_headers={"Authorization": f"Bearer {token_b}"}
    ) as recipient, websocket_client.get(
        "chat/v0/ws", extra_headers={"Authorization": f"Bearer {token_b}"}
    ) as second_device, websocket_client.get(
        "chat/v0/ws", extra_headers={"Authorization": f"Bearer {token_a}"}
    ) as sender:
        await recipient.recv()
        await second_device.recv()
        await sender.recv()

        created = await _send_message(
            sender,
            request_id="delivery-request",
            conversation_id=conversation_id,
            client_message_id=client_message_id,
            text="Live delivery",
        )
        first_event, second_event = await asyncio.gather(
            asyncio.wait_for(recipient.recv(), timeout=2),
            asyncio.wait_for(second_device.recv(), timeout=2),
        )
        repeated = await _send_message(
            sender,
            request_id="delivery-retry",
            conversation_id=conversation_id,
            client_message_id=client_message_id,
            text="Live delivery",
        )
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(recipient.recv(), timeout=0.2)
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(second_device.recv(), timeout=0.2)

    assert created["type"] == "message.created"
    assert created["request_id"] == "delivery-request"
    assert repeated["type"] == "message.created"
    assert repeated["payload"] == created["payload"]
    for event in (json.loads(first_event), json.loads(second_event)):
        assert event["type"] == "message.new"
        assert "request_id" not in event
        assert event["payload"] == created["payload"]


async def test_message_send_creates_and_persists_message(
    websocket_client, authenticated_identity, pgsql
):
    token, user_id, _ = authenticated_identity
    conversation_id = _create_conversation(pgsql, user_id)
    client_message_id = str(uuid.uuid4())
    request_id = str(uuid.uuid4())

    async with websocket_client.get(
        "chat/v0/ws", extra_headers={"Authorization": f"Bearer {token}"}
    ) as websocket:
        await websocket.recv()
        response = await _send_message(
            websocket,
            request_id=request_id,
            conversation_id=conversation_id,
            client_message_id=client_message_id,
            text="Hello, Smirkly!",
        )

    assert response["type"] == "message.created"
    assert response["request_id"] == request_id
    assert response["payload"] == {
        "message_id": response["payload"]["message_id"],
        "client_message_id": client_message_id,
        "conversation_id": conversation_id,
        "author_id": user_id,
        "text": "Hello, Smirkly!",
        "created_at": response["payload"]["created_at"],
    }
    uuid.UUID(response["payload"]["message_id"])
    assert response["payload"]["created_at"].endswith("+00:00")

    cursor = pgsql["chat"].cursor()
    cursor.execute(
        """
        SELECT id, client_message_id, conversation_id, author_id, text,
               created_at
        FROM messages
        WHERE id = %s
        """,
        (response["payload"]["message_id"],),
    )
    row = cursor.fetchone()
    assert row is not None
    assert row[:5] == (
        response["payload"]["message_id"],
        client_message_id,
        conversation_id,
        user_id,
        "Hello, Smirkly!",
    )
    assert row[5] == datetime.fromisoformat(response["payload"]["created_at"])


async def test_message_send_exact_retry_returns_original_message(
    websocket_client, authenticated_identity, pgsql
):
    token, user_id, _ = authenticated_identity
    conversation_id = _create_conversation(pgsql, user_id)
    client_message_id = str(uuid.uuid4())

    async with websocket_client.get(
        "chat/v0/ws", extra_headers={"Authorization": f"Bearer {token}"}
    ) as websocket:
        await websocket.recv()
        first = await _send_message(
            websocket,
            request_id="send-attempt-1",
            conversation_id=conversation_id,
            client_message_id=client_message_id,
            text="Idempotent message",
        )
        repeated = await _send_message(
            websocket,
            request_id="send-attempt-2",
            conversation_id=conversation_id,
            client_message_id=client_message_id,
            text="Idempotent message",
        )

    assert first["type"] == "message.created"
    assert repeated["type"] == "message.created"
    assert first["request_id"] == "send-attempt-1"
    assert repeated["request_id"] == "send-attempt-2"
    assert repeated["payload"] == first["payload"]

    cursor = pgsql["chat"].cursor()
    cursor.execute(
        """
        SELECT COUNT(*)
        FROM messages
        WHERE author_id = %s AND client_message_id = %s
        """,
        (user_id, client_message_id),
    )
    assert cursor.fetchone()[0] == 1


async def test_message_send_rejects_idempotency_conflict(
    websocket_client, authenticated_identity, pgsql
):
    token, user_id, _ = authenticated_identity
    conversation_id = _create_conversation(pgsql, user_id)
    client_message_id = str(uuid.uuid4())

    async with websocket_client.get(
        "chat/v0/ws", extra_headers={"Authorization": f"Bearer {token}"}
    ) as websocket:
        await websocket.recv()
        created = await _send_message(
            websocket,
            request_id="original",
            conversation_id=conversation_id,
            client_message_id=client_message_id,
            text="Original text",
        )
        conflict = await _send_message(
            websocket,
            request_id="conflict",
            conversation_id=conversation_id,
            client_message_id=client_message_id,
            text="Changed text",
        )

    assert created["type"] == "message.created"
    assert conflict["type"] == "error"
    assert conflict["request_id"] == "conflict"
    assert conflict["payload"]["code"] == "chat.idempotency_conflict"

    cursor = pgsql["chat"].cursor()
    cursor.execute(
        """
        SELECT text, COUNT(*) OVER ()
        FROM messages
        WHERE author_id = %s AND client_message_id = %s
        """,
        (user_id, client_message_id),
    )
    assert cursor.fetchone() == ("Original text", 1)


async def test_message_send_rejects_retry_in_another_conversation(
    websocket_client, authenticated_identity, pgsql
):
    token, user_id, _ = authenticated_identity
    first_conversation_id = _create_conversation(pgsql, user_id)
    second_conversation_id = _create_conversation(pgsql, user_id)
    client_message_id = str(uuid.uuid4())

    async with websocket_client.get(
        "chat/v0/ws", extra_headers={"Authorization": f"Bearer {token}"}
    ) as websocket:
        await websocket.recv()
        await _send_message(
            websocket,
            request_id="original",
            conversation_id=first_conversation_id,
            client_message_id=client_message_id,
            text="Original text",
        )
        conflict = await _send_message(
            websocket,
            request_id="conflict",
            conversation_id=second_conversation_id,
            client_message_id=client_message_id,
            text="Original text",
        )

    assert conflict["type"] == "error"
    assert conflict["request_id"] == "conflict"
    assert conflict["payload"]["code"] == "chat.idempotency_conflict"


async def test_message_send_denies_non_member(
    websocket_client, authenticated_identity, pgsql
):
    token, user_id, _ = authenticated_identity
    conversation_id = _create_conversation(pgsql)
    client_message_id = str(uuid.uuid4())

    async with websocket_client.get(
        "chat/v0/ws", extra_headers={"Authorization": f"Bearer {token}"}
    ) as websocket:
        await websocket.recv()
        response = await _send_message(
            websocket,
            request_id="access-denied",
            conversation_id=conversation_id,
            client_message_id=client_message_id,
            text="Must not be stored",
        )

    assert response["type"] == "error"
    assert response["request_id"] == "access-denied"
    assert response["payload"]["code"] == "chat.conversation_access_denied"

    cursor = pgsql["chat"].cursor()
    cursor.execute(
        """
        SELECT COUNT(*)
        FROM messages
        WHERE author_id = %s AND client_message_id = %s
        """,
        (user_id, client_message_id),
    )
    assert cursor.fetchone()[0] == 0


@pytest.mark.parametrize(
    ("text", "expected_code"),
    [
        ("", "chat.invalid_payload"),
        ("a" * 4097, "chat.message_too_long"),
    ],
    ids=["empty", "too-long"],
)
async def test_message_send_validates_text(
    websocket_client, authenticated_identity, pgsql, text, expected_code
):
    token, user_id, _ = authenticated_identity
    conversation_id = _create_conversation(pgsql, user_id)

    async with websocket_client.get(
        "chat/v0/ws", extra_headers={"Authorization": f"Bearer {token}"}
    ) as websocket:
        await websocket.recv()
        response = await _send_message(
            websocket,
            request_id="invalid-text",
            conversation_id=conversation_id,
            client_message_id=str(uuid.uuid4()),
            text=text,
        )

    assert response["type"] == "error"
    assert response["request_id"] == "invalid-text"
    assert response["payload"]["code"] == expected_code


async def test_message_send_rejects_nul_text_and_keeps_connection_usable(
    websocket_client, authenticated_identity, pgsql
):
    token, user_id, _ = authenticated_identity
    conversation_id = _create_conversation(pgsql, user_id)
    client_message_id = str(uuid.uuid4())

    async with websocket_client.get(
        "chat/v0/ws", extra_headers={"Authorization": f"Bearer {token}"}
    ) as websocket:
        await websocket.recv()
        response = await _send_message(
            websocket,
            request_id="nul-text",
            conversation_id=conversation_id,
            client_message_id=client_message_id,
            text="before\0after",
        )

        assert response == {
            "type": "error",
            "request_id": "nul-text",
            "payload": {
                "code": "chat.invalid_payload",
                "message": "message text is invalid",
            },
        }

        await websocket.send(
            json.dumps(
                {
                    "type": "ping",
                    "request_id": "after-invalid-text",
                    "payload": {},
                }
            )
        )
        assert json.loads(await websocket.recv()) == {
            "type": "pong",
            "request_id": "after-invalid-text",
            "payload": {},
        }

    cursor = pgsql["chat"].cursor()
    cursor.execute(
        """
        SELECT COUNT(*)
        FROM messages
        WHERE author_id = %s AND client_message_id = %s
        """,
        (user_id, client_message_id),
    )
    assert cursor.fetchone()[0] == 0


async def test_message_send_rejects_invalid_payload(
    websocket_client, authenticated_identity
):
    token, _, _ = authenticated_identity

    async with websocket_client.get(
        "chat/v0/ws", extra_headers={"Authorization": f"Bearer {token}"}
    ) as websocket:
        await websocket.recv()
        await websocket.send(
            json.dumps(
                {
                    "type": "message.send",
                    "request_id": "invalid-payload",
                    "payload": {
                        "conversation_id": "not-a-uuid",
                        "client_message_id": str(uuid.uuid4()),
                        "text": "Hello",
                    },
                }
            )
        )
        response = json.loads(await websocket.recv())

    assert response["type"] == "error"
    assert response["request_id"] == "invalid-payload"
    assert response["payload"]["code"] == "chat.invalid_payload"


async def test_binary_frame_is_rejected(websocket_client, authenticated_identity):
    token, _, _ = authenticated_identity

    async with websocket_client.get(
        "chat/v0/ws", extra_headers={"Authorization": f"Bearer {token}"}
    ) as websocket:
        await websocket.recv()
        await websocket.send(b"binary")

        response = json.loads(await websocket.recv())
        assert response == {
            "type": "error",
            "payload": {
                "code": "chat.unsupported_frame",
                "message": "only text frames are supported",
            },
        }
        assert "request_id" not in response


async def test_rejects_missing_token(websocket_client):
    with pytest.raises(websockets.exceptions.InvalidStatusCode) as error:
        async with websocket_client.get("chat/v0/ws"):
            pass
    assert error.value.status_code == 401


async def test_rejects_expired_token(
    websocket_client, mockserver, jwt_keypair, access_token
):
    _, _, jwks = jwt_keypair

    @mockserver.json_handler("/.well-known/jwks.json")
    def jwks_handler(_request):
        return jwks

    token = access_token(
        str(uuid.uuid4()),
        str(uuid.uuid4()),
        exp=int(time.time()) - 1,
    )
    with pytest.raises(websockets.exceptions.InvalidStatusCode) as error:
        async with websocket_client.get(
            "chat/v0/ws", extra_headers={"Authorization": f"Bearer {token}"}
        ):
            pass
    assert error.value.status_code == 401


async def test_rejects_revoked_access(
    websocket_client, authenticated_identity, auth_status
):
    token, _, _ = authenticated_identity
    auth_status[token] = 401

    with pytest.raises(websockets.exceptions.InvalidStatusCode) as error:
        async with websocket_client.get(
            "chat/v0/ws",
            extra_headers={
                "Authorization": f"Bearer {token}",
                "Cookie": "refresh=must-not-be-forwarded",
            },
        ):
            pass
    assert error.value.status_code == 401
    assert error.value.headers["WWW-Authenticate"] == 'Bearer error="invalid_token"'


async def test_access_cutoff(
    monitor_client,
    websocket_client,
    authenticated_identity,
    access_token,
    auth_status,
    pgsql,
    mockserver,
):
    """Apply the 30s cutoff per session even when the recipient is idle."""
    token, user_id, _ = authenticated_identity
    expires = int(time.time()) + 300
    waiting = access_token(user_id, str(uuid.uuid4()), exp=expires)
    unavailable = access_token(user_id, str(uuid.uuid4()), exp=expires)
    allowed = access_token(user_id, str(uuid.uuid4()), exp=expires)
    expiring = access_token(user_id, str(uuid.uuid4()), exp=int(time.time()) + 27)
    conversation_id = _create_conversation(pgsql, user_id)

    def connect(jwt):
        return websocket_client.get(
            "chat/v0/ws",
            extra_headers={"Authorization": f"Bearer {jwt}"},
            ping_interval=None,
        )

    async with (
        connect(waiting) as stalled,
        connect(token) as revoked,
        connect(unavailable) as offline,
        connect(expiring) as short_lived,
        connect(allowed) as active,
        connect(allowed) as sender,
    ):
        for connection in (stalled, revoked, offline, short_lived, active, sender):
            assert json.loads(await connection.recv())["type"] == "system.connected"

        checking = asyncio.Event()
        release = asyncio.Event()

        async def late_success():
            checking.set()
            # userver testsuite can raise the HTTP timeout to 10 seconds.
            # Return after the real 2s deadline, within the 30s cutoff.
            try:
                await asyncio.wait_for(release.wait(), timeout=3)
            except asyncio.TimeoutError:
                pass
            return mockserver.make_response(status=204)

        auth_status[token] = 401
        auth_status[unavailable] = 503
        auth_status[expiring] = 503
        auth_status[waiting] = late_success
        try:
            async with asyncio.timeout(30):
                await checking.wait()
                # Both directions have traffic while this check is unresolved.
                await stalled.send(
                    json.dumps(
                        {"type": "ping", "request_id": "pending", "payload": {}}
                    )
                )
                created = await _send_message(
                    sender,
                    request_id="during-recheck",
                    conversation_id=conversation_id,
                    client_message_id=str(uuid.uuid4()),
                    text="Only authorized devices should receive this.",
                )
                await revoked.wait_closed()
                pending = json.loads(await stalled.recv())
                assert pending["payload"]["code"] == "chat.access_unavailable"
                assert pending["request_id"] == "pending"
                await short_lived.wait_closed()
                assert short_lived.close_code == 1008
        finally:
            release.set()

        assert revoked.close_code == 4401
        elapsed = await monitor_client.single_metric("chat.auth.revocation-upper-bound-seconds")
        assert elapsed.labels == {}
        assert elapsed.value.count() >= 1
        event = json.loads(await asyncio.wait_for(active.recv(), timeout=2))
        assert event["type"] == "message.new"
        assert event["payload"] == created["payload"]
        async with asyncio.timeout(8):
            rejected = await _send_message(
                offline,
                request_id="offline",
                conversation_id=conversation_id,
                client_message_id=str(uuid.uuid4()),
                text="Must never be delivered",
            )
            assert rejected["payload"]["code"] == "chat.access_unavailable"
            assert rejected["request_id"] == "offline"
            auth_status[unavailable] = 204

            # Neither a timed-out check nor a 503 needs a new handshake.
            for connection in (stalled, offline):
                while True:
                    await connection.send(
                        json.dumps({"type": "ping", "request_id": "retry", "payload": {}})
                    )
                    reply = json.loads(await connection.recv())
                    if reply["type"] == "pong":
                        break
                    assert reply["payload"]["code"] == "chat.access_unavailable"
                    await asyncio.sleep(0.1)

            recovered = await _send_message(
                offline,
                request_id="recovered",
                conversation_id=conversation_id,
                client_message_id=str(uuid.uuid4()),
                text="Back online",
            )
            assert recovered["type"] == "message.created"
            for connection in (stalled, active, sender):
                event = json.loads(await connection.recv())
                assert event["type"] == "message.new"
                assert event["payload"] == recovered["payload"]

        with pytest.raises(websockets.exceptions.InvalidStatusCode) as error:
            async with connect(token):
                pass
        assert error.value.status_code == 401


@pytest.mark.parametrize("reply", [200, 307, 503])
async def test_handshake_requires_positive_auth_status(
    websocket_client,
    authenticated_identity,
    auth_status,
    mockserver,
    mockserver_info,
    reply,
):
    token, _, _ = authenticated_identity
    redirected = False

    @mockserver.handler("/redirect-target")
    def redirect_target(_request):
        nonlocal redirected
        redirected = True
        return mockserver.make_response(status=204)

    async def unexpected_response():
        return mockserver.make_response(
            status=reply,
            headers={"Location": mockserver_info.url("/redirect-target")},
        )

    auth_status[token] = unexpected_response
    with pytest.raises(websockets.exceptions.InvalidStatusCode) as error:
        async with websocket_client.get(
            "chat/v0/ws", extra_headers={"Authorization": f"Bearer {token}"}
        ):
            pass
    assert error.value.status_code == 503
    assert not redirected


async def test_jwks_refresh_failure_has_bounded_metrics(
    websocket_client, mockserver, monitor_client, jwt_keypair, auth_status
):
    import jwt

    @mockserver.handler("/.well-known/jwks.json")
    def unavailable(_request):
        return mockserver.make_response(status=503)

    name = "chat.auth.jwks-refresh-errors.total"
    before = await monitor_client.single_metric(name)
    private, _, _ = jwt_keypair
    token = jwt.encode(
        {"exp": int(time.time()) + 300},
        private,
        algorithm="RS256",
        headers={"kid": str(uuid.uuid4())},
    )
    with pytest.raises(websockets.exceptions.InvalidStatusCode) as error:
        async with websocket_client.get(
            "chat/v0/ws", extra_headers={"Authorization": f"Bearer {token}"}
        ):
            pass
    assert error.value.status_code == 503
    after = await monitor_client.single_metric(name)
    assert after.labels == {}
    assert after.value == before.value + 1
