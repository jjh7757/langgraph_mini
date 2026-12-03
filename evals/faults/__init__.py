"""4단계 장애 주입 실험(LLM 없음, 결정적) — `uv run python -m evals.faults.run --repeat 100 [--variant safe|ablated]`.

설계서 "평가 계획 가"의 장애 7가지를 로컬 허브 + SimBank + 은행 A(evals/hubstack.py) 위에서 실제 Orchestration ·
bankapi · 그래프(가짜 LLM)로 돌리고, 은행 A · 허브 · SimBank 장부를 대조해 안전 지표를 센다. 결과 표는 평가/metrics.md.
"""
