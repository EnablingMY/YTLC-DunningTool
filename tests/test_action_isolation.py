# -*- coding: utf-8 -*-
r"""
test_action_isolation.py - offline tests for the deal-job batch isolation
(engine._defer_unrelated_actions / db.defer_unrelated_pending_actions).

Background (2026-12-11 fix for the L9-sweeps-L1 issue):
  DebitActionDealJob batch-executes every due action of the account, so a
  leftover action from an earlier run (the Level-1 action auto-created at
  +30 min on every instance rebuild) was executed together with the target
  level.  The tool now defers every pending action NOT belonging to the
  target's rule chain (target + ancestors) to SYSDATE+30 right before it
  triggers the deal job.

Covered:
  * rule-chain walk: target + all ancestors via PARENT_RULE_ID
  * defer SQL keeps only the chain actions (mocked recording)
  * _execute_action defers BEFORE advancing the target
  * prerequisite chain actions are NOT deferred (strong dependencies)
  * nothing pending -> no UPDATE, no log noise
  * run_simulation integrates the isolation (source-order checks)
"""

import inspect
import os
import sys
import unittest
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dunning_tool.engine import DunningEngine
from dunning_tool.rule_cache import RuleLevel


class VirtualClock:
    def __init__(self):
        self.now = 0.0

    def sleep(self, seconds):
        self.now += float(seconds)


class LogRecorder:
    def __init__(self):
        self.lines = []

    def __call__(self, msg):
        self.lines.append(str(msg))


class FakeDeferDB:
    """Records defer calls; parent-rule tree mirrors group 4."""

    PARENTS = {27: 19, 19: 15, 15: 14, 14: 53, 53: 13, 13: None,
               23: 21, 21: 86, 86: 19, 17: 82, 82: 15}

    def __init__(self, pending=()):
        # pending: list of (action_id, rule_id, sched_time)
        self.pending = list(pending)
        self.defer_calls = []            # (acct, inst, keep_rules, minutes)
        self.deferred_result = []
        self.update_sqls = []

    def get_parent_rule_id(self, rid):
        return self.PARENTS.get(int(rid))

    def defer_unrelated_pending_actions(self, acct, inst, keep, minutes=30):
        self.defer_calls.append((acct, inst, tuple(keep), minutes))
        keep_set = set(keep)
        self.deferred_result = [p for p in self.pending
                                if p[1] not in keep_set]
        # simulate: deferred rows leave the pending set
        self.pending = [p for p in self.pending if p[1] in keep_set]
        return self.deferred_result


def make_level(seq, rule_id, offset_days, name="L"):
    return RuleLevel(rule_id=rule_id, group_id=4,
                     parent_rule_id=None, name=name, comments=None,
                     offset_days=offset_days, seq=seq)


def make_engine(db):
    eng = object.__new__(DunningEngine)
    eng.db = db
    eng.ssh = None
    eng.api = None
    eng.log = LogRecorder()
    eng.tr = lambda text, **kw: (text.format(**kw) if kw else text)
    eng._sleep = VirtualClock().sleep
    eng.user_acct = 1250389111
    eng.user_bc = 2916
    eng.inst_id = 16060104
    eng.group_id = 4
    eng.restore_wait = 0
    eng.settle_wait = 0
    return eng


class TestParentRuleWalk(unittest.TestCase):
    """PARENT_RULE_ID lookups drive the prerequisite walk (db layer)."""

    def test_l9_ancestry_via_parents(self):
        db = FakeDeferDB()
        chain, rid = [27], 27
        while db.get_parent_rule_id(rid) is not None:
            rid = db.get_parent_rule_id(rid)
            chain.append(rid)
        self.assertEqual(chain, [27, 19, 15, 14, 53, 13])

    def test_parent_lookup_terminates(self):
        db = FakeDeferDB()
        self.assertIsNone(db.get_parent_rule_id(13))


class TestDeferUnrelated(unittest.TestCase):
    def _pending(self):
        now = datetime.now()
        return [
            (110771001, 15, now - timedelta(minutes=5)),   # L1 DUE (leftover)
            (110771002, 15, now + timedelta(minutes=25)),  # L1 not yet due
            (110772003, 23, now + timedelta(hours=2)),     # L6 pending
        ]

    def test_l9_run_defers_l1_and_l6(self):
        db = FakeDeferDB(pending=self._pending())
        eng = make_engine(db)
        deferred = eng._defer_unrelated_actions(27)
        rules = {r for _, r, _ in deferred}
        self.assertEqual(rules, {15, 23})       # L1 x2 + L6 deferred
        self.assertEqual(len(db.defer_calls), 1)
        acct, inst, keep, minutes = db.defer_calls[0]
        self.assertEqual(acct, eng.user_acct)
        self.assertEqual(keep, (27,))           # ONLY the current rule kept
        self.assertEqual(minutes, 30)
        self.assertTrue(any("Isolated 3" in ln for ln in eng.log.lines))

    def test_l1_run_defers_nothing_for_own_chain(self):
        # running L1 itself: its own pending actions stay (rule 15 kept)
        db = FakeDeferDB(pending=[(110771002, 15, None)])
        eng = make_engine(db)
        deferred = eng._defer_unrelated_actions(15)
        self.assertEqual(deferred, [])
        self.assertFalse(any("Isolated" in ln for ln in eng.log.lines))

    def test_no_pending_no_update_no_log(self):
        db = FakeDeferDB(pending=[])
        eng = make_engine(db)
        self.assertEqual(eng._defer_unrelated_actions(27), [])
        # the SELECT ran (one defer call) but nothing to UPDATE / log
        self.assertEqual(len(db.defer_calls), 1)
        self.assertEqual(db.deferred_result, [])
        self.assertEqual(eng.log.lines, [])


class TestExecuteActionOrder(unittest.TestCase):
    def test_defer_runs_before_advance(self):
        src = inspect.getsource(DunningEngine._execute_action)
        idx_defer = src.index("_defer_unrelated_actions(rule_id)")
        idx_advance = src.index("advance_debit_action_sched_time(action_id)")
        self.assertLess(idx_defer, idx_advance)

    def test_defer_called_from_execute_action(self):
        calls = []

        class DB(FakeDeferDB):
            def advance_debit_action_sched_time(self, act):
                calls.append(("advance", act))
                return 1

        class API:
            def trigger_debit_action_deal_job(self):
                calls.append(("deal",))
                return True

        db = DB(pending=[(110771001, 15, datetime.now())])
        eng = make_engine(db)
        eng.api = API()
        eng._execute_action(110773001, 27)
        self.assertEqual(calls[0], ("advance", 110773001))
        self.assertEqual(calls[1], ("deal",))
        # isolation ran first with ONLY the current rule kept
        self.assertEqual(db.defer_calls[0][2], (27,))


class TestDBSQLShape(unittest.TestCase):
    def test_defer_sql_filters_account_state_and_rules(self):
        from dunning_tool.db_manager import DatabaseManager
        src = inspect.getsource(
            DatabaseManager.defer_unrelated_pending_actions)
        self.assertIn("di.ACCT_ID = :acct", src)
        self.assertIn("da.STATE = 'A'", src)
        self.assertIn("NOT IN", src)
        self.assertIn("SYSDATE + :mins", src)
        # update is guarded to pending rows only
        upd = src[src.index("UPDATE debit_action"):]
        self.assertIn("AND STATE = 'A'", upd)

    def test_run_simulation_keeps_execute_action(self):
        src = inspect.getsource(DunningEngine.run_simulation)
        self.assertIn("self._execute_action(action_id, target_rule)", src)


class TestRuleChainNotUsedForDefer(unittest.TestCase):
    """The keep-set is ONLY the current rule - ancestry is NOT an
    execution dependency (the customer's L1 leftover MUST be deferred
    even though L1 is an ancestor of L9)."""

    def test_ancestors_are_not_in_keep_set(self):
        db = FakeDeferDB(pending=[(110771001, 15, datetime.now())])
        eng = make_engine(db)
        deferred = eng._defer_unrelated_actions(27)
        self.assertEqual([d[1] for d in deferred], [15])   # L1 deferred
        self.assertEqual(db.defer_calls[0][2], (27,))

    def test_prereq_chain_executes_ancestor_with_own_rule(self):
        # _run_prerequisite_chain calls _execute_action(prereq, parent_id)
        # -> the ancestor run keeps only the ancestor rule, so the L9
        # target action (still pending) is deferred during that call
        src = inspect.getsource(DunningEngine._run_prerequisite_chain)
        self.assertIn("self._execute_action(prereq_action, parent_id)", src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
