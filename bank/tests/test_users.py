import uuid

import pytest

pytestmark = pytest.mark.anyio


def _signup_body(login_id: str) -> dict:
    return {"login_id": login_id, "password": "password1234", "name": "토니"}


async def test_signup_login_me(client):
    login_id = f"tony{uuid.uuid4().hex[:8]}"
    r = await client.post("/v1/users/signup", json=_signup_body(login_id))
    assert r.status_code == 201
    body = r.json()
    assert body["data"]["login_id"] == login_id
    assert body["data"]["user_id"].startswith("user-")
    assert body["message"]
    assert "password" not in body["data"] and "hashed_password" not in body["data"]

    r = await client.post("/v1/users/login", json={"login_id": login_id, "password": "password1234"})
    assert r.status_code == 200
    token = r.json()["data"]["access_token"]
    assert r.json()["data"]["token_type"] == "bearer"

    r = await client.get("/v1/users/me", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200
    assert r.json()["data"]["login_id"] == login_id


async def test_signup_duplicate_login_id_409(client):
    login_id = f"dup{uuid.uuid4().hex[:8]}"
    assert (await client.post("/v1/users/signup", json=_signup_body(login_id))).status_code == 201
    r = await client.post("/v1/users/signup", json=_signup_body(login_id))
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "LOGIN_ID_ALREADY_EXISTS"


async def test_signup_validation_422(client):
    r = await client.post("/v1/users/signup", json={"login_id": "ab", "password": "short", "name": ""})
    assert r.status_code == 422
    error = r.json()["error"]
    assert error["code"] == "VALIDATION_ERROR"
    assert len(error["details"]) == 3


async def test_login_wrong_password_401(client):
    login_id = f"pw{uuid.uuid4().hex[:8]}"
    await client.post("/v1/users/signup", json=_signup_body(login_id))
    r = await client.post("/v1/users/login", json={"login_id": login_id, "password": "wrong-password"})
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "INVALID_CREDENTIALS"


async def test_me_requires_token(client):
    r = await client.get("/v1/users/me")
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "AUTHENTICATION_REQUIRED"
    r = await client.get("/v1/users/me", headers={"Authorization": "Bearer not-a-jwt"})
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "INVALID_TOKEN"
