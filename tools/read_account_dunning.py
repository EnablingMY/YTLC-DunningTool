# -*- coding: utf-8 -*-
r"""
read_account_dunning.py - READ-ONLY dunning audit for one ACCT_NBR.

Answers: for ACCT_NBR=X, what instances / rule-actions exist, and what does
the tool's level chain look like (parent links)?  Used to investigate the
"Level 9 run also executed Level 1" report for 300409151.

Usage:  python tools\read_account_dunning.py 300409151 [acct_nbr ...]
Never writes anything - SELECT only.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dunning_tool.config_loader import ConfigLoader
from dunning_tool.db_manager import DatabaseManager

LINE = "-" * 78


def fmt(v):
    return "" if v is None else str(v)


def dump_rule_chain(db):
    """The full level tree per group (parent links + offsets)."""
    print(LINE)
    print("RULE CHAIN (DEBIT_RULE, groups 4/5/14, STATE='A')")
    print(LINE)
    rows = db.query_all(
        "SELECT DEBIT_RULE_ID, DEBIT_RULE_GROUP_ID, PARENT_RULE_ID, "
        "       RULE_NAME, OWE_DAYS, NODE_TYPE "
        "  FROM DEBIT_RULE "
        " WHERE DEBIT_RULE_GROUP_ID IN (4,5,14) AND STATE='A' "
        " ORDER BY DEBIT_RULE_GROUP_ID, DEBIT_RULE_ID")
    for gid in (4, 5, 14):
        grp = [r for r in rows if r[1] == gid]
        if not grp:
            continue
        print("\n[Group %s]" % gid)
        for rid, g, parent, name, owe, node in grp:
            print("  rule %-4s parent=%-5s owe=%-5s node=%s  %s"
                  % (rid, fmt(parent), fmt(owe), fmt(node), name))


def dump_account(db, acct_nbr):
    acct_row = db.query_one(
        "SELECT acct_id, acct_nbr FROM acct WHERE acct_nbr = :n",
        {"n": acct_nbr})
    if not acct_row:
        print("ACCT_NBR %s: not found" % acct_nbr)
        return
    acct_id = acct_row[0]
    group_id, attr_value, cust_code = db.resolve_rule_group(acct_id)
    print(LINE)
    print("ACCOUNT %s -> ACCT_ID %s" % (acct_nbr, acct_id))
    print("  cust_type=%s attr=%s -> rule group %s"
          % (fmt(cust_code), fmt(attr_value), group_id))

    print(LINE)
    print("OVERDUE INSTANCES (all, newest first)")
    print(LINE)
    cols, rows = db.query_with_columns(
        "SELECT INST_ID, STATE, DUE_DATE, CREATE_DATE, STATE_DATE "
        "  FROM DEBIT_ACCT_OVERDUE_INST "
        " WHERE ACCT_ID = :a ORDER BY CREATE_DATE DESC",
        {"a": acct_id})
    print("  " + " | ".join(cols))
    if not rows:
        print("  (none)")
    for r in rows:
        print("  " + " | ".join(fmt(v) for v in r))

    print(LINE)
    print("RULE ACTIONS per instance (joined DEBIT_RULE for names)")
    print(LINE)
    for inst in rows:
        inst_id = inst[0]
        acols, arows = db.query_with_columns(
            "SELECT dr.RULE_NAME, dra.DEBIT_RULE_ID, dra.DEBIT_ACTION_ID, "
            "       dra.EXEC_TIME, dra.CREATE_DATE "
            "  FROM DEBIT_ACCT_OVERDUE_RELA_ACTION dra "
        "  JOIN DEBIT_RULE dr ON dr.DEBIT_RULE_ID = dra.DEBIT_RULE_ID "
        " WHERE dra.INST_ID = :i ORDER BY dra.CREATE_DATE",
            {"i": inst_id})
        print("\n  INST_ID %s (STATE=%s, DUE_DATE=%s):"
              % (inst_id, fmt(inst[1]), fmt(inst[2])))
        if not arows:
            print("    (no rule actions)")
        for r in arows:
            print("    %-46s rule=%-5s action=%-10s exec=%-19s created=%s"
                  % (r[0], r[1], r[2], fmt(r[3]), fmt(r[4])))

    print(LINE)
    print("DEBIT_ACTION / DEBIT_ACTION_HIS (per account, via instance)")
    print(LINE)
    acols, arows = db.query_with_columns(
        "SELECT dra.INST_ID, dra.DEBIT_RULE_ID, dr.RULE_NAME, "
        "       da.DEBIT_ACTION_ID, da.STATE, da.SCHED_TIME, "
        "       dh.STATE, dh.STATE_DATE, dra.EXEC_TIME "
        "  FROM DEBIT_ACCT_OVERDUE_RELA_ACTION dra "
        "  JOIN DEBIT_ACCT_OVERDUE_INST di ON di.INST_ID = dra.INST_ID "
        "  JOIN DEBIT_RULE dr ON dr.DEBIT_RULE_ID = dra.DEBIT_RULE_ID "
        "  LEFT JOIN DEBIT_ACTION da ON da.DEBIT_ACTION_ID = dra.DEBIT_ACTION_ID "
        "  LEFT JOIN DEBIT_ACTION_HIS dh ON dh.DEBIT_ACTION_ID = dra.DEBIT_ACTION_ID "
        " WHERE di.ACCT_ID = :a "
        " ORDER BY dra.DEBIT_ACTION_ID, dh.STATE_DATE",
        {"a": acct_id})
    print("  inst  | rule  | name                                   | action     | st | sched_time          | his_st | his_date            | exec_time")
    if not arows:
        print("  (none)")
    for r in arows:
        print("  %-6s| %-6s| %-39s| %-11s| %-3s| %-20s| %-7s| %-20s| %s"
              % (fmt(r[0]), fmt(r[1]), r[2][:39], fmt(r[3]), fmt(r[4]),
                 fmt(r[5]), fmt(r[6]), fmt(r[7]), fmt(r[8])))


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(2)
    config = ConfigLoader().load()
    db = DatabaseManager(config["db"])
    db.connect()
    try:
        dump_rule_chain(db)
        for nbr in sys.argv[1:]:
            dump_account(db, nbr)
    finally:
        db.close()


if __name__ == "__main__":
    main()
