"""수집 세션 자체 연결과 감시 정합성 검증. 네트워크/실제 GitHub 호출 없이 실행한다."""

import io
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import erp_sync_chain as chain
import erp_sync_watchdog as watchdog

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "amarans-sync.yml"


def run(run_id, status, event="workflow_dispatch"):
    return {"id": run_id, "status": status, "event": event, "conclusion": None,
            "head_sha": "abc", "run_number": run_id}


class ChainTests(unittest.TestCase):
    def ensure(self, runs, env=None):
        calls = []

        def api(path, method="GET", data=None):
            calls.append((path, method, data))
            if method == "GET":
                if isinstance(runs, Exception):
                    raise runs
                return {"workflow_runs": runs}
            return None

        environ = {"GITHUB_RUN_ID": "100", "ERP_SYNC_CHAIN": ""}
        environ.update(env or {})
        with patch.dict(os.environ, environ), patch.object(watchdog, "github_api", side_effect=api), \
                redirect_stdout(io.StringIO()):
            result = chain.ensure_next_session("start", sleep=lambda _: None)
        return result, calls

    def test_dispatches_loop_on_main_when_no_waiting_run(self):
        # 현재 실행(in_progress)과 끝난 실행만 있으면 다음 세션을 예약한다.
        result, calls = self.ensure([run(100, "in_progress"), run(99, "completed")])
        self.assertEqual(result, "dispatched")
        self.assertEqual(calls[-1], ("/actions/workflows/amarans-sync.yml/dispatches", "POST",
                                     {"ref": "main", "inputs": {"mode": "loop"}}))

    def test_waiting_run_is_not_replaced(self):
        # 대기 중인 full/cron 실행을 loop로 대체(취소)하지 않는다.
        for status in ("pending", "queued", "waiting", "requested"):
            result, calls = self.ensure([run(101, status), run(100, "in_progress")])
            self.assertEqual(result, "exists", status)
            self.assertTrue(all(method == "GET" for _, method, _ in calls))

    def test_current_run_and_finishing_run_do_not_block(self):
        result, _ = self.ensure([run(100, "queued"), run(98, "in_progress")])
        self.assertEqual(result, "dispatched")

    def test_emergency_stop_skips_all_api_calls(self):
        for value in ("off", "OFF", " Off "):
            result, calls = self.ensure([], {"ERP_SYNC_CHAIN": value})
            self.assertEqual(result, "disabled")
            self.assertEqual(calls, [])
        result, _ = self.ensure([], {"ERP_SYNC_CHAIN": "on"})
        self.assertEqual(result, "dispatched")

    def test_api_failure_is_retried_then_reported_without_raising(self):
        result, calls = self.ensure(RuntimeError("network down"))
        self.assertEqual(result, "failed")
        self.assertEqual(len(calls), 3)

    def test_main_always_exits_zero(self):
        with patch.object(chain, "ensure_next_session", return_value="failed"), \
                patch.object(chain.sys, "argv", ["chain", "--stage", "end"]), \
                redirect_stdout(io.StringIO()):
            self.assertEqual(chain.main(), 0)


class WatchdogConsistencyTests(unittest.TestCase):
    def run_watchdog(self, runs):
        stale_time = "2026-12-01T09:00:00+09:00"
        checked = datetime(2026, 12, 1, 12, 0, tzinfo=watchdog.KST)
        written = []
        with patch.object(watchdog, "now_kst", return_value=checked), \
                patch.object(watchdog, "http_json", return_value=stale_time), \
                patch.object(watchdog, "recent_sync_runs", return_value=runs), \
                patch.object(watchdog, "dispatch_sync") as dispatch, \
                patch.object(watchdog, "enable_sync_workflow", return_value=False), \
                patch.object(watchdog, "write_watchdog_status", side_effect=written.append), \
                patch.object(watchdog.sys, "argv", ["watchdog", "--dispatch-on-stale"]), \
                patch.dict(os.environ, {"GITHUB_SHA": "new-sha"}), \
                redirect_stdout(io.StringIO()):
            self.assertEqual(watchdog.main(), 0)
        return written[-1], dispatch

    def test_pending_next_session_is_treated_as_active(self):
        # 최신 실행이 대기 중인 다음 세션이고 실행 중 세션의 커밋이 달라도 중복 dispatch하지 않는다.
        runs = [run(101, "pending"), dict(run(100, "in_progress"), head_sha="old-sha")]
        result, dispatch = self.run_watchdog(runs)
        dispatch.assert_not_called()
        self.assertEqual(result["status"], "stale-sync-already-running")
        self.assertEqual(result["activeRuns"], 2)

    def test_stale_without_active_run_dispatches(self):
        result, dispatch = self.run_watchdog([dict(run(100, "completed"), conclusion="success")])
        dispatch.assert_called_once()
        self.assertEqual(result["status"], "stale-dispatched")

    def test_repair_schedule_keeps_current_workflow(self):
        # 감시의 --repair-schedule이 바뀐 워크플로(체인/concurrency)를 되돌리지 않는다.
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / "amarans-sync.yml"
            shutil.copyfile(WORKFLOW, copy)
            before = copy.read_bytes()
            self.assertFalse(watchdog.ensure_schedule_file(copy))
            self.assertEqual(copy.read_bytes(), before)


class WorkflowShapeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            import yaml
        except ImportError:  # pragma: no cover
            raise unittest.SkipTest("PyYAML not installed")
        cls.text = WORKFLOW.read_text(encoding="utf-8")
        cls.doc = yaml.safe_load(cls.text)

    def test_sessions_do_not_cancel_each_other(self):
        concurrency = self.doc["concurrency"]
        self.assertEqual(concurrency["group"], "amarans-erp-sync")
        self.assertEqual(concurrency["cancel-in-progress"], "${{ github.event_name == 'push' }}")
        self.assertEqual(self.doc["permissions"], {"contents": "read", "actions": "write"})

    def test_chain_runs_before_collection_and_rechecks_at_end(self):
        steps = self.doc["jobs"]["sync"]["steps"]
        names = [step.get("name") for step in steps]
        start = names.index("다음 수집 세션 예약")
        collect = names.index("아마란스 ERP 수집 및 Firebase 업로드")
        install = names.index("의존성 설치")
        end = names.index("다음 수집 세션 재확인")
        self.assertLess(start, install)
        self.assertLess(install, collect)
        self.assertEqual(end, len(steps) - 1)
        self.assertIn("--stage start", steps[start]["run"])
        self.assertIn("--stage end", steps[end]["run"])
        self.assertEqual(steps[end]["if"], "${{ !cancelled() }}")
        for step in (steps[start], steps[end]):
            self.assertTrue(step["continue-on-error"])
            self.assertEqual(step["env"]["ERP_SYNC_CHAIN"], "${{ vars.ERP_SYNC_CHAIN }}")
            self.assertEqual(step["env"]["GITHUB_TOKEN"], "${{ github.token }}")

    def test_cron_block_is_unchanged_and_modes_remain(self):
        self.assertIn(watchdog.EXPECTED_SCHEDULE_BLOCK, self.text.replace("\r\n", "\n"))
        triggers = self.doc[True]  # PyYAML은 'on' 키를 True로 읽는다.
        self.assertEqual(triggers["workflow_dispatch"]["inputs"]["mode"]["options"],
                         ["recent60", "loop", "full"])
        self.assertIn("scripts/erp_sync_chain.py", triggers["push"]["paths"])


if __name__ == "__main__":
    unittest.main()
