# -*- coding: utf-8 -*-
r"""
check_l1_evidence.py - READ-ONLY: for one account, dump DEBIT_ACTION_HIS rows
+ still-pending debit_action rows (with SCHED_TIME) so we can tell:
  * whether an L1 action got an HIS row at the same second as the L9 run
  * whether that L1 action REALLY executed (EXEC_TIME stamped / bar applied)
    or was just closed out (HIS S without EXEC_TIME)
  * what SCHED_TIME the jobserver assigns to L1 actions at creation

Usage:  python tools\check_l1_evidence.py <acct_nbr>
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dunning_tool.config_loader import ConfigLoader
from dunning_tool.db_manager import DatabaseManager

LINE = "-" * 78


def fmt(v):
    return "" if v is None else str(v)


def main():
    acct_nbr = sys.argv[1]
    config = ConfigLoader().load()
    db = DatabaseManager(config["db"])
    db.connect()
    try:
        row = db.query_one("SELECT acct_id FROM acct WHERE acct_nbr = :n",
                           {"n": acct_nbr})
        acct_id = row[0]
        print("ACCT_NBR %s -> ACCT_ID %s" % (acct_nbr, acct_id))

        print(LINE)
        print("DEBIT_ACTION_HIS (all rows for this account)")
        print(LINE)
        cols, rows = db.query_with_columns(
            "SELECT dh.DEBIT_ACTION_ID, dh.STATE, dh.STATE_DATE, "
            "       dra.INST_ID, dra.DEBIT_RULE_ID, dr.RULE_NAME, "
            "       dra.EXEC_TIME, dra.CREATE_DATE "
            "  FROM DEBIT_ACTION_HIS dh "
            "  JOIN DEBIT_ACCT_OVERDUE_RELA_ACTION dra "
            "       ON dra.DEBIT_ACTION_ID = dh.DEBIT_ACTION_ID "
            "  JOIN DEBIT_RULE dr ON dr.DEBIT_RULE_ID = dra.DEBIT_RULE_ID "
            "  JOIN DEBIT_ACCT_OVERDUE_INST di ON di.INST_ID = dra.INST_ID "
            " WHERE di.ACCT_ID = :a ORDER BY dh.STATE_DATE", {"a": acct_id})
        print("  action     | st | state_date          | inst     | rule | "
              "name                                | rela.EXEC_TIME      | rela.created")
        for r in rows:
            print("  %-11s| %-3s| %-20s| %-9s| %-5s| %-35s| %-20s| %s"
                  % (fmt(r[0]), fmt(r[1]), fmt(r[2]), fmt(r[3]), fmt(r[4]),
                     str(r[5])[:35], fmt(r[6]), fmt(r[7])))
        if not rows:
            print("  (none)")

        print(LINE)
        print("STILL-PENDING debit_action rows (SCHED_TIME visible)")
        print(LINE)
        cols, rows = db.query_with_columns(
            "SELECT da.DEBIT_ACTION_ID, da.STATE, da.SCHED_TIME, "
            "       dra.INST_ID, dra.DEBIT_RULE_ID, dr.RULE_NAME, "
            "       di.STATE AS INST_STATE, di.DUE_DATE "
            "  FROM DEBIT_ACTION da "
            "  JOIN DEBIT_ACCT_OVERDUE_RELA_ACTION dra "
            "       ON dra.DEBIT_ACTION_ID = da.DEBIT_ACTION_ID "
            "  JOIN DEBIT_RULE dr ON dr.DEBIT_RULE_ID = dra.DEBIT_RULE_ID "
            "  JOIN DEBIT_ACCT_OVERDUE_INST di ON di.INST_ID = dra.INST_ID "
            " WHERE di.ACCT_ID = :a ORDER BY da.DEBIT_ACTION_ID", {"a": acct_id})
        print("  action     | st | sched_time          | inst     | rule | "
              "name                                | inst_st | inst_due")
        for r in rows:
            print("  %-11s| %-3s| %-20s| %-9s| %-5s| %-35s| %-8s| %s"
                  % (fmt(r[0]), fmt(r[1]), fmt(r[2]), fmt(r[3]), fmt(r[4]),
                     str(r[5])[:35], fmt(r[6]), fmt(r[7])))
        if not rows:
            print("  (none)")

        print(LINE)
        print("All rela rows of the ACTIVE instance (full rule set + actions)")
        print(LINE)
        cols, rows = db.query_with_columns(
            "SELECT di.INST_ID FROM DEBIT_ACCT_OVERDUE_INST di "
            " WHERE di.ACCT_ID = :a AND di.STATE = 'A'", {"a": acct_id})
        for (inst,) in rows:
            print("  ACTIVE inst %s:" % inst)
            acols, arows = db.query_with_columns(
                "SELECT dr.RULE_NAME, dra.DEBIT_RULE_ID, dra.DEBIT_ACTION_ID, "
                "       dra.EXEC_TIME, dra.CREATE_DATE "
                "  FROM DEBIT_ACCT_OVERDUE_RELA_ACTION dra "
                "  JOIN DEBIT_RULE dr ON dr.DEBIT_RULE_ID = dra.DEBIT_RULE_ID "
                " WHERE dra.INST_ID = :i ORDER BY dra.DEBIT_RULE_ID",
                {"i": inst})
            for r in arows:
                print("    rule=%-5s %-46s action=%-10s exec=%-20s created=%s"
                      % (fmt(r[1]), str(r[0])[:46], fmt(r[2]), fmt(r[3]),
                         fmt(r[4])))

        print(LINE)
        print("SYSDATE now: %s" % db.query_one("SELECT SYSDATE FROM DUAL")[0])
    finally:
        db.close()


if __name__ == "__main__":
    main()
