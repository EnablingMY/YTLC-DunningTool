# -*- coding: utf-8 -*-
r"""
test_level9_side_effects.py - LIVE test: does a Level-9 run also execute
Level-1 (or other ancestor) actions?

Drives the REAL DunningEngine (same code path as the GUI) headlessly:
    python tools\test_level9_side_effects.py <acct_nbr> [--level N] [--dry]

Flow per run:
  1. snapshot the account's dunning state (read-only) BEFORE
  2. get_account -> run_initial_setup -> run_simulation(Level N)
  3. snapshot AFTER, diff, and print what actually executed
     (instance generation times, action creation, EXEC_TIME, his state)

All output also goes to debug_probes\_level9_<acct>_<ts>.log for reports.
"""

import os
import sys
import time
import traceback
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dunning_tool.config_loader import ConfigLoader
from dunning_tool.engine import DunningEngine


def banner(title):
    line = "=" * 74
    print("\n%s\n%s\n%s" % (line, title, line))


class Tee:
    def __init__(self, path):
        self.f = open(path, "w", encoding="utf-8")

    def write(self, s):
        sys.__stdout__.write(s)
        self.f.write(s)

    def flush(self):
        sys.__stdout__.flush()
        self.f.flush()


def snapshot(engine, tag):
    """Read-only account state: instances + actions + exec times."""
    print("\n--- SNAPSHOT %s (%s) ---" % (tag, datetime.now()))
    rows = engine.db.query_with_columns(
        "SELECT INST_ID, STATE, DUE_DATE, CREATE_DATE "
        "  FROM DEBIT_ACCT_OVERDUE_INST WHERE ACCT_ID = :a "
        " ORDER BY CREATE_DATE DESC", {"a": engine.user_acct})
    insts = []
    for r in rows[1]:
        print("  inst=%s state=%s due=%s created=%s" % tuple(r))
        insts.append(r[0])
    acts = []
    for inst in insts:
        arows = engine.db.query_with_columns(
            "SELECT dra.DEBIT_RULE_ID, dr.RULE_NAME, dra.DEBIT_ACTION_ID, "
            "       dra.EXEC_TIME, dra.CREATE_DATE "
            "  FROM DEBIT_ACCT_OVERDUE_RELA_ACTION dra "
            "  JOIN DEBIT_RULE dr ON dr.DEBIT_RULE_ID = dra.DEBIT_RULE_ID "
            " WHERE dra.INST_ID = :i ORDER BY dra.CREATE_DATE", {"i": inst})
        for r in arows[1]:
            if r[2] is not None or r[3] is not None:   # has action or executed
                print("    rule=%-4s %-46s action=%-10s exec=%s created=%s"
                      % (r[0], r[1], r[2], r[3], r[4]))
                acts.append((inst,) + tuple(r))
    return set(acts)


def main():
    acct = None
    level_seq = 9
    dry = False
    args = sys.argv[1:]
    i = 0
    while i < len(args):
        if args[i] == "--level":
            level_seq = int(args[i + 1]); i += 2
        elif args[i] == "--dry":
            dry = True; i += 1
        else:
            acct = args[i]; i += 1
    if acct is None:
        print(__doc__)
        sys.exit(2)

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_path = os.path.join("debug_probes", "_level9_%s_%s.log" % (acct, stamp))
    sys.stdout = Tee(log_path)
    print("LIVE Level-9 side-effect test  acct=%s level=%s dry=%s"
          % (acct, level_seq, dry))
    print("Log file: %s" % log_path)

    config = ConfigLoader().load()
    engine = DunningEngine(config, print, lambda t, **kw: t.format(**kw) if kw else t)
    engine.start()
    try:
        engine.get_account(acct)
        before = snapshot(engine, "BEFORE")

        if dry:
            print("\n[dry] stopping before any mutation")
            return

        banner("INITIAL SETUP")
        engine.run_initial_setup()

        levels = engine.levels()
        target = None
        for lv in levels:
            if lv.seq == level_seq:
                target = lv
        if target is None:
            print("Level %s not found; available: %s"
                  % (level_seq, [(lv.seq, lv.rule_id, lv.name) for lv in levels]))
            return

        banner("SIMULATION Level %s (rule %s %s)" % (target.seq, target.rule_id, target.name))
        result = engine.run_simulation(target)
        print("RESULT: %s" % result)

        after = snapshot(engine, "AFTER")
        new = after - before
        banner("DIFF: rows executed/created during this run")
        for r in sorted(new, key=lambda x: (str(x[4] or ""), str(x[1]))):
            print("  inst=%s rule=%-4s %-46s action=%-10s exec=%-19s created=%s"
                  % (r[0], r[1], r[2], r[3], r[4], r[5]))
        if not new:
            print("  (nothing new executed)")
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
