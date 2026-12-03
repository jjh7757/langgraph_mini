"""설계를 뺀 판(D1 뺌)의 은행 A — 은행 파이썬(bank/.venv)으로 직접 실행하는 실험용 기동 스크립트.

    <bank python> evals/faults/ablated_bank.py --host 127.0.0.1 --port <port>

제품 코드(bank_server)에는 스위치를 넣지 않고, 여기서 허브 호출 함수를 몽키패치한다:
  다른 은행 이체를 허브에 **다시 보낼 때**(같은 프로세스에서 이미 한 번 보낸 transfer_id 를 다시 POST 할 때 —
  5xx · 연결 오류 즉시 재시도, 같은 키 재요청의 이어 보내기, 확인 작업의 404 재전송) 새 transfer_id 를 만들어 보낸다.
  허브가 그 새 id 로 완료라고 답하면 은행은 원래 행을 완료로 마무리한다(원래 코드 그대로). 허브 · 받는 은행 쪽에는
  거래가 하나 더 생긴다 — "층마다 새 키" 설계의 재전송.
"""

import argparse
import uuid

import uvicorn

from bank_server.domains.interbank import hub_client
from bank_server.domains.interbank import service as interbank_service_module

_sent: set[str] = set()
_original_call = hub_client.HubClient.call


async def _call_with_new_id_on_resend(self, method, path, payload=None):
    if method == "POST" and path == "/v1/transfers" and payload is not None:
        original = payload["transfer_id"]
        if original in _sent:
            payload = {**payload, "transfer_id": str(uuid.uuid4())}
        _sent.add(original)
    return await _original_call(self, method, path, payload)


hub_client.HubClient.call = _call_with_new_id_on_resend
assert interbank_service_module.hub is hub_client.hub  # 같은 객체(클래스 메서드를 바꿨으므로 그대로 적용)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()
    from bank_server.main import app

    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
