"""승인 내용 해시 — action + 정규화한 params 의 SHA-256.

정규화: json_codec.encode(저장소들이 쓰는 것과 같은 규칙 — dataclass · Enum · date 는 타입 태그가
붙은 dict 로, tuple 은 list 로) → 키 정렬 JSON. 그래서 JSON 파일 · Redis · Postgres 에 저장했다가
다시 읽은 params(tuple 이 list 로 바뀌는 등)도 같은 해시가 나온다.
"""

import hashlib
import json

from .. import json_codec as codec


def compute_params_hash(action: str, params: dict) -> str:
    canonical = json.dumps(
        {"action": action, "params": codec.encode(params)},
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
