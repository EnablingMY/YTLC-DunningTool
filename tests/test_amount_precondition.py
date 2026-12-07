# -*- coding: utf-8 -*-
"""
test_amount_precondition.py - offline tests for the level money gate
(engine._check_amount_precondition) and its DB query shapes.

Business rule (2026-12-04): D_DIFF_DAYS picks the rule from the instance
DUE_DATE, so the tool can always manufacture an instance/action - but the
deal job consumes the money views:
    Level 0    DUE_AMOUNT      latest closed cycle (STATE='C',
                                CYCLE_END_DATE < SYSDATE) must have charges
    Level 1+   V_OVERDUE_AMOUNT closed cycles with TRUNC(DEBT_DATE) past
                                the POST_PAYMENT_MONTHS cutoff must sum up
A future DEBT_DATE (the Level-0 window) never qualifies -> NULL sum ->
the deal job runs with no money (DEBIT_ACTION_HIS.STATE='X').  The gate
must therefore fail fast BEFORE any mutation or trigger.

Also covers the cleanup fix: _restore_billing_cycle must normalise a
leftover future DEBT_DATE back to SYSDATE-3.
"""

import inspect
import os
import sys
import unittest
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dunning_tool.engine import DunningEngine, DunningError  # noqa: E402
from dunning_tool.rule_cache import RuleLevel  # noqa: E402


class VirtualClock:
    def __init__(self):
        self.now = 0.0

    def sleep(self, seconds):
        self.now += float(seconds)


class LogRecorder:
    def __init__(self):
        self.lines = []

    def __call__(self, msg):
        self.lines.append(msg)


class FakeDB:
    """Configurable money-query answers plus call recording."""

    def __init__(self, due_amount=None, overdue=None, debt_date=None,
                 cycle_end=None, state='C'):
        self.due_amount = due_amount      # DUE_AMOUNT string or None
        self.overdue = overdue            # (amount, charge) or (None, None)
        self.debt_date = debt_date        # BILLING_CYCLE.DEBT_DATE
        self.cycle_end = cycle_end
        self.state = state                # BILLING_CYCLE.STATE
        self.get_due_amount_calls = 0
        self.get_overdue_amount_calls = 0
        self.set_debt_date_calls = []     # list of dates written
        self.state_reads = 0

    def get_due_amount(self, acct):
        self.get_due_amount_calls += 1
        return self.due_amount

    def get_overdue_amount(self, acct):
        self.get_overdue_amount_calls += 1
        return self.overdue

    def get_billing_cycle_state(self, bc):
        self.state_reads += 1
        return self.state

    def get_billing_cycle_debt_date(self, bc):
        return self.debt_date

    def set_billing_cycle_debt_date(self, bc, target):
        self.set_debt_date_calls.append(target)
        self.debt_date = target          # apply, like the real UPDATE

    def set_cycle_end_date_sysdate_minus(self, bc, days=1):
        self.cycle_end = datetime.now() - timedelta(days=days)

    def get_cycle_end_date(self, bc):
        return self.cycle_end

    def set_billing_cycle_state(self, bc, state):
        self.state = state

    def restore_cycle_end_date(self, bc, date):
        self.cycle_end = date


def make_level(seq, rule_id=14, offset_days=-5):
    return RuleLevel(rule_id=rule_id, group_id=4, parent_rule_id=None,
                     name="L%d" % seq, comments=None,
                     offset_days=offset_days, seq=seq)


def make_engine(db, clock):
    eng = object.__new__(DunningEngine)
    eng.db = db
    eng.ssh = None
    eng.log = LogRecorder()
    eng.tr = lambda text, **kw: (text.format(**kw) if kw else text)
    eng._sleep = clock.sleep
    eng.user_acct = 1250481216
    eng.user_bc = 2994
    eng.restore_wait = 0
    eng.settle_wait = 0
    return eng


class TestAmountPreconditionGate(unittest.TestCase):

    def test_level0_passes_with_amount(self):
        db = FakeDB(due_amount="5.20")
        eng = make_engine(db, VirtualClock())
        self.assertIsNone(eng._check_amount_precondition(make_level(0)))
        self.assertEqual(db.get_due_amount_calls, 1)
        self.assertEqual(db.get_overdue_amount_calls, 0)
        self.assertTrue(any("DUE_AMOUNT = 5.20" in l for l in eng.log.lines))

    def test_level0_empty_amount_raises(self):
        db = FakeDB(due_amount=None)
        eng = make_engine(db, VirtualClock())
        with self.assertRaises(DunningError):
            eng._check_amount_precondition(make_level(0))
        self.assertTrue(any("DUE_AMOUNT is empty" in l for l in eng.log.lines))

    def test_level1_passes_with_overdue(self):
        db = FakeDB(overdue=("12.00", 120000))
        eng = make_engine(db, VirtualClock())
        self.assertIsNone(eng._check_amount_precondition(make_level(1, rule_id=15)))
        self.assertEqual(db.get_overdue_amount_calls, 1)
        self.assertTrue(any("V_OVERDUE_AMOUNT = 12.00" in l for l in eng.log.lines))

    def test_level1_empty_overdue_raises_with_debt_hint(self):
        # the observed 2026-12-04 case: Level-0 window left DEBT_DATE in
        # the future -> the gate normalises it FIRST, then the view query
        # decides (empty here -> abort with the debt-date hint)
        db = FakeDB(overdue=(None, None),
                    debt_date=datetime.now() + timedelta(days=5))
        eng = make_engine(db, VirtualClock())
        with self.assertRaises(DunningError):
            eng._check_amount_precondition(make_level(1, rule_id=15))
        self.assertTrue(any("V_OVERDUE_AMOUNT is empty" in l for l in eng.log.lines))
        # the gate normalised the future DEBT_DATE before querying
        self.assertEqual(len(db.set_debt_date_calls), 1)
        self.assertTrue(any("reset to SYSDATE-3" in l for l in eng.log.lines))
        # the log must point at the actual DEBT_DATE so the operator can act
        self.assertTrue(any("DEBT_DATE = 202" in l for l in eng.log.lines))
        self.assertTrue(any("Run Initial Setup" in l for l in eng.log.lines))

    def test_level1_null_debt_date_normalised_before_query(self):
        # NULL DEBT_DATE (account never prepared) is normalised to
        # SYSDATE-3 first; if the view is still empty the abort hint then
        # shows the CURRENT (normalised) date, not NULL
        db = FakeDB(overdue=(None, None), debt_date=None)
        eng = make_engine(db, VirtualClock())
        with self.assertRaises(DunningError):
            eng._check_amount_precondition(make_level(1, rule_id=15))
        self.assertEqual(len(db.set_debt_date_calls), 1)
        self.assertTrue(any("was NULL or later" in l for l in eng.log.lines))
        self.assertTrue(any("DEBT_DATE = 202" in l for l in eng.log.lines))

    def test_level1_state_a_self_healed_before_query(self):
        # exact 2026-12-04 log scenario: Level-0 cleanup derived STATE='A'
        # from a future CYCLE_END_DATE; V_OVERDUE_AMOUNT sums only
        # STATE='C' cycles, so the gate must force 'C' BEFORE querying
        db = FakeDB(overdue=("10.00", 100000), state="A",
                    debt_date=datetime.now() - timedelta(days=3))
        eng = make_engine(db, VirtualClock())
        self.assertIsNone(eng._check_amount_precondition(make_level(1, rule_id=15)))
        self.assertEqual(db.state, "C")           # healed
        self.assertEqual(db.get_overdue_amount_calls, 1)
        self.assertTrue(any("V_OVERDUE_AMOUNT = 10.00" in l for l in eng.log.lines))

    def test_level1_after_level0_restore_full_chain(self):
        # full closed loop: L0 leaves future DEBT_DATE -> restore block
        # normalises it AND sets STATE='A' (future original cycle end,
        # 2026-12-07 in the log) -> the L1 gate self-heals STATE and
        # queries the view
        future = datetime.now() + timedelta(days=5)
        db = FakeDB(debt_date=future, overdue=("7.30", 73000),
                    cycle_end=datetime.now() + timedelta(days=3), state="C")
        eng = make_engine(db, VirtualClock())
        eng._restore_billing_cycle(None)       # sets STATE='A' (cycle_end future)
        self.assertEqual(db.state, "A")
        self.assertIsNone(eng._check_amount_precondition(make_level(1, rule_id=15)))
        self.assertEqual(db.state, "C")
        self.assertEqual(len(db.set_debt_date_calls), 1)   # the normalisation

    def test_higher_level_uses_overdue_view(self):
        db = FakeDB(overdue=("3.00", 30000))
        eng = make_engine(db, VirtualClock())
        self.assertIsNone(eng._check_amount_precondition(make_level(5, rule_id=25)))
        self.assertEqual(db.get_due_amount_calls, 0)
        self.assertTrue(any("V_OVERDUE_AMOUNT = 3.00" in l for l in eng.log.lines))


class TestRestoreNormalisesFutureDebtDate(unittest.TestCase):

    def test_future_debt_date_reset_to_sysdate_minus_3(self):
        future = datetime.now() + timedelta(days=5)
        past = datetime.now() - timedelta(days=2)
        db = FakeDB(debt_date=future, cycle_end=past)
        eng = make_engine(db, VirtualClock())
        eng._restore_billing_cycle(None)
        self.assertEqual(len(db.set_debt_date_calls), 1)
        written = db.set_debt_date_calls[0]
        self.assertLess(written, datetime.now())
        self.assertGreaterEqual(written, datetime.now() - timedelta(days=3, minutes=1))

    def test_past_debt_date_left_alone(self):
        past = datetime.now() - timedelta(days=2)
        db = FakeDB(debt_date=past, cycle_end=past)
        eng = make_engine(db, VirtualClock())
        eng._restore_billing_cycle(None)
        self.assertEqual(db.set_debt_date_calls, [])

    def test_null_debt_date_left_alone(self):
        db = FakeDB(debt_date=None, cycle_end=None)
        eng = make_engine(db, VirtualClock())
        eng._restore_billing_cycle(None)   # must not raise
        self.assertEqual(db.set_debt_date_calls, [])

    def test_level0_runs_then_next_level_gates_on_overdue(self):
        # full chain: L0 leaves future DEBT_DATE -> restore normalises it
        # -> the L1 money gate now queries the view (DB decides result)
        future = datetime.now() + timedelta(days=5)
        db = FakeDB(debt_date=future, overdue=(None, None),
                    cycle_end=datetime.now() - timedelta(days=1))
        eng = make_engine(db, VirtualClock())
        eng._restore_billing_cycle(None)
        with self.assertRaises(DunningError):
            eng._check_amount_precondition(make_level(1, rule_id=15))
        # one write (the normalisation), and the gate still queried the view
        self.assertEqual(len(db.set_debt_date_calls), 1)
        self.assertEqual(db.get_overdue_amount_calls, 1)


class TestRunSimulationGatesBeforeMutation(unittest.TestCase):

    def _engine_with_real_run_simulation(self, db, clock):
        eng = make_engine(db, clock)
        triggered = []

        class FakeAPI:
            def trigger_debit_action_job(self):
                triggered.append("job")
                return True

            def trigger_debit_action_deal_job(self):
                triggered.append("deal")
                return True

        eng.api = FakeAPI()
        eng.rules = type("R", (), {
            "levels_for_group": staticmethod(lambda gid: [make_level(0)]),
            "get_by_rule_id": staticmethod(lambda rid: None),
            "first_rule_id": staticmethod(lambda gid: 14),
        })()
        eng.db.close_active_overdue_inst = lambda acct: True
        eng.db.get_overdue_inst = lambda acct: (16059930, None)
        eng.db.get_current_max_rule_id = lambda inst: None
        eng.db.verify_rule_action = lambda inst, rid: None
        eng.db.set_inst_due_date = lambda inst, dt: True
        eng.db.set_billing_cycle_state = lambda bc, st: True
        eng.db.get_billing_cycle_state = lambda bc: "C"
        return eng, triggered

    def test_level1_empty_overdue_aborts_before_any_trigger(self):
        # empty overdue view + instance exists: the gate must abort BEFORE
        # the level-0 window is opened, instances are closed or jobs fire
        db = FakeDB(overdue=(None, None),
                    debt_date=datetime.now() + timedelta(days=5))
        clock = VirtualClock()
        eng, triggered = self._engine_with_real_run_simulation(db, clock)
        with self.assertRaises(DunningError):
            eng.run_simulation(make_level(1, rule_id=15))
        self.assertEqual(triggered, [])
        # no DEBT_DATE write happened BEFORE the gate raised; the only
        # write is the finally-block normalising the leftover future date
        self.assertEqual(len(db.set_debt_date_calls), 1)

    def test_level0_empty_due_amount_aborts_before_any_trigger(self):
        db = FakeDB(due_amount=None)
        clock = VirtualClock()
        eng, triggered = self._engine_with_real_run_simulation(db, clock)
        with self.assertRaises(DunningError):
            eng.run_simulation(make_level(0))
        self.assertEqual(triggered, [])


class TestMoneyQueryShapes(unittest.TestCase):
    """SQL shape of the two money queries (no live connection)."""

    def test_get_due_amount_sql(self):
        from dunning_tool.db_manager import DatabaseManager
        src = inspect.getsource(DatabaseManager.get_due_amount)
        self.assertIn("AS DUE_AMOUNT", src)
        self.assertIn("B.STATE = 'C'", src)
        self.assertIn("TRUNC(B.CYCLE_END_DATE) < TRUNC(SYSDATE)", src)
        self.assertIn("ORDER BY B.BILLING_CYCLE_ID DESC", src)
        # ROWNUM must be OUTSIDE the ORDER BY sub-query (classic Oracle trap)
        self.assertLess(src.index("ORDER BY B.BILLING_CYCLE_ID DESC"),
                        src.index("WHERE ROWNUM = 1"))

    def test_get_overdue_amount_sql(self):
        from dunning_tool.db_manager import DatabaseManager
        src = inspect.getsource(DatabaseManager.get_overdue_amount)
        self.assertIn("V_OVERDUE_AMOUNT", src)
        self.assertIn("V_OVERDUE_CHARGE", src)
        self.assertIn("B.STATE = 'C'", src)
        self.assertIn("TRUNC(B.DEBT_DATE) <", src)
        self.assertIn("POST_PAYMENT_MONTHS", src)
        # the payment-term cutoff sub-query must filter by the same account
        self.assertEqual(src.count("ACCT_ID = :ACCT_ID"), 2)
        # mirrored from V_OVERDUE_AMOUNT.sql, one shared bind dict
        self.assertIn('{"ACCT_ID": acct_id}', src)

    def test_level0_gate_runs_after_window_in_run_simulation(self):
        # Level-0 ordering: window FIRST, then the money gate - the
        # DUE_AMOUNT view needs CYCLE_END_DATE already shifted
        src = inspect.getsource(DunningEngine.run_simulation)
        idx_window = src.index("_open_level0_window(level)")
        idx_gate = src.index("self._check_amount_precondition(level)")
        self.assertLess(idx_window, idx_gate)

    def test_level0_gate_asserts_state_c(self):
        # DUE_AMOUNT view predicate includes STATE='C'
        src = inspect.getsource(DunningEngine._check_amount_precondition)
        self.assertIn("_ensure_state_c_for_generation", src)

    def test_restore_normalises_in_finally(self):
        src = inspect.getsource(DunningEngine._restore_billing_cycle)
        self.assertIn("set_billing_cycle_debt_date", src)
        self.assertIn("SYSDATE-3", src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
