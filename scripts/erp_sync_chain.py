"""
ERP 수집 세션 자체 연결(체인).

GitHub cron은 늦거나 빠지므로, 수집 실행이 시작하자마자 다음 loop 세션을
workflow_dispatch로 예약한다. 워크플로 concurrency가 cancel-in-progress=false라서
예약된 세션은 대기(pending)했다가 현재 세션이 끝나면 바로 시작한다.

- 다른 실행이 이미 대기/실행 중이면 예약하지 않는다. 대기 중인 full/recent60
  단발 실행을 loop가 대체(취소)하지 않게 하기 위해서다.
- 저장소 변수 ERP_SYNC_CHAIN 이 off 면 예약하지 않는다(비상 정지).
- 예약 실패는 수집을 막지 않는다. 경고만 남기고 종료 코드 0을 돌려준다.
"""

import argparse
import json
import os
import sys
import time

import erp_sync_watchdog as watchdog


WORKFLOW = "amarans-sync.yml"
CHAIN_REF = "main"
# 시작을 기다리는 상태. 이런 실행이 있으면 다음 세션이 이미 있는 것이다.
# in_progress는 제외한다: 같은 그룹에서 동시에 도는 다른 실행은 취소되어 끝나는 중인 실행뿐이다.
WAITING_RUN_STATUSES = ("queued", "pending", "waiting", "requested")


def chain_disabled():
    return (os.environ.get("ERP_SYNC_CHAIN") or "").strip().lower() == "off"


def other_waiting_runs(runs, current_run_id):
    current = str(current_run_id or "")
    return [
        run for run in runs or []
        if run.get("status") in WAITING_RUN_STATUSES and str(run.get("id")) != current
    ]


def list_recent_runs():
    data = watchdog.github_api(f"/actions/workflows/{WORKFLOW}/runs?per_page=20")
    return data.get("workflow_runs", []) if isinstance(data, dict) else []


def dispatch_next_loop():
    watchdog.github_api(
        f"/actions/workflows/{WORKFLOW}/dispatches",
        method="POST",
        data={"ref": CHAIN_REF, "inputs": {"mode": "loop"}},
    )


def ensure_next_session(stage, attempts=3, sleep=time.sleep):
    """다음 loop 세션이 없으면 예약한다. 결과 문자열을 돌려준다."""
    if chain_disabled():
        return "disabled"
    current_run_id = os.environ.get("GITHUB_RUN_ID", "")
    for attempt in range(1, attempts + 1):
        try:
            others = other_waiting_runs(list_recent_runs(), current_run_id)
            if others:
                first = others[0]
                print(f"[{stage}] next session already exists: run {first.get('id')} "
                      f"({first.get('event')}, {first.get('status')})")
                return "exists"
            dispatch_next_loop()
            print(f"[{stage}] next loop session queued on {CHAIN_REF} (attempt {attempt})")
            return "dispatched"
        except Exception as exc:  # 토큰은 예외 메시지에 들어가지 않는다.
            print(f"[{stage}] chain attempt {attempt} failed: {exc}")
            if attempt < attempts:
                sleep(10 * attempt)
    print(f"::warning title=ERP sync chain::다음 수집 세션 예약 실패 ({stage}). "
          "감시 워크플로나 cron이 복구합니다.")
    return "failed"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--stage", choices=("start", "end"), default="start")
    args = parser.parse_args()
    result = ensure_next_session(args.stage)
    if result == "disabled":
        print("ERP_SYNC_CHAIN=off: next session not scheduled")
    print(json.dumps({"stage": args.stage, "result": result}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
