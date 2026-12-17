r"""
test_sequence_repro.py - LIVE repro of the customer's 5-step dunning sequence
on one test account:

    0. Barring Reminder  (Level 0, rule 14)
    1. Barring           (Level 1, rule 15)
    2. Suspension        (Level 4, rule 19)
    3. CTOS Blacklist    (Level 6, rule 23)
    4. Termination       (Level 9, rule 27)

Verifies whether executing Termination ALSO executes a leftover Barring
(Level 1) action in the same DebitActionDealJob batch - the exact behaviour
the customer reported for 300409151.

Mechanism under test:
  * every instance rebuild auto-creates a Level-1 debit_action with
    SCHED_TIME = create_time + ~30 min (jobserver business logic)
  * DebitActionDealJob batch-executes ALL due actions of the account
  * so if the Termination run happens AFTER a leftover L1 became due
    (gap > 30 min since its rebuild), that Barring is swept together
    with the Termination

Usage:
  python tools\test_sequence_repro.py <acct_nbr> [--gaps 60,180,180,180]
Default gaps (seconds before L1/L4/L6/L9... L9 is dynamic): the script
waits until the earliest pending Level-1 action is DUE (+60s buffer),
then runs Level 9.
"""

import os
import sys
import time
import traceback
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)                       # import sibling tool modules
sys.path.insert(0, os.path.dirname(HERE))      # repo root for dunning_tool

from dunning_tool.config_loader import ConfigLoader
from dunning_tool.engine import DunningEngine

from test_level9_side_effects import Tee, banner, snapshot

L1_RULE_ID = 15


def db_now(engine):
    return engine.db.query_one("SELECT SYSDATE FROM DUAL")[0]


def pending_l1_actions(engine):
    """Pending (STATE='A') Level-1 debit_action rows for the account."""
    return engine.db.query_all(
        "SELECT da.DEBIT_ACTION_ID, da.STATE, da.SCHED_TIME, dra.INST_ID "
        "  FROM DEBIT_ACTION da "
        "  JOIN DEBIT_ACCT_OVERDUE_RELA_ACTION dra "
        "       ON dra.DEBIT_ACTION_ID = da.DEBIT_ACTION_ID "
        "  JOIN DEBIT_ACCT_OVERDUE_INST di ON di.INST_ID = dra.INST_ID "
        " WHERE di.ACCT_ID = :a AND dra.DEBIT_RULE_ID = 15 "
        "   AND da.STATE = 'A' "
        " ORDER BY da.SCHED_TIME", {"a": engine.user_acct})


def wait_until(engine, when, label, poll=30):
    """Sleep until the DB clock reaches `when` (datetime)."""
    while True:
        now = db_now(engine)
        remaining = (when - now).total_seconds()
        if remaining <= 0:
            return
        print("    ... %d more seconds until %s (%s)"
              % (int(remaining), when, label), flush=True)
        time.sleep(min(remaining, poll))


def run_level(engine, seq, label):
    levels = {lv.seq: lv for lv in engine.levels()}
    lv = levels.get(seq)
    if lv is None:
        print("!! Level %s not available on this group" % seq)
        return None
    print("\n>>> [%s] running Level %s (rule %s: %s)"
          % (datetime.now().strftime("%H:%M:%S"), seq, lv.rule_id, lv.name),
          flush=True)
    return engine.run_simulation(lv)


def his_rows_between(engine, lo, hi):
    """DEBIT_ACTION_HIS rows for the account stamped in [lo, hi]."""
    return engine.db.query_all(
        "SELECT dh.DEBIT_ACTION_ID, dh.STATE, dh.STATE_DATE, "
        "       dra.DEBIT_RULE_ID, dr.RULE_NAME, dra.EXEC_TIME "
        "  FROM DEBIT_ACTION_HIS dh "
        "  JOIN DEBIT_ACCT_OVERDUE_RELA_ACTION dra "
        "       ON dra.DEBIT_ACTION_ID = dh.DEBIT_ACTION_ID "
        "  JOIN DEBIT_RULE dr ON dr.DEBIT_RULE_ID = dra.DEBIT_RULE_ID "
        "  JOIN DEBIT_ACCT_OVERDUE_INST di ON di.INST_ID = dra.INST_ID "
        " WHERE di.ACCT_ID = :a AND dh.STATE_DATE BETWEEN :lo AND :hi "
        " ORDER BY dh.STATE_DATE",
        {"a": engine.user_acct, "lo": lo, "hi": hi})


def main():
    acct = sys.argv[1] if len(sys.argv) > 1 else None
    gaps = [60, 180, 180, 180]              # before L1, L4, L6, (L9=dynamic)
    if "--gaps" in sys.argv:
        gaps = [int(x) for x in
                sys.argv[sys.argv.index("--gaps") + 1].split(",")]
    if acct is None:
        print(__doc__)
        sys.exit(2)

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    sys.stdout = Tee(os.path.join(
        "debug_probes", "_seq_%s_%s.log" % (acct, stamp)))
    print("SEQUENCE REPRO  acct=%s  gaps=%s  start=%s"
          % (acct, gaps, datetime.now()))
    print("Steps: 0.BarringReminder(L0) 1.Barring(L1) 2.Suspension(L4) "
          "3.CTOS(L6) 4.Termination(L9)")

    config = ConfigLoader().load()
    engine = DunningEngine(config, print,
                           lambda t, **kw: t.format(**kw) if kw else t)
    engine.start()
    try:
        engine.get_account(acct)
        before = snapshot(engine, "BEFORE")

        banner("STEP 0: INITIAL SETUP")
        t_setup = db_now(engine)
        engine.run_initial_setup()

        run_level(engine, 0, "Barring Reminder")

        for seq, gap, name in ((1, gaps[0], "Barring"),
                               (4, gaps[1], "Suspension"),
                               (6, gaps[2], "CTOS Blacklist")):
            print("\n>>> sleeping %ds before %s (Level %s)..." % (gap, name, seq))
            time.sleep(gap)
            run_level(engine, seq, name)

        banner("PRE-L9: pending Level-1 (Barring) actions")
        rows = pending_l1_actions(engine)
        if not rows:
            print("  (no pending L1 actions - dynamic wait skipped)")
            target = db_now(engine) + timedelta(seconds=30)
        else:
            for r in rows:
                print("  action=%s state=%s sched=%s inst=%s"
                      % (r[0], r[1], r[2], r[3]))
            target = rows[0][2] + timedelta(seconds=60)   # earliest + buffer
        print("  waiting until earliest pending L1 is DUE: %s" % target)
        wait_until(engine, target, "earliest pending L1 due")

        banner("STEP 4: TERMINATION (Level 9)")
        l9_start = db_now(engine)
        result = run_level(engine, 9, "Termination")
        l9_end = db_now(engine) + timedelta(seconds=2)
        print("L9 result: %s" % result)

        after = snapshot(engine, "AFTER")
        banner("HIS rows executed during the Termination window [%s .. %s]"
               % (l9_start, l9_end))
        his = his_rows_between(engine, l9_start, l9_end)
        l1_swept = [r for r in his if r[3] == L1_RULE_ID]
        for r in his:
            print("  action=%-10s st=%s at=%s rule=%-4s %-46s exec=%s"
                  % (r[0], r[1], r[2], r[3], str(r[4])[:46], r[5]))
        if not his:
            print("  (none)")
        banner("VERDICT")
        if l1_swept:
            print("  REPRODUCED: Barring (Level 1) executed together with "
                  "Termination in the same deal-job batch:")
            for r in l1_swept:
                print("    action=%s his_state=%s at=%s exec_time=%s"
                      % (r[0], r[1], r[2], r[5]))
        else:
            print("  NOT reproduced: no Level-1 action executed in the L9 "
                  "window. His rows above; pending L1s were:")
            for r in pending_l1_actions(engine):
                print("    action=%s sched=%s" % (r[0], r[2]))
        new = after - before
        banner("DIFF vs BEFORE (all rows created/executed this session)")
        for r in sorted(new, key=lambda x: (str(x[4] or ""), str(x[1]))):
            print("  inst=%s rule=%-4s %-46s action=%-10s exec=%-19s created=%s"
                  % (r[0], r[1], r[2], r[3], r[4], r[5]))
        if not new:
            print("  (nothing)")
    except Exception:
        traceback.print_exc()
        raise
    finally:
        try:
            engine.close()
        except Exception:
            pass
        sys.stdout.flush()


if __name__ == "__main__":
    main()
