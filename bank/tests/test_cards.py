import pytest
from sqlalchemy import update

from bank_server.core.database import SessionLocal
from bank_server.domains.cards.models import ReissueRequest
from tests.support import idem

pytestmark = pytest.mark.anyio


async def _act(client, headers, card_id, action):
    return await client.post(f"/v1/cards/{card_id}/{action}", headers=idem(headers))


async def _status(client, headers, card_id):
    r = await client.get(f"/v1/cards/{card_id}", headers=headers)
    return r.json()["data"]["status"]


async def test_list_and_get_cards(client, factory):
    user, headers = await factory.user()
    a = await factory.account(user, 0)
    card = await factory.card(a)
    other, _ = await factory.user()
    theirs = await factory.card(await factory.account(other, 0))

    r = await client.get("/v1/cards", headers=headers)
    assert [c["card_id"] for c in r.json()["data"]] == [card]
    data = (await client.get(f"/v1/cards/{card}", headers=headers)).json()["data"]
    assert data["status"] == "USABLE" and data["status_label"] == "사용가능"
    assert data["kind"] == "CHECK" and data["account_id"] == a

    r = await client.get(f"/v1/cards/{theirs}", headers=headers)
    assert r.status_code == 403 and r.json()["error"]["code"] == "CARD_FORBIDDEN"
    r = await client.get("/v1/cards/nope", headers=headers)
    assert r.status_code == 404 and r.json()["error"]["code"] == "CARD_NOT_FOUND"
    r = await _act(client, headers, theirs, "lock")
    assert r.status_code == 403


@pytest.mark.parametrize(
    ("start", "action", "expected_status", "expected_code", "after"),
    [
        ("USABLE", "lock", 200, None, "LOCKED"),
        ("LOCKED", "lock", 409, "CARD_NOT_USABLE", "LOCKED"),
        ("LOST", "lock", 409, "CARD_NOT_USABLE", "LOST"),
        ("LOCKED", "unlock", 200, None, "USABLE"),
        ("USABLE", "unlock", 409, "CARD_NOT_LOCKED", "USABLE"),
        ("LOST", "unlock", 409, "CARD_NOT_LOCKED", "LOST"),
        ("USABLE", "report-lost", 200, None, "LOST"),
        ("LOCKED", "report-lost", 200, None, "LOST"),
        ("LOST", "report-lost", 409, "CARD_ALREADY_LOST", "LOST"),
    ],
)
async def test_card_state_transitions(
    client, factory, start, action, expected_status, expected_code, after
):
    user, headers = await factory.user()
    card = await factory.card(await factory.account(user, 0), status=start)
    r = await _act(client, headers, card, action)
    assert r.status_code == expected_status
    if expected_code:
        assert r.json()["error"]["code"] == expected_code
    else:
        assert r.json()["data"]["status"] == after
    assert await _status(client, headers, card) == after


async def test_card_status_change_does_not_touch_balance(client, factory):
    user, headers = await factory.user()
    a = await factory.account(user, 12_345)
    card = await factory.card(a)
    for action in ("lock", "unlock", "report-lost"):
        assert (await _act(client, headers, card, action)).status_code == 200
    assert await factory.balance(a) == 12_345
    r = await client.get(f"/v1/accounts/{a}/transactions", headers=headers)
    assert r.json()["data"] == []


async def test_reissue_flow(client, factory):
    user, headers = await factory.user()
    card = await factory.card(await factory.account(user, 0))

    async def reissue(address="HOME"):
        return await client.post(
            f"/v1/cards/{card}/reissue", json={"delivery_address": address}, headers=idem(headers)
        )

    r = await reissue()
    assert r.status_code == 409 and r.json()["error"]["code"] == "CARD_NOT_LOST"

    assert (await _act(client, headers, card, "report-lost")).status_code == 200
    r = await reissue()
    assert r.status_code == 201
    req = r.json()["data"]
    assert req["status"] == "RECEIVED" and req["delivery_address"] == "HOME"
    assert req["delivery_address_label"] == "집"
    assert await _status(client, headers, card) == "LOST"  # 카드 상태는 그대로

    r = await reissue("WORK")
    assert r.status_code == 409 and r.json()["error"]["code"] == "REISSUE_REQUEST_ALREADY_EXISTS"

    rid = req["request_id"]
    r = await client.patch(
        f"/v1/reissue-requests/{rid}", json={"delivery_address": "WORK"}, headers=idem(headers)
    )
    assert r.status_code == 200 and r.json()["data"]["delivery_address"] == "WORK"
    r = await client.get(f"/v1/reissue-requests/{rid}", headers=headers)
    assert r.json()["data"]["delivery_address"] == "WORK"

    r = await client.post(f"/v1/reissue-requests/{rid}/cancel", headers=idem(headers))
    assert r.status_code == 200 and r.json()["data"]["status"] == "CANCELLED"
    r = await client.patch(
        f"/v1/reissue-requests/{rid}", json={"delivery_address": "HOME"}, headers=idem(headers)
    )
    assert r.status_code == 409 and r.json()["error"]["code"] == "REISSUE_REQUEST_NOT_MODIFIABLE"
    r = await client.post(f"/v1/reissue-requests/{rid}/cancel", headers=idem(headers))
    assert r.status_code == 409

    # 취소된 신청만 있으면 다시 신청할 수 있다
    r = await reissue("WORK")
    assert r.status_code == 201
    r = await client.get(f"/v1/cards/{card}/reissue-requests", headers=headers)
    assert [x["status"] for x in r.json()["data"]] == ["CANCELLED", "RECEIVED"]


async def test_reissue_in_production_not_modifiable(client, factory):
    user, headers = await factory.user()
    card = await factory.card(await factory.account(user, 0), status="LOST")
    r = await client.post(
        f"/v1/cards/{card}/reissue", json={"delivery_address": "HOME"}, headers=idem(headers)
    )
    rid = r.json()["data"]["request_id"]
    async with SessionLocal() as db, db.begin():
        await db.execute(
            update(ReissueRequest).where(ReissueRequest.request_id == rid).values(status="IN_PRODUCTION")
        )
    r = await client.patch(
        f"/v1/reissue-requests/{rid}", json={"delivery_address": "WORK"}, headers=idem(headers)
    )
    assert r.status_code == 409 and r.json()["error"]["code"] == "REISSUE_REQUEST_NOT_MODIFIABLE"
    # 제작 중인 신청도 "취소되지 않은 신청" → 새 신청 불가
    r = await client.post(
        f"/v1/cards/{card}/reissue", json={"delivery_address": "WORK"}, headers=idem(headers)
    )
    assert r.status_code == 409 and r.json()["error"]["code"] == "REISSUE_REQUEST_ALREADY_EXISTS"


async def test_reissue_validation_and_ownership(client, factory):
    user, headers = await factory.user()
    card = await factory.card(await factory.account(user, 0), status="LOST")
    r = await client.post(
        f"/v1/cards/{card}/reissue", json={"delivery_address": "집"}, headers=idem(headers)
    )
    assert r.status_code == 422
    r = await client.post(
        f"/v1/cards/{card}/reissue", json={"delivery_address": "HOME"}, headers=idem(headers)
    )
    rid = r.json()["data"]["request_id"]

    _, other_headers = await factory.user()
    r = await client.get(f"/v1/reissue-requests/{rid}", headers=other_headers)
    assert r.status_code == 403 and r.json()["error"]["code"] == "REISSUE_REQUEST_FORBIDDEN"
    r = await client.patch(
        f"/v1/reissue-requests/{rid}", json={"delivery_address": "WORK"}, headers=idem(other_headers)
    )
    assert r.status_code == 403
    r = await client.get(f"/v1/cards/{card}/reissue-requests", headers=other_headers)
    assert r.status_code == 403
    r = await client.get("/v1/reissue-requests/nope", headers=headers)
    assert r.status_code == 404
