"""Unit tests verifying security-related server behaviors."""

import uuid

import pytest
from fastapi import status
from pydantic import SecretStr, ValidationError

from eguivalet_server import crud, schemas
from eguivalet_server.config import (
    ROOM_ROOT,
    USER_ROOT,
    AccessLevel,
)


def test_password_secret_str_is_masked():
    """Tests that UserCreate masks passwords when formatted or represented."""
    raw_value = "SuperSecretPassword!42"
    user = schemas.UserCreate(
        username="alice",
        email="alice@example.com",
        password=SecretStr(raw_value),
    )

    assert raw_value not in str(user)
    assert raw_value not in repr(user)
    assert raw_value not in str(user.password)
    assert user.password.get_secret_value() == raw_value


def test_user_password_not_stored_or_returned_in_plaintext(client, db_session):
    """Tests that passwords are not stored in plaintext or exposed in API responses."""
    raw_value = "Tr0ub4dor&3-unique-secret"
    payload = {
        "username": "security_user",
        "email": "security.user@example.com",
        "password": raw_value,
    }

    create_resp = client.post(f"{USER_ROOT}/", json=payload)
    assert create_resp.status_code == status.HTTP_201_CREATED, create_resp.text
    created_body = create_resp.json()
    user_id = created_body["id"]

    db_user = crud.read_user(db_session, uuid.UUID(user_id))
    assert db_user is not None
    assert db_user.password_hash != raw_value

    user_payload = {
        "id": user_id,
        "username": "security_user",
        "email": "security.user@example.com",
    }
    responses = [
        create_resp,
        client.get(f"{USER_ROOT}/{user_id}"),
        client.put(f"{USER_ROOT}/{user_id}", json=user_payload),
        client.post(f"{USER_ROOT}/login", json=user_payload),
        client.post(f"{USER_ROOT}/logout", json=user_payload),
    ]

    for resp in responses:
        assert resp.status_code in {status.HTTP_200_OK, status.HTTP_201_CREATED}, resp.text
        data = resp.json()
        assert "password" not in data
        assert "password_hash" not in data
        assert raw_value not in resp.text
        assert db_user.password_hash not in resp.text


def test_update_user_cannot_escalate_access_level(client, db_session, test_users):
    """Tests that PUT /users/{id} cannot elevate global_access_level."""
    user_id = test_users[0]
    original_user = crud.read_user(db_session, user_id)
    assert original_user is not None
    assert original_user.global_access_level == AccessLevel.BASIC

    payload = {
        "id": str(user_id),
        "username": "EscalatedName",
        "email": original_user.email,
        "global_access_level": int(AccessLevel.ADMINISTRATOR),
    }

    response = client.put(f"{USER_ROOT}/{user_id}", json=payload)
    assert response.status_code == status.HTTP_200_OK, response.text

    refreshed = crud.read_user(db_session, user_id)
    assert refreshed is not None
    assert refreshed.global_access_level == AccessLevel.BASIC


def test_update_user_email_mismatch_does_not_modify_user(client, db_session, test_users):
    """Tests that updating a user with a mismatched email leaves the record unchanged."""
    user_id = test_users[0]
    original_user = crud.read_user(db_session, user_id)
    assert original_user is not None
    original_username = original_user.username

    payload = {
        "id": str(user_id),
        "username": "AttackerOverride",
        "email": "wrong.email@example.com",
    }

    response = client.put(f"{USER_ROOT}/{user_id}", json=payload)
    assert response.status_code == status.HTTP_200_OK, response.text

    refreshed = crud.read_user(db_session, user_id)
    assert refreshed is not None
    assert refreshed.username == original_username


def test_private_room_requires_owner_schema():
    """Tests that creating a private room without an owner fails schema validation."""
    with pytest.raises(ValidationError, match="Private rooms must have an owner"):
        schemas.Room(name="Ownerless Private Room", public=False, owner=None)


def test_cross_room_message_isolation(client, public_rooms, test_users):
    """Tests that messages in one room cannot be read, edited, or deleted via another room."""
    room_a, room_b = public_rooms[0], public_rooms[1]
    message_id = str(uuid.uuid4())
    original_text = "Confidential room A message"

    create_resp = client.post(
        f"{ROOM_ROOT}/{room_a}",
        json={"id": message_id, "user_id": str(test_users[0]), "message": original_text},
    )
    assert create_resp.status_code == status.HTTP_200_OK, create_resp.text

    # Reading via room_b must fail
    get_resp = client.get(f"{ROOM_ROOT}/{room_b}/messages/{message_id}")
    assert get_resp.status_code == status.HTTP_404_NOT_FOUND, get_resp.text

    # Editing via room_b must fail
    put_resp = client.put(
        f"{ROOM_ROOT}/{room_b}/messages/{message_id}",
        json={"id": message_id, "user_id": str(test_users[0]), "message": "Tampered"},
    )
    assert put_resp.status_code == status.HTTP_404_NOT_FOUND, put_resp.text

    # Deleting via room_b must leave room_a's message intact
    delete_resp = client.delete(f"{ROOM_ROOT}/{room_b}/messages/{message_id}")
    assert delete_resp.status_code == status.HTTP_204_NO_CONTENT, delete_resp.text

    verify_resp = client.get(f"{ROOM_ROOT}/{room_a}/messages/{message_id}")
    assert verify_resp.status_code == status.HTTP_200_OK, verify_resp.text
    assert verify_resp.json()["message"] == original_text


@pytest.mark.parametrize(
    "bad_id",
    [
        "' OR '1'='1",
        "1; DROP TABLE users; --",
        "../admin",
        "not-a-uuid",
    ],
)
def test_malformed_uuid_path_params_rejected(client, bad_id):
    """Tests that malformed UUID path parameters are rejected with 422."""
    user_resp = client.get(f"{USER_ROOT}/{bad_id}")
    assert user_resp.status_code in {status.HTTP_404_NOT_FOUND, status.HTTP_422_UNPROCESSABLE_CONTENT}

    room_resp = client.get(f"{ROOM_ROOT}/{bad_id}")
    assert room_resp.status_code in {status.HTTP_404_NOT_FOUND, status.HTTP_422_UNPROCESSABLE_CONTENT}


def test_sql_injection_payload_treated_as_literal(client, db_session, test_users):
    """Tests that SQL injection payloads in fields are stored literally and do not affect queries."""
    sqli_email = "' OR '1'='1'; DROP TABLE users; --"
    sqli_username = "Robert'); DROP TABLE users;--"

    response = client.post(
        f"{USER_ROOT}/",
        json={
            "username": sqli_username,
            "email": sqli_email,
            "password": "SafePassword123!",
        },
    )
    assert response.status_code == status.HTTP_201_CREATED, response.text

    # Lookup returns only the literal matching record, and existing users remain intact.
    matched = crud.read_user_by_email(db_session, sqli_email)
    assert matched is not None
    assert matched.username == sqli_username

    assert crud.read_user_by_email(db_session, "' OR '1'='1") is None
    assert len(crud.read_users(db_session)) == len(test_users) + 1


@pytest.mark.parametrize("path", [f"{USER_ROOT}/", f"{ROOM_ROOT}/"])
@pytest.mark.parametrize("method", ["PATCH", "TRACE"])
def test_disallowed_http_methods_rejected(client, path, method):
    """Tests that unsupported HTTP methods are rejected with 405 Method Not Allowed."""
    response = client.request(method, path)
    assert response.status_code == status.HTTP_405_METHOD_NOT_ALLOWED, response.text


def test_cors_preflight_allows_configured_methods(client):
    """Tests that CORS preflight exposes the configured allowed methods."""
    response = client.options(
        f"{ROOM_ROOT}/",
        headers={
            "Origin": "https://example.com",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert response.status_code == status.HTTP_200_OK, response.text
    allowed = response.headers.get("access-control-allow-methods", "")
    for method in ("GET", "POST", "PUT", "DELETE"):
        assert method in allowed
