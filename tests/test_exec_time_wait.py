# -*- coding: utf-8 -*-
"""
test_exec_time_wait.py - offline tests for DunningEngine._wait_for_exec_time
and its timeout diagnosis.

DebitActionDealJob is a Stateful Quartz job; even for the single test
account in TMP_DUNNING the deal takes tens of seconds, and a trigger
sent while the jobserver is still booting is accepted by Quartz but never
reaches the business code.  The engine must poll EXEC_TIME instead of
sleeping a fixed delay and then declaring failure, and on timeout it
must explain WHY.  These tests drive the loop with a scripted fake DB /
fake SSH and a sleep that advances a virtual clock (no real waiting,
no network).

Loop contract (engine._wait_for_exec_time):
    waited starts at 0; every iteration sleeps `interval` first, then
    probes EXEC_TIME, then the action STATE, then the timeout budget.
    So a probe at step n has consumed exactly n * interval seconds.
"""

import inspect
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dunning_tool.engine import DunningEngine  # noqa: E402


class VirtualClock:
    def __init__(self):
        self.now = 0.0

    def sleep(self, seconds):
        self.now += float(seconds)


class ScriptedDB:
    """get_exec_time / get_action_state return the next scripted answer.

    The last scripted value is sticky so a test can express "and then it
    stays like that" without padding the script.
    """

    def __init__(self, exec_times, states):
        self._exec = list(exec_times)
        self._states = list(states)
        self.exec_calls = 0
        self.state_calls = 0
        # diagnosis hooks (overridden per test)
        self.fired_state = None
        self.action_error = None

    @staticmethod
    def _next(script):
        return script.pop(0) if len(script) > 1 else script[0]

    def get_exec_time(self, inst_id):
        self.exec_calls += 1
        return self._next(self._exec)

    def get_action_state(self, action_id):
        self.state_calls += 1
        return self._next(self._states)

    def get_deal_job_fired_state(self):
        return self.fired_state

    def get_action_error(self, action_id):
        return self.action_error


class FakeSSH:
    def __init__(self, uptime=3600, host="10.0.0.1", raise_exc=None):
        self.uptime = uptime
        self.raise_exc = raise_exc
        self._cfg = {"host": host}

    def jobserver_uptime_seconds(self):
        if self.raise_exc is not None:
            raise self.raise_exc
        return self.uptime


class LogRecorder:
    def __init__(self):
        self.lines = []

    def __call__(self, msg):
        self.lines.append(msg)


def make_engine(db, clock, max_wait=60, interval=10, settle=4,
                action_wait=600, ssh=None):
    eng = object.__new__(DunningEngine)
    eng.db = db
    eng.ssh = ssh or FakeSSH()
    eng.log = LogRecorder()
    eng.tr = lambda text, **kw: (text.format(**kw) if kw else text)
    eng._sleep = clock.sleep
    eng.max_wait = max_wait
    eng.action_wait = action_wait
    eng.post_trigger_wait = interval
    eng.settle_wait = settle
    return eng


class TestWaitForExecTime(unittest.TestCase):

    def test_polls_until_exec_time_appears(self):
        # NULL, NULL, then stamped -> must keep polling, not give up
        db = ScriptedDB([None, None, "2026-11-27 16:40:00"], ["A", "A", "A"])
        clock = VirtualClock()
        eng = make_engine(db, clock, interval=10, action_wait=120)
        result = eng._wait_for_exec_time(16059752, 110712001)
        self.assertEqual(result, "2026-11-27 16:40:00")
        self.assertEqual(clock.now, 30)         # 3 probes x 10s
        self.assertEqual(db.exec_calls, 3)
        self.assertTrue(any("EXEC_TIME generated after 30s" in l for l in eng.log.lines))

    def test_success_on_first_probe(self):
        db = ScriptedDB(["T1"], ["A"])
        clock = VirtualClock()
        eng = make_engine(db, clock)
        self.assertEqual(eng._wait_for_exec_time(1, 2), "T1")
        self.assertEqual(clock.now, 10)         # one interval
        self.assertEqual(db.state_calls, 0)     # state not needed on success

    def test_no_diagnosis_on_success(self):
        db = ScriptedDB(["T1"], ["A"])
        eng = make_engine(db, VirtualClock())
        eng._wait_for_exec_time(1, 2)
        self.assertFalse(any("jobserver" in l or "Quartz" in l for l in eng.log.lines))

    def test_stops_when_action_reaches_terminal_state(self):
        # job finished the action with an error but did not stamp EXEC_TIME
        db = ScriptedDB([None, None], ["A", "E"])
        clock = VirtualClock()
        eng = make_engine(db, clock, action_wait=600, interval=10)
        self.assertIsNone(eng._wait_for_exec_time(1, 2))
        # must NOT have waited the full 600s, and no timeout diagnosis either
        self.assertEqual(clock.now, 20)         # 2 probes x 10s
        self.assertTrue(any("STATE=E without EXEC_TIME after 20s" in l for l in eng.log.lines))
        self.assertFalse(any("restarted" in l for l in eng.log.lines))

    def test_all_terminal_state_codes_stop_the_wait(self):
        for code in ("S", "F", "E"):
            db = ScriptedDB([None], [code])
            clock = VirtualClock()
            eng = make_engine(db, clock, action_wait=600, interval=10)
            self.assertIsNone(eng._wait_for_exec_time(1, 2), code)
            self.assertEqual(clock.now, 10, code)

    def test_timeout_reports_still_null_then_diagnoses(self):
        db = ScriptedDB([None], ["A"])
        clock = VirtualClock()
        ssh = FakeSSH(uptime=3600)
        eng = make_engine(db, clock, interval=10, action_wait=60, ssh=ssh)
        self.assertIsNone(eng._wait_for_exec_time(1, 2))
        # polls at 10..60 (6 probes); the 60s probe sees waited >= 60 -> stop
        self.assertEqual(clock.now, 60)
        self.assertEqual(db.exec_calls, 6)
        self.assertTrue(any("still NULL after 60s" in l for l in eng.log.lines))
        self.assertEqual(sum("Still waiting" in l for l in eng.log.lines), 6)
        # diagnosis tail is always printed
        self.assertTrue(any("raise general.action_wait" in l for l in eng.log.lines))

    def test_does_not_overshoot_budget_much_on_fractional_interval(self):
        db = ScriptedDB([None], ["A"])
        clock = VirtualClock()
        eng = make_engine(db, clock, interval=7, settle=4, action_wait=30)
        eng._wait_for_exec_time(1, 2)
        # polls at 7,14,21,28,35 -> 35 >= 30 -> stop (never sleeps past 30+7)
        self.assertEqual(clock.now, 35)
        self.assertLessEqual(clock.now, 30 + 7)

    def test_pending_state_codes_keep_waiting(self):
        # 'A' (active) is not terminal - only S/F/E end the wait
        db = ScriptedDB([None, None, None, "T"], ["A", "A", "A", "A"])
        clock = VirtualClock()
        eng = make_engine(db, clock, action_wait=100, interval=10)
        self.assertEqual(eng._wait_for_exec_time(1, 2), "T")
        self.assertEqual(clock.now, 40)

    def test_unknown_or_missing_state_does_not_abort(self):
        # debit_action row gone / unexpected code: keep polling until timeout
        db = ScriptedDB([None], [None])
        clock = VirtualClock()
        eng = make_engine(db, clock, interval=10, action_wait=20)
        self.assertIsNone(eng._wait_for_exec_time(1, 2))
        self.assertEqual(clock.now, 20)

    def test_zero_budget_still_probes_once(self):
        # action_wait misconfigured to 0: must not spin or crash, one probe
        db = ScriptedDB([None], ["A"])
        clock = VirtualClock()
        eng = make_engine(db, clock, interval=10, action_wait=0)
        self.assertIsNone(eng._wait_for_exec_time(1, 2))
        self.assertEqual(db.exec_calls, 1)
        self.assertEqual(clock.now, 10)

    def test_budget_comes_from_action_wait_not_max_wait(self):
        # max_wait is shared with instance generation (fast); the action
        # poll must use its own, longer budget.
        db = ScriptedDB([None], ["A"])
        clock = VirtualClock()
        eng = make_engine(db, clock, max_wait=60, interval=10, action_wait=300)
        self.assertIsNone(eng._wait_for_exec_time(1, 2))
        self.assertEqual(clock.now, 300)

    def test_no_queue_backlog_note(self):
        # DebitActionDealJob only processes TMP_DUNNING accounts - a big
        # STATE='A' backlog is irrelevant and must NOT be reported.
        db = ScriptedDB(["T"], ["A"])
        eng = make_engine(db, VirtualClock())
        eng._wait_for_exec_time(1, 2)
        self.assertFalse(any("pending" in l for l in eng.log.lines))

    def test_explicit_arguments_override_config(self):
        # explicit timeout=50 must beat the configured action_wait=999
        db = ScriptedDB([None], ["A"])
        clock = VirtualClock()
        eng = make_engine(db, clock, action_wait=999)
        self.assertIsNone(eng._wait_for_exec_time(1, 2, timeout=50, interval=3))
        self.assertEqual(clock.now, 51)         # 17 probes x 3s, 51 >= 50
        # explicit interval=3 must beat post_trigger_wait=10
        clock2 = VirtualClock()
        eng2 = make_engine(ScriptedDB(["T"], ["A"]), clock2, action_wait=999, interval=10)
        self.assertEqual(eng2._wait_for_exec_time(1, 2, interval=3), "T")
        self.assertEqual(clock2.now, 3)
        # timeout=None falls back to the configured action_wait
        clock3 = VirtualClock()
        eng3 = make_engine(ScriptedDB([None], ["A"]), clock3, action_wait=20)
        self.assertIsNone(eng3._wait_for_exec_time(1, 2, timeout=None, interval=10))
        self.assertEqual(clock3.now, 20)


class TestDiagnoseExecTimeout(unittest.TestCase):
    """_diagnose_exec_timeout explains the timeout without ever crashing."""

    def _eng(self, db=None, ssh=None):
        return make_engine(db or ScriptedDB([None], ["A"]), VirtualClock(), ssh=ssh)

    def test_fresh_restart_is_flagged(self):
        eng = self._eng(ssh=FakeSSH(uptime=45))
        eng._diagnose_exec_timeout(1)
        self.assertTrue(any("restarted only 45s ago" in l for l in eng.log.lines))
        self.assertFalse(any("not found" in l for l in eng.log.lines))

    def test_old_process_is_not_flagged(self):
        eng = self._eng(ssh=FakeSSH(uptime=3600))
        eng._diagnose_exec_timeout(1)
        self.assertFalse(any("restarted only" in l for l in eng.log.lines))

    def test_jobserver_down_is_flagged(self):
        # FakeSSH.jobserver_uptime_seconds must return None when down
        ssh = FakeSSH()
        ssh.uptime = None

        class _Down(FakeSSH):
            def jobserver_uptime_seconds(self):
                return None
        eng = self._eng(ssh=_Down(host="10.26.128.43"))
        eng._diagnose_exec_timeout(1)
        self.assertTrue(any("not found on 10.26.128.43" in l for l in eng.log.lines))

    def test_quartz_state_reported(self):
        db = ScriptedDB([None], ["A"])
        db.fired_state = ("EXECUTING", 1234)
        eng = self._eng(db=db)
        eng._diagnose_exec_timeout(1)
        self.assertTrue(any("trigger is EXECUTING in Quartz (fired 1234s ago)" in l for l in eng.log.lines))

    def test_no_quartz_row_is_silent(self):
        db = ScriptedDB([None], ["A"])
        db.fired_state = None
        eng = self._eng(db=db)
        eng._diagnose_exec_timeout(1)
        self.assertFalse(any("Quartz" in l for l in eng.log.lines))

    def test_business_error_reported(self):
        db = ScriptedDB([None], ["A"])
        db.action_error = "[S-PRF-00001] The subscriber does not exist."
        eng = self._eng(db=db)
        eng._diagnose_exec_timeout(1)
        self.assertTrue(any("[S-PRF-00001]" in l for l in eng.log.lines))

    def test_ssh_failure_does_not_crash(self):
        class _Boom(FakeSSH):
            def jobserver_uptime_seconds(self):
                raise RuntimeError("ssh down")
        eng = self._eng(ssh=_Boom())
        eng._diagnose_exec_timeout(1)           # must not raise
        self.assertTrue(any("uptime check skipped: ssh down" in l for l in eng.log.lines))
        self.assertTrue(any("raise general.action_wait" in l for l in eng.log.lines))

    def test_db_failure_does_not_crash(self):
        class _BoomDB(ScriptedDB):
            def get_deal_job_fired_state(self):
                raise RuntimeError("ora")
            def get_action_error(self, a):
                raise RuntimeError("ora2")
        eng = self._eng(db=_BoomDB([None], ["A"]))
        eng._diagnose_exec_timeout(1)           # must not raise
        self.assertTrue(any("Quartz trigger check skipped: ora" in l for l in eng.log.lines))
        self.assertTrue(any("action error check skipped: ora2" in l for l in eng.log.lines))


class TestDbAndSshHelpers(unittest.TestCase):
    """SQL / command shape of the new helpers (no live connection)."""

    def test_get_action_state_sql(self):
        from dunning_tool.db_manager import DatabaseManager
        src = inspect.getsource(DatabaseManager.get_action_state)
        self.assertIn("SELECT STATE FROM debit_action", src)
        self.assertIn("DEBIT_ACTION_ID = :act", src)
        self.assertNotIn("debit_action_his", src)

    def test_get_deal_job_fired_state_sql(self):
        from dunning_tool.db_manager import DatabaseManager
        src = inspect.getsource(DatabaseManager.get_deal_job_fired_state)
        self.assertIn("POLL_FIRED_TRIGGERS", src)
        self.assertIn("JOB_NAME = 'DebitActionDealJob'", src)

    def test_get_action_error_sql_handles_empty_clob(self):
        from dunning_tool.db_manager import DatabaseManager
        src = inspect.getsource(DatabaseManager.get_action_error)
        self.assertIn("debit_action_his", src)
        self.assertIn("DBMS_LOB.GETLENGTH(ERROR_MSG) > 0", src)   # EMPTY_CLOB() rows
        self.assertIn("DBMS_LOB.SUBSTR", src)                      # materialise LOB
        self.assertIn("ROWNUM = 1", src)
        # sub-query ordering: ROWNUM must be OUTSIDE the ORDER BY
        self.assertLess(src.index("ORDER BY STATE_DATE DESC"), src.index("WHERE ROWNUM = 1"))

    def test_count_pending_docstring_states_scope(self):
        from dunning_tool.db_manager import DatabaseManager
        src = inspect.getsource(DatabaseManager.count_pending_debit_actions)
        self.assertIn("does NOT drain", src)

    def test_ssh_uptime_command(self):
        from dunning_tool.ssh_manager import SSHManager
        src = inspect.getsource(SSHManager.jobserver_uptime_seconds)
        self.assertIn("ps -eo etimes,args", src)
        self.assertIn("self.PROC_PATTERN", src)       # = Dz_app=jobserver (class const)
        self.assertIn("return None", src)


class TestDefaults(unittest.TestCase):

    def test_default_action_wait_is_600(self):
        cfg = {"db": {}, "ssh": {}, "api": {}, "general": {}}
        eng = DunningEngine(cfg, LogRecorder(), lambda s, **k: s)
        self.assertEqual(eng.action_wait, 600)
        self.assertEqual(eng.post_trigger_wait, 10)
        cfg = {"db": {}, "ssh": {}, "api": {}, "general": {"action_wait": 42}}
        self.assertEqual(DunningEngine(cfg, LogRecorder(), lambda s, **k: s).action_wait, 42)

    def test_default_config_and_template_carry_action_wait(self):
        import json
        import os
        from dunning_tool.config_loader import DEFAULT_CONFIG
        self.assertEqual(DEFAULT_CONFIG["general"]["action_wait"], 600)
        for p in ("config.template.json", "config.json"):
            with open(p, encoding="utf-8") as fh:
                self.assertEqual(json.load(fh)["general"]["action_wait"], 600, p)
        self.assertTrue(os.path.exists("config.template.json"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
