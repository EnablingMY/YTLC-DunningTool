# -*- coding: utf-8 -*-
r"""
repro_l6_sweep.py - LIVE repro of the "Level 6 (Blacklist) also shows
Suspension" report (log_1211.txt, account 1250481710 / ACCT_NBR 300409246,
2026-12-11) on a test account, using the CURRENT build (v4.5 with the
deal-job batch isolation).

DB forensics of the original report (account 1250481710):
  * 15:36-16:03  tool ran L0..L6 sequentially (log_1211.txt lines 296-526);
    each instance rebuild auto-created a Level-1 seed (+30 min);
  * 16:00-16:03  the L6 run executed its PREREQUISITE rule 19 (Level 4,
    suspension&IMEI Block) first - by design, rule tree 23 -> 21 ->
    [86 excluded] -> 19 - then rule 23;
  * 16:08        the L7 run failed; its fallback rebuild left L1/L4/L6
    actions pending;
  * 16:41:50-54  ONE DebitActionDealJob batch executed 6x L1 + L4 + L6
    together (DEBIT_ACTION_HIS same-second rows) - the "suspension along
    with blacklist" the user reported.  The log was produced by a PRE-v4.5
    build (zero "Deferred unrelated action"/"Isolated" lines).

Phases of this repro (current build):
  A) user's sequence: Initial Setup -> L0 L1 L2 L3 L4 L5 L6
     - expect: L6 still executes prereq L4 first (by design),
       every _execute_action emits "Deferred unrelated action ... Isolated N"
     - his-window forensics after every level: which rules ACTUALLY fired
  B) sweep test (the 16:41 scenario): age ALL pending Level-1 leftovers to
     SYSDATE-1 (make them due, like the 33-min-old seeds in the report),
     then run L6 again
     - FIXED build: leftovers are DEFERRED again (Isolated lines), the
       his window contains ONLY L4 (prereq) + L6, no L1 rows
     - PRE-v4.5 build: they would be swept in the same batch

Usage: python tools\repro_l6_sweep.py <acct_id_or_nbr>
"""

import os
import sys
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


class LogRecorder:
    """engine log -> stdout (Tee) + python list (for grep/verdict)."""

    def __init__(self):
        self.lines = []

    def __call__(self, msg):
        self.lines.append(str(msg))
        print(msg)


def pending_actions(engine):
    """Pending (STATE='A') debit_action rows of the account."""
    return engine.db.query_all(
        "SELECT da.DEBIT_ACTION_ID, da.STATE, da.SCHED_TIME, "
        "       dra.DEBIT_RULE_ID, dr.RULE_NAME "
        "  FROM DEBIT_ACTION da "
        "  JOIN DEBIT_ACCT_OVERDUE_RELA_ACTION dra "
        "       ON dra.DEBIT_ACTION_ID = da.DEBIT_ACTION_ID "
        "  JOIN DEBIT_RULE dr ON dr.DEBIT_RULE_ID = dra.DEBIT_RULE_ID "
        "  JOIN DEBIT_ACCT_OVERDUE_INST di ON di.INST_ID = dra.INST_ID "
        " WHERE di.ACCT_ID = :a AND da.STATE = 'A' "
        " ORDER BY da.SCHED_TIME", {"a": engine.user_acct})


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


def run_level_forensic(engine, seq):
    """Run one level; print every HIS row executed inside its window.

    A level failure (DunningError, e.g. the known instance-rebuild timeout
    on accounts with real suspension history) is caught so the sequence
    continues - the HIS window is still printed for forensics."""
    levels = {lv.seq: lv for lv in engine.levels()}
    lv = levels.get(seq)
    if lv is None:
        print("!! Level %s not available on this group" % seq)
        return None, []
    print("\n>>> [%s] running Level %s (rule %s: %s)"
          % (datetime.now().strftime("%H:%M:%S"), seq, lv.rule_id, lv.name),
          flush=True)
    t0 = db_now(engine)
    try:
        result = engine.run_simulation(lv)
    except Exception as exc:
        print("!! Level %s run raised: %s" % (seq, exc))
        result = None
    t1 = db_now(engine) + timedelta(seconds=3)
    his = his_rows_between(engine, t0, t1)
    print(">>> HIS rows executed in the Level-%s window [%s .. %s]:"
          % (seq, t0, t1))
    if not his:
        print("    (none)")
    for r in his:
        print("    action=%-10s st=%s at=%s rule=%-4s %-46s exec=%s"
              % (r[0], r[1], r[2], r[3], str(r[4])[:46], r[5]))
    return result, his


def main():
    acct = sys.argv[1] if len(sys.argv) > 1 else None
    if acct is None:
        print(__doc__)
        sys.exit(2)

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_path = os.path.join(
        "debug_probes", "_l6sweep_%s_%s.log" % (acct, stamp))
    sys.stdout = Tee(log_path)
    print("L6-SUSPENSION SWEEP REPRO  acct=%s  start=%s" % (acct, datetime.now()))
    print("Log file: %s" % log_path)
    has_fix = hasattr(DunningEngine, "_defer_unrelated_actions")
    print("Build check: _defer_unrelated_actions present = %s "
          "(v4.5 batch isolation %s)" % (has_fix, "IN" if has_fix else "NOT IN"))

    config = ConfigLoader().load()
    rec = LogRecorder()
    engine = DunningEngine(config, rec,
                           lambda t, **kw: t.format(**kw) if kw else t)
    engine.start()
    try:
        engine.get_account(acct)
        before = snapshot(engine, "BEFORE")

        banner("PHASE A: user sequence  Initial Setup -> L0 L1 L2 L3 L4 L5 L6")
        engine.run_initial_setup()

        level_his = {}
        for seq in (0, 1, 2, 3, 4, 5, 6):
            result, his = run_level_forensic(engine, seq)
            level_his[seq] = his

        banner("PHASE A SUMMARY: rules that fired per level")
        for seq in (0, 1, 2, 3, 4, 5, 6):
            rules = sorted({r[3] for r in level_his[seq]})
            print("  Level %-2s -> his rules fired: %s"
                  % (seq, rules if rules else "(none)"))
        isolated = [ln for ln in rec.lines
                    if ln.startswith("Isolated") or "Isolated " in ln]
        print("  'Isolated N' log lines during phase A: %d" % len(isolated))
        for ln in isolated:
            print("    %s" % ln)

        banner("PHASE B: sweep test (the 16:41:50-54 scenario)")
        rows = pending_actions(engine)
        print("Pending actions before aging (all should be Level-1 seeds):")
        for r in rows:
            print("  action=%-10s st=%s sched=%s rule=%-4s %s"
                  % (r[0], r[1], r[2], r[3], str(r[4])[:40]))
        if not rows:
            print("  (none pending - sweep test still runs, L6 rebuild "
                  "will create a fresh seed)")
        # age every pending Level-1 action to SYSDATE-1 = "leftover already
        # due", exactly like the 33-minute-old seeds in the original report
        l1_ids = [str(r[0]) for r in rows if int(r[3]) == L1_RULE_ID]
        if l1_ids:
            engine.db.execute(
                "UPDATE debit_action SET sched_time = SYSDATE - 1 "
                " WHERE debit_action_id IN (%s) AND STATE = 'A'"
                % ",".join(l1_ids))
            print("Aged %d pending Level-1 action(s) to SYSDATE-1 (due NOW):"
                  % len(l1_ids))
            for r in pending_actions(engine):
                if int(r[3]) == L1_RULE_ID:
                    print("  action=%s sched=%s (rule %s)"
                          % (r[0], r[1] and r[2], r[3]))

        result, his = run_level_forensic(engine, 6)
        l1_swept = [r for r in his if r[3] == L1_RULE_ID]
        print("\nPending actions AFTER the Phase-B L6 run:")
        for r in pending_actions(engine):
            print("  action=%-10s st=%s sched=%s rule=%-4s %s"
                  % (r[0], r[1], r[2], r[3], str(r[4])[:40]))

        banner("VERDICT (Phase B - due Level-1 leftovers + a new L6 run)")
        if l1_swept:
            print("  SWEEP STILL HAPPENS (fix NOT effective):")
            for r in l1_swept:
                print("    action=%s his_state=%s at=%s exec=%s"
                      % (r[0], r[1], r[2], r[5]))
        else:
            print("  FIXED: no Level-1 action executed in the L6 window.")
            print("  The his window contains ONLY the prerequisite (rule 19, "
                  "by design) and the target (rule 23):")
            for r in his:
                print("    rule=%-4s %-46s st=%s exec=%s"
                      % (r[3], str(r[4])[:46], r[1], r[5]))
            iso_b = [ln for ln in rec.lines[len(rec.lines) // 2:]
                     if "Isolated " in ln]
            print("  'Isolated' lines during/after phase B: %d" % len(iso_b))
            for ln in iso_b:
                print("    %s" % ln)

        after = snapshot(engine, "AFTER")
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
