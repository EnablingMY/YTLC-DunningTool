# -*- coding: utf-8 -*-
r"""
audit_dealjob_runs.py - READ-ONLY audit of DebitActionDealJob / DebitActionJob
runs around a time window, plus deep-dive on specific DEBIT_ACTION_HIS rows.

Used to answer: WHO triggered the deal job at time T (tool API trigger vs
CC.POLL scheduled cron), and WHY did an action end in state X.

Usage:
  python tools\audit_dealjob_runs.py [YYYY-MM-DD HH24:MI] [acct_id]
Default window: today 00:00 .. now (2h after the given time).
Never writes anything - SELECT only.
"""

import os
import sys
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dunning_tool.config_loader import ConfigLoader
from dunning_tool.db_manager import DatabaseManager

LINE = "-" * 78


def fmt(v):
    return "" if v is None else str(v)


def q(db, sql, params=None):
    return db.query_with_columns(sql, params or {})


def dump_scheduler_monitor(db, lo, hi):
    print(LINE)
    print("CC.POLL_SCHEDULER_MONITOR (job runs %s .. %s)" % (lo, hi))
    print(LINE)
    try:
        cols, rows = q(db,
            "SELECT * FROM CC.POLL_SCHEDULER_MONITOR "
            " WHERE CREATED_DATE BETWEEN :lo AND :hi "
            " ORDER BY CREATED_DATE", {"lo": lo, "hi": hi})
    except Exception as exc:
        print("  (query failed: %s)" % exc)
        try:
            cols, rows = q(db,
                "SELECT * FROM CC.POLL_SCHEDULER_MONITOR "
                " WHERE INFO LIKE '%DebitAction%' AND CREATED_DATE >= :lo "
                " ORDER BY CREATED_DATE", {"lo": lo})
        except Exception as exc2:
            print("  (fallback failed too: %s)" % exc2)
            return
    print("  columns: %s" % ", ".join(cols))
    for r in rows:
        print("  " + " | ".join(fmt(v)[:80] for v in r))


def dump_job_details(db, lo, hi):
    print(LINE)
    print("CC.POLL_JOB_DETAILS (Collection jobs %s .. %s)" % (lo, hi))
    print(LINE)
    for table, name_col in (("CC.POLL_JOB_DETAILS", None),):
        try:
            cols, rows = q(db,
                "SELECT JOB_NAME, JOB_GROUP, STATE, START_TIME, END_TIME "
                "  FROM %s WHERE START_TIME BETWEEN :lo AND :hi "
                " ORDER BY START_TIME" % table, {"lo": lo, "hi": hi})
            print("  " + " | ".join(cols))
            for r in rows:
                print("  " + " | ".join(fmt(v) for v in r))
        except Exception as exc:
            print("  (%s: %s)" % (table, str(exc)[:120]))


def dump_deal_his(db, lo, hi):
    print(LINE)
    print("DEBIT_ACTION_HIS rows created %s .. %s (what executed when)" % (lo, hi))
    print(LINE)
    cols, rows = q(db,
        "SELECT dh.DEBIT_ACTION_ID, dh.STATE, dh.STATE_DATE, "
        "       dra.INST_ID, dra.DEBIT_RULE_ID, dr.RULE_NAME "
        "  FROM DEBIT_ACTION_HIS dh "
        "  JOIN DEBIT_ACCT_OVERDUE_RELA_ACTION dra "
        "       ON dra.DEBIT_ACTION_ID = dh.DEBIT_ACTION_ID "
        "  JOIN DEBIT_RULE dr ON dr.DEBIT_RULE_ID = dra.DEBIT_RULE_ID "
        " WHERE dh.STATE_DATE BETWEEN :lo AND :hi "
        " ORDER BY dh.STATE_DATE", {"lo": lo, "hi": hi})
    print("  action     | st | state_date          | inst     | rule | name")
    for r in rows:
        print("  %-11s| %-3s| %-20s| %-9s| %-5s| %s"
              % (fmt(r[0]), fmt(r[1]), fmt(r[2]), fmt(r[3]), fmt(r[4]), r[5]))


def dump_action_detail(db, acct_id):
    """Current pending debit_action rows for the account + his error msgs."""
    print(LINE)
    print("PENDING debit_action for ACCT_ID %s (sched_time <= SYSDATE)" % acct_id)
    print(LINE)
    cols, rows = q(db,
        "SELECT da.DEBIT_ACTION_ID, da.STATE, da.SCHED_TIME, "
        "       dra.INST_ID, dra.DEBIT_RULE_ID, dr.RULE_NAME "
        "  FROM DEBIT_ACTION da "
        "  JOIN DEBIT_ACCT_OVERDUE_RELA_ACTION dra "
        "       ON dra.DEBIT_ACTION_ID = da.DEBIT_ACTION_ID "
        "  JOIN DEBIT_ACCT_OVERDUE_INST di ON di.INST_ID = dra.INST_ID "
        "  JOIN DEBIT_RULE dr ON dr.DEBIT_RULE_ID = dra.DEBIT_RULE_ID "
        " WHERE di.ACCT_ID = :a ORDER BY da.DEBIT_ACTION_ID", {"a": acct_id})
    print("  action     | st | sched_time          | inst     | rule | name")
    for r in rows:
        print("  %-11s| %-3s| %-20s| %-9s| %-5s| %s"
              % (fmt(r[0]), fmt(r[1]), fmt(r[2]), fmt(r[3]), fmt(r[4]), r[5]))
    if not rows:
        print("  (none - queue drained)")

    print(LINE)
    print("DEBIT_ACTION_HIS ERROR_MSG for this account's actions (state X)")
    print(LINE)
    cols, rows = q(db,
        "SELECT dh.DEBIT_ACTION_ID, dh.STATE, dh.STATE_DATE, "
        "       DBMS_LOB.SUBSTR(dh.ERROR_MSG, 500, 1) "
        "  FROM DEBIT_ACTION_HIS dh "
        "  JOIN DEBIT_ACCT_OVERDUE_RELA_ACTION dra "
        "       ON dra.DEBIT_ACTION_ID = dh.DEBIT_ACTION_ID "
        "  JOIN DEBIT_ACCT_OVERDUE_INST di ON di.INST_ID = dra.INST_ID "
        " WHERE di.ACCT_ID = :a AND dh.STATE IN ('X','F','E') "
        " ORDER BY dh.STATE_DATE DESC", {"a": acct_id})
    for r in rows:
        print("  action=%s st=%s at=%s err=%s"
              % (fmt(r[0]), fmt(r[1]), fmt(r[2]), fmt(r[3])[:200]))
    if not rows:
        print("  (none)")

    print(LINE)
    print("TMP_DUNNING content right now")
    print(LINE)
    try:
        cols, rows = q(db, "SELECT * FROM TMP_DUNNING")
        for r in rows:
            print("  " + " | ".join(fmt(v) for v in r))
        if not rows:
            print("  (empty)")
    except Exception as exc:
        print("  (query failed: %s)" % exc)

    print(LINE)
    print("config_item_param DEBIT_DEAL_SEARCH_SQL (the deal job's account set)")
    print(LINE)
    cols, rows = q(db,
        "SELECT CONFIG_ITEM_ID, PARAM_CODE, PARAM_VALUE "
        "  FROM config_item_param WHERE param_code = 'DEBIT_DEAL_SEARCH_SQL'")
    for r in rows:
        print("  item=%s code=%s value=%s" % (fmt(r[0]), fmt(r[1]), fmt(r[2])))


def main():
    around = None
    acct_id = None
    for arg in sys.argv[1:]:
        try:
            around = datetime.strptime(arg, "%Y-%m-%d %H:%M")
            continue
        except ValueError:
            pass
        try:
            acct_id = int(arg)
        except ValueError:
            pass
    if around is None:
        around = datetime.now().replace(hour=0, minute=0, second=0,
                                         microsecond=0)
    lo = around - timedelta(minutes=120)
    hi = around + timedelta(hours=6)

    config = ConfigLoader().load()
    db = DatabaseManager(config["db"])
    db.connect()
    try:
        print("Window: %s .. %s" % (lo, hi))
        dump_deal_his(db, lo, hi)
        dump_scheduler_monitor(db, lo, hi)
        dump_job_details(db, lo, hi)
        if acct_id:
            dump_action_detail(db, acct_id)
    finally:
        db.close()


if __name__ == "__main__":
    main()
