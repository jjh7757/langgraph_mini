"""SPEC 2.3 예시 1 · 2, 2.5 예시 3 값과 같은 서명이 나오는지(허브 SPEC "빠른 시작" 2단계 확인과 같은 값)."""

from bank_server.domains.interbank import signing

BANK_KEY, BANK_PUB = "D7frsUqSl9ZuC+7EpHfY1+w6+dAlWqg8vuHVtZfdpg4=", "gxCDPKbN/rIXKDJgn4GZh5JY7I65Cwbk3A/mJjTtPzY="
HUB_KEY, HUB_PUB = "cycR/h4ydSTPkBGuRFO340cDtdAdwrXQjKC4N1GPgtQ=", "yZdBWoR7swp/3CQvh4c58oahhbjxVeaxWWtqmqwDXdo="
TID = "7c9e6679-7425-40de-944b-e07fc1f90ae7"


def test_spec_example_vectors():
    body1 = (
        '{"transfer_id":"7c9e6679-7425-40de-944b-e07fc1f90ae7","to_bank":"902","to_account":"110-123-0001",'
        '"from_account":"110-200-456789","amount":50000,"sender_name":"홍길동","memo":"생활비"}'
    ).encode()
    s1 = signing.sign_request(BANK_KEY, "POST", "/v1/transfers", body1, ts="1762300800")["X-Signature"]
    s2 = signing.sign_request(HUB_KEY, "GET", f"/receive/{TID}", b"", ts="1762300800")["X-Signature"]
    body3 = (
        '{"transfer_id":"7c9e6679-7425-40de-944b-e07fc1f90ae7","status":"COMPLETED","holder_name":"김철수",'
        '"received_at":"2026-11-05T01:20:02Z"}'
    ).encode()
    s3 = signing.sign_response(BANK_KEY, 200, s2, body3, ts="1762300801")["X-Response-Signature"]
    assert s1 == "SY/3NCjTxAR1dC5UXHM/PkQZR9/SMa+wcDBSIrAit0jeHW5JKKgw4vZWKiN2Z7o5V+ywCY7EyWsTEfLf/F3mBw=="
    assert s2 == "IMn6yCKkn/eZGPNY74b3+cNvA/4ax9knE97hh4wCQnPEHe6IEdKREh/Pit3+7bJJjx801OiRbJIvJD0HbKzPAA=="
    assert s3 == "D84tooOZEJ6jehp/BN6dVPw1KZCB+eejxpZOqgggeTW7iJznoyNjQGEFwShbhnX7prHkg9uG9e7rP9IxZS91Dg=="
    # 예시 1 본문은 dumps 결과와 같은 바이트(공백 없음, 한글 그대로)
    assert signing.dumps(
        {"transfer_id": TID, "to_bank": "902", "to_account": "110-123-0001", "from_account": "110-200-456789",
         "amount": 50000, "sender_name": "홍길동", "memo": "생활비"}
    ) == body1


def test_keys_fingerprint_and_fresh_verification():
    assert signing.public_key_of(BANK_KEY) == BANK_PUB
    assert signing.fingerprint(BANK_PUB) == "d61a340fe933017d"
    assert signing.fingerprint(HUB_PUB) == "239a9acfc7ecb8de"
    now = signing.sign_request(BANK_KEY, "GET", "/v1/banks", b"")
    assert signing.verify_request(BANK_PUB, now["X-Timestamp"], "GET", "/v1/banks", b"", now["X-Signature"])
    assert not signing.verify_request(HUB_PUB, now["X-Timestamp"], "GET", "/v1/banks", b"", now["X-Signature"])
    assert not signing.verify_request(BANK_PUB, "1762300800", "GET", "/v1/banks", b"", now["X-Signature"])  # 5분 넘음
    assert not signing.verify_request(BANK_PUB, now["X-Timestamp"], "GET", "/v1/banks", b"", "not-base64!")
    private, public = signing.generate_keypair()
    assert len(private) == 44 and len(public) == 44 and signing.public_key_of(private) == public
