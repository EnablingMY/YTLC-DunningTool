# Dunning Handover — Advanced Edition (English)

> Audience: developers who finished the **Beginner edition** (`EN-01-Beginner-Dunning-Handover.md`) and now need to work *inside* the engine: read the judgement SQL of every flow, understand exactly how each level is triggered, and troubleshoot incidents.
> Sources: `01-Collection模块业务流程与SQL逻辑.md`, `02-配置管理与变更操作说明.md`, `03-日常运维手册.md`, `06-自动化脚本与工具清单.md`, and the `DEBIT_RULE.csv` / `DEBIT_RULE_ACTION.csv` exports in the repo root.
> All SQL below runs as user `cc` on the billing core DB. `:ACCT_ID` is the bind variable the rule engine uses — replace it with a real account id when you run it manually.

---

## 0. How the engine actually evaluates a rule

Before the SQL, the mechanics — these apply to **every** flow and explain half of all "weird" results:

1. **Scan → schedule → execute.** `DebitActionJob` (03:00) runs the rule trees. A matching rule whose actions carry a `SCHED_TIME` does **not** act; it inserts a `DEBIT_ACTION` row. `DebitActionDealJob` (04/05/06) later executes `DEBIT_ACTION` rows with `STATE='A'` and `SCHED_TIME < scan time`.
2. **Data-forward propagation.** Any value assigned in an earlier rule (`due_date`, `diff_days`, `overdue_charge`, `sched_time`, `unpaid_amount`, …) stays in scope for every later rule **as long as the earlier rule did not execute an action**. That is why Level 6/7/9 re-run the termination-date SQL: an account can jump straight into a late level (e.g. after a long outage), and if the upstream nodes never ran, the propagated value would be empty.
3. **Instance data overrides computed data.** Once `DEBIT_ACCT_OVERDUE_INST.STATE='A'` exists for the account, its `DUE_DATE` is authoritative — the `COALESCE(D.DUE_DATE, <computed>)` pattern you will see in the level SQLs.
4. **Continue On Error.** Per action, `Y` = a failing action does not block the remaining actions of the same rule; `N` (default) = it does.
5. **Flow priority.** Reactivation (group 2) is a *full-chain* match — while an account fully matches Reactivation (still in debt), no other flow matches. The nightly flows fall through in order: MASS (4) → Enterprise (5) → 1BN (6). Auto-Dialer (11) and Notification After Bill (12) are separate jobs.
6. **Config source of accounts.** `DebitActionJob`'s account range comes from `CONFIG_ITEM_PARAM` `DEBIT_DEAL_SEARCH_SQL` (CONFIG_ITEM_ID 46/234); for `BILL_NOTIFY=Y` runs, `BILL_NOTIFY_SEARCH_SQL` wins; if neither exists, *all* postpaid accounts are scanned. **The Dunning Simulation Tool rewrites this config to `SELECT ACCT_ID FROM TMP_DUNNING` and does not restore it** — check it before/after any tool session in a shared environment.
7. **Manual-action-tagged nodes.** The MASS tree contains legacy `Manual Action(Tagged)` nodes (rule ids 15/82/86/87/88, action type 26) left over from an abandoned statistics requirement. They are harmless in production — **do not modify or delete them.**

---

## 1. MASS MARKET V2 (Rule Group 4)

Individual postpaid customers. Nightly scan by `DebitActionJob` (`DEBIT_GROUP_TYPE=B|SP_ID=101`).

### 1.1 Root filter — "is this a MASS account?" (rule 13)

```sql
SELECT ACCT_ID MASS_V2_ACCT_ID
  FROM ACCT A, CUST E
 WHERE A.POSTPAID = 'Y'
   AND A.CUST_ID = E.CUST_ID
   AND E.CUST_TYPE = 'A'
   AND EXISTS (SELECT 1 FROM ACCT_ATTR_VALUE B
               WHERE A.ACCT_ID = B.ACCT_ID
                 AND B.ATTR_VALUE IN ('FIZ_CONSUMER','HOME_USERS','NON_VIP_CUSTOMER','TESTLINE'))
   AND EXISTS (SELECT 1 FROM ACCT_ITEM C
               WHERE C.ACCT_ID = A.ACCT_ID AND C.STATE = 'C')
   AND NOT EXISTS (SELECT 1 FROM POST_AUTO_PAY_SIGN D
                   WHERE D.ACCT_ID = A.ACCT_ID
                     AND D.STATE = 'A' AND NVL(D.ERROR_TIMES,0) = 0)
   AND A.ACCT_ID = :ACCT_ID
```

Gate conditions (all must hold):

| Condition | Failure symptom when false |
|---|---|
| `POSTPAID='Y'` | prepaid accounts are never dunned |
| `CUST_TYPE='A'` (individual) | account will fall to Enterprise/1BN instead |
| one of the 4 segment attributes | most common "why isn't this account scanned" cause |
| `ACCT_ITEM.STATE='C'` exists | no open items → nothing to collect |
| no `POST_AUTO_PAY_SIGN` with `STATE='A'` and `ERROR_TIMES=0` | auto-debit accounts are skipped |

> When an account "should be dunned but isn't", run this SQL first; it fails fast and isolates 90% of entry problems.

### 1.2 Is Debit (rule 53) — the data-assembly node

6 SQLs whose outputs become the comparison variables for all level nodes:

| # | Output | Used by |
|---|--------|---------|
| 1 | account/customer names etc. | notification templates |
| 2 | master subscriber or last-opened non-terminated subscriber | notification templates |
| 3 | incl. `unpaid_amount` | **Level 0** message body |
| 4 | **`due_date` and `diff_days`** — if an active instance exists, the instance's `DUE_DATE` wins | every level's condition |
| 5 | **`overdue_charge`** (minor units) | the key "is it really debt" standard |
| 6 | `due_amount` | notification templates |

### 1.3 Level 0 — before 5 days (rule 14): generate SCHED_TIME

```sql
SELECT TO_CHAR(SYSDATE + INTERVAL '30' MINUTE, 'YYYY-MM-DD HH24:MI:SS') SCHED_TIME FROM DUAL
```

Not a judgement — a *ticket printer*. Any value > now works; it is the earliest execution time written into `DEBIT_ACTION`. The value propagates forward, so every later matching level in the same run queues its action with the same sched time (~30 min later).

**Actions (rule 14):** Payment Reminder SMS + email. Level 1 adds PUSH; each level's templates are listed in §1.5.

### 1.4 Level 6 / 7 / 9 — TERMINATION_DATE calculation (shared SQL, rules 23/25/27)

```sql
SELECT TO_CHAR(TRUNC(COALESCE(D.DUE_DATE,
                              ADD_MONTHS(MIN(AD.DUE_DATE), NVL(MAX(C.ATTR_VALUE),1) - 1)) + 105),
               'DD-Mon-YY','NLS_DATE_LANGUAGE=ENGLISH') AS TERMINATION_DATE
  FROM (SELECT ACCT_ID,
               MIN(DEBT_DATE) KEEP (DENSE_RANK FIRST ORDER BY
                    CASE WHEN RUNNING_TOTAL > 10000 THEN 1 ELSE 2 END, DEBT_DATE) AS DUE_DATE
          FROM (SELECT B.ACCT_ID, BC.DEBT_DATE,
                       SUM(NVL(B.DUE,0)+NVL(B.SETT_CHARGE,0)+NVL(B.ADJUST_CHARGE,0)+NVL(B.WRITEOFF_CHARGE,0))
                       OVER (PARTITION BY B.ACCT_ID ORDER BY BC.DEBT_DATE
                             ROWS UNBOUNDED PRECEDING) AS RUNNING_TOTAL
                  FROM BILL B JOIN BILLING_CYCLE BC ON B.BILLING_CYCLE_ID = BC.BILLING_CYCLE_ID
                 WHERE BC.STATE = 'C' AND B.ACCT_ID = :ACCT_ID)
         WHERE RUNNING_TOTAL > 10000
         GROUP BY ACCT_ID) AD
  LEFT JOIN (SELECT C.ACCT_ID, C.ATTR_VALUE FROM ACCT_ATTR_VALUE C
             JOIN ATTR D_ATTR ON C.ATTR_ID = D_ATTR.ATTR_ID
              WHERE D_ATTR.ATTR_CODE = 'POST_PAYMENT_MONTHS') C ON AD.ACCT_ID = C.ACCT_ID
  LEFT JOIN DEBIT_ACCT_OVERDUE_INST D ON AD.ACCT_ID = D.ACCT_ID AND D.STATE = 'A'
 GROUP BY AD.ACCT_ID, D.DUE_DATE, AD.DUE_DATE
```

Read it inside-out:

1. Inner block: for every closed cycle bill, a **running total** of overdue amount ordered by `DEBT_DATE`.
2. `RUNNING_TOTAL > 10000` keeps only cycles where the debt crossed the threshold; `KEEP (DENSE_RANK FIRST …)` picks the `DEBT_DATE` of the *first* such cycle — that is the baseline due date. (This is the same 10000-minor-unit threshold as "Is In Debt".)
3. `POST_PAYMENT_MONTHS` (account attribute, default 1) shifts the date forward `n−1` months — payment term length.
4. `COALESCE(D.DUE_DATE, …)`: active instance date overrides everything.
5. **+ 105 days = TERMINATION_DATE**, printed in `DD-Mon-YY` for the notification templates.

Why three nodes share it: propagation only works if the earlier rules actually ran; accounts that enter the tree late (e.g. tool simulations at Level 9, or long outages) would otherwise see an empty `termination_date` in their notifications.

### 1.5 The MASS ladder with actions

| Level (rule id) | Condition essence | Actions fired (from `DEBIT_RULE_ACTION`) |
|---|---|---|
| L0 −5d (14) | `diff_days >= -5` | SMS/email POST_REMINDER |
| L1 +1d (15) | barred day | EMAIL/SMS/PUSH POST_BARRED (SI level) + One-Way Block of SIs |
| L2 +10d (17) | | EMAIL/SMS POST_BARRED_36 + PUSH POST_BARRED_002 |
| L3 +20d (18) | | EMAIL/SMS POST_BARRED_50 + PUSH POST_BARRED_003 + SKG notifications (134/135/136) |
| L4 +30d (19) | | **Two-Way Block** + SMS/EMAIL POST_SUSPENSION + PUSH SUSPEN_001 + **Add IMEI Blacklist** + INFINITEPLUS variants (20/22/38 for device-bundle) |
| L5 +40d (21) | | EMAIL/SMS PRE_CTOS_BL + PUSH POST_CTOS_002 |
| L6 +45d (23) | | **Add CTOS Blacklist** (116) + Add CTOS Trade Blacklist (118 on rule 24) + POST_CTOS_BL templates |
| L7 +60d (25) | | POST_REMINDER_90 templates + PUSH PAYREMINDER_001 (uses §1.4 SQL) |
| L8 +95d (26) | | FINAL_REMINDER templates + PUSH PAYREMINDER_002 |
| L9 +105d (27) | | **Terminate Account** (type 6) + SMS/EMAIL POST_TERMINATED (uses §1.4 SQL) |
| Post-term +140d (28) | | PRE_CTOS_BL templates + PUSH POST_CTOS_002 |

### 1.6 Post Termination Notification 1–140 days (rule 28)

```sql
SELECT ACC_NBR MSISDN
  FROM (SELECT A.ACC_NBR, ROW_NUMBER() OVER(ORDER BY A.SUBS_ID DESC) AS RN
          FROM SUBS A JOIN PROD B ON A.SUBS_ID = B.PROD_ID
         WHERE A.ACCT_ID = :ACCT_ID AND B.PROD_STATE = 'B')
 WHERE RN = 1
```

Picks the most-recently-opened already-terminated (`PROD_STATE='B'`) number of the account, for the post-termination CTOS notice.

---

## 2. Reactivation (Rule Group 2) — the undo chain

Triggered **immediately** by recharge / payment / adjustment (event-driven, not the nightly job). Full-chain matcher: while every node below matches, the account stays inside Reactivation and the other flows won't take it.

### 2.1 Is In Debt (rule 5)

```sql
SELECT TO_CHAR(TO_NUMBER(SUM(NVL(A.SETT_CHARGE,0)+NVL(A.DUE,0)+NVL(A.ADJUST_CHARGE,0)+NVL(A.WRITEOFF_CHARGE,0))/10000),
               'FM9999999999990D00') V_OVERDUE_AMOUNT,
       SUM(NVL(A.SETT_CHARGE,0)+NVL(A.DUE,0)+NVL(A.ADJUST_CHARGE,0)+NVL(A.WRITEOFF_CHARGE,0)) V_OVERDUE_CHARGE
  FROM BILL A, BILLING_CYCLE B
 WHERE A.ACCT_ID = :ACCT_ID
   AND A.BILLING_CYCLE_ID = B.BILLING_CYCLE_ID
   AND B.STATE = 'C'
   AND TRUNC(B.DEBT_DATE) <
       ADD_MONTHS(TRUNC(SYSDATE),
                  -1*(SELECT NVL(MAX(C.ATTR_VALUE),1)-1 FROM ACCT_ATTR_VALUE C
                      JOIN ATTR D ON C.ATTR_ID = D.ATTR_ID
                      WHERE C.ACCT_ID = :ACCT_ID AND D.ATTR_CODE = 'POST_PAYMENT_MONTHS'))
```

Reads: sum overdue across **closed cycles whose DEBT_DATE is older than the payment term**. **Still in debt = `V_OVERDUE_CHARGE > 10000`.** No action — it is the guard: while true, the account stays in Reactivation (i.e. still dunned) and none of the exit actions run.

Troubleshooting: any "paid but not un-barred / still on IMEI or CTOS blacklist / add-on not restored" ticket starts by running this SQL with the account id. If it still returns > 10000, the payment simply hasn't reduced the qualifying bills — check which bills the payment settled.

### 2.2 OWB Reactivation — one-way restore (rule 6)

```sql
SELECT COUNT(1) D_SUBS_CNT FROM SUBS A, PROD B
 WHERE A.SUBS_ID = B.PROD_ID
   AND B.PROD_STATE = 'D'
   AND A.ACCT_ID = :ACCT_ID
   AND SUBSTR(B.BLOCK_REASON, 3, 1) = '1'
```

`PROD_STATE='D'` (one-way barred) **and** 3rd char of `BLOCK_REASON` = '1' (barred for debt). Match → action 14 "One-Way Reactivation".

### 2.3 TWO Reactivation — two-way restore (rule 43)

```sql
SELECT COUNT(1) D_SUBS_CNT FROM SUBS A, PROD B
 WHERE A.SUBS_ID = B.PROD_ID AND B.PROD_STATE = 'E' AND A.ACCT_ID = :ACCT_ID
```

**Known gap:** this checks only `PROD_STATE='E'`, *not* the block reason. A two-way bar issued for a non-debt reason would also be "restored" here (or fail to restore in mixed cases). It doesn't block the chain — later actions (IMEI/CTOS removal) still run.

### 2.4 Subscriber Teacher Addon for payment (rule 89)

```sql
SELECT ACCT_ID BN_ACCT_ID FROM ACCT A
 WHERE A.ACCT_ID = :ACCT_ID AND A.POSTPAID = 'Y'
   AND EXISTS (SELECT 1 FROM ACCT_ATTR_VALUE B
               WHERE A.ACCT_ID = B.ACCT_ID AND B.ATTR_VALUE IN ('MOE_BNTEACHER'))
```

Teacher account → re-subscribe the Teacher add-on (action 21).

### 2.5 IMEI UnBlocking -N (rule 45)

No SQL, no condition: if the earlier nodes didn't take the account out, the removal actions simply fire — each with its own guard, each failing independently without hurting the others (`CONTINUE_ON_ERROR='Y'`): Rmv IMEI Blacklist (23) / Remove CTOS Blacklist (117) / Remove CTOS Trade Blacklist (119).

---

## 3. ENTERPRISE (Rule Group 5) and 1BN (Rule Group 6)

### 3.1 Enterprise root filter (rule 30)

Same skeleton as MASS with: `CUST_TYPE='C'`, attributes `NON_VIP_ENT / TESTLINE / SMI_SME`. Falls through only when MASS didn't match. Timeline: L0 −25d (reminder), L1 +1d (**One-Way Block of SIs**, rule 32), L2 +20d notify, L3 +30d **Two-Way Block** (rule 35), L4 +80d pre-termination, L5 +105d **Terminate Enterprise SIs** (rule 40).

Two SQLs worth knowing:

**L0 −25d SCHED_TIME (rule 31)** — identical ticket printer:

```sql
SELECT TO_CHAR(SYSDATE + INTERVAL '30' MINUTE, 'YYYY-MM-DD HH24:MI:SS') SCHED_TIME FROM DUAL
```

**L1 +1d current-cycle re-query (rule 32)** — refreshes `due_amount` from the newest closed cycle, because earlier nodes' values were computed for the previous cycle:

```sql
SELECT TO_CHAR(TO_NUMBER((NVL(SETT_CHARGE,0)+NVL(DUE,0)+NVL(ADJUST_CHARGE,0)+NVL(WRITEOFF_CHARGE,0))/10000),
               'FM9999999999990D00') AS DUE_AMOUNT
  FROM (SELECT A.DUE, A.SETT_CHARGE, A.ADJUST_CHARGE, A.WRITEOFF_CHARGE
          FROM BILL A, BILLING_CYCLE B
         WHERE A.ACCT_ID = :ACCT_ID
           AND A.BILLING_CYCLE_ID = B.BILLING_CYCLE_ID
           AND B.STATE = 'C' AND TRUNC(B.CYCLE_END_DATE) < TRUNC(SYSDATE)
         ORDER BY B.BILLING_CYCLE_ID DESC)
 WHERE ROWNUM = 1
```

### 3.2 1BN root filter (rule 41)

MASS/Enterprise both missed **and**: `POSTPAID='Y'` + `MOE_BNTEACHER` attribute + open `ACCT_ITEM` + no auto-pay sign + **an active 1BN price-plan subscription**:

```sql
… AND EXISTS (SELECT 1 FROM SUBS_UPP_INST E, SUBS F, OFFER G
              WHERE E.SUBS_ID = F.SUBS_ID AND F.ACCT_ID = A.ACCT_ID
                AND E.PRICE_PLAN_ID = G.OFFER_ID AND E.STATE='A'
                AND G.OFFER_CODE IN ('PRD03145','PRD05578')
                AND (E.EXP_DATE IS NULL OR E.EXP_DATE > SYSDATE))
```

Level 1 −1BN (rule 42) has **no SQL**; on match it removes the Teacher add-ons (action 22), sends SMS/EMAIL_1BN_ADDON_REMOVAL, closes the dunning process and exits the instance (actions 25/24).

---

## 4. Auto-Dialer (Rule Group 11) — job `DebitActionJobAutoDialer` 08:00

### 4.1 auto-dialer grade (rule 83) — eligibility

```sql
SELECT ACCT_ID AD_ACCT_ID
  FROM ACCT A, CUST E
 WHERE A.POSTPAID='Y' AND A.CUST_ID = E.CUST_ID AND E.CUST_TYPE='A'
   AND EXISTS (SELECT 1 FROM ACCT_ATTR_VALUE B WHERE A.ACCT_ID = B.ACCT_ID
               AND B.ATTR_VALUE IN ('FIZ_CONSUMER','HOME_USERS','NON_VIP_CUSTOMER','TESTLINE','MOE_BNTEACHER'))
   AND EXISTS (SELECT 1 FROM SUBS C, PROD D
               WHERE A.ACCT_ID = C.ACCT_ID AND C.SUBS_ID = D.PROD_ID
                 AND D.PROD_STATE='E' AND D.BLOCK_REASON='00200000000000')
   AND A.ACCT_ID = :ACCT_ID
```

Eligible = individual + segment + **debt two-way bar exactly** (`PROD_STATE='E'` and `BLOCK_REASON='00200000000000'`). Anything else (e.g. barred for fraud) is not dialer material.

### 4.2 auto-dialer (rule 84) — side effects

Runs the due-date/diff-days and overdue-charge SQLs, then: writes a **`tbyccollection2`** row for the outbound-call system, action 120 "Synchronize Auto-Dialer", and **flips the dunning instance to `STATE='C'`** (the account leaves the dunning flows — it's now the dialer's problem).

The `ytlc-devops.jar` on `10.25.178.66` picks `tbyccollection2` up and syncs to the dialer's SQL Server.

---

## 5. Notification After Bill (Rule Group 12) — manual job per bill run

`DebitActionJobNotificationAfterBill`, params `DEBIT_RULE_GROUP_ID=12|SP_ID=101|BILL_NOTIFY=Y`. Account set from `BILL_NOTIFY_SEARCH_SQL` first, else `DEBIT_DEAL_SEARCH_SQL`, else all postpaid. Single rule (85):

```sql
SELECT B.ACCT_ID AS AD_ACCT_ID,
       TO_CHAR(TO_NUMBER((NVL(B.SETT_CHARGE,0)+NVL(B.DUE,0)+NVL(B.ADJUST_CHARGE,0)+NVL(B.WRITEOFF_CHARGE,0))/10000),
               'FM9999999999990D00') AS DUE_AMOUNT,
       TO_CHAR(TRUNC(ADD_MONTHS(C.DEBT_DATE, NVL(F.ATTR_VALUE,1)-1)),'DD-Mon-YY','NLS_DATE_LANGUAGE=ENGLISH') AS DUE_DATE,
       A.ACCT_NBR AS ACCOUNT_NO
  FROM BILL B
  JOIN BILLING_CYCLE C ON B.BILLING_CYCLE_ID = C.BILLING_CYCLE_ID
  JOIN ACCT A ON B.ACCT_ID = A.ACCT_ID
  LEFT JOIN (SELECT D.ACCT_ID, D.ATTR_VALUE FROM ACCT_ATTR_VALUE D
             JOIN ATTR E ON D.ATTR_ID = E.ATTR_ID
              WHERE E.ATTR_CODE='POST_PAYMENT_MONTHS') F ON B.ACCT_ID = F.ACCT_ID
 WHERE C.STATE='C' AND B.ACCT_ID = :ACCT_ID
   AND TRUNC(C.INVOICE_DATE) = TRUNC(SYSDATE) - 1
 ORDER BY C.DEBT_DATE DESC FETCH FIRST 1 ROW ONLY
```

Gate: **`INVOICE_DATE = yesterday** (billed yesterday). Output feeds template `BILL_SMS_NOTIFY`: amount, due date (DEBT_DATE + term − 1 months), account number.

> If "bill SMS didn't send": first check this gate — `INVOICE_DATE` must be exactly yesterday. If the job ran two days after the bill run, nobody matches.

---

## 6. Triggering the flows manually (test or incident recovery)

Same HTTP API the tool uses (job server `…:7000/jobservermgr/api/triggerJob`):

```bash
# nightly scanner equivalent
curl -X POST "http://10.26.128.43:7000/jobservermgr/api/triggerJob?jobName=DebitActionJob&jobGroup=Collection&params=DEBIT_GROUP_TYPE=B|SP_ID=101"
# action executor
curl -X POST "http://10.26.128.43:7000/jobservermgr/api/triggerJob?jobName=DebitActionDealJob&jobGroup=Collection&params=DEBIT_ACTION_DEAL,SP_ID=101"
# Auto-Dialer scan
curl -X POST "http://10.26.128.43:7000/jobservermgr/api/triggerJob?jobName=DebitActionJobAutoDialer&jobGroup=Collection&params=DEBIT_RULE_GROUP_ID=11|SP_ID=101"
# after-bill notification
curl -X POST "http://10.26.128.43:7000/jobservermgr/api/triggerJob?jobName=DebitActionJobNotificationAfterBill&jobGroup=Collection&params=DEBIT_RULE_GROUP_ID=12|SP_ID=101|BILL_NOTIFY=Y"
```

Params separator: **`|`** for `DebitActionJob`-family, **`,`` for `DebitActionDealJob` — historical, keep it exactly as is. jobserver ops via SSH `10.26.128.43`: `cd /job/cvbsjob/r13; ./bosstool stop|start jobserver; ps -ef | grep -w 'Dz_app=jobserver'`.

---

## 7. Troubleshooting playbook

### 7.1 "Account should be dunned but nothing happened"

Order of checks (cheapest first):

1. **Root filter** (§1.1 SQL with the acct id): POSTPAID / CUST_TYPE / attribute / `ACCT_ITEM.STATE='C'` / no live auto-pay sign. Most failures end here.
2. **Debt threshold**: `overdue_charge > 10000` across closed cycles (§2.1 SQL). Amount ≤ 10000 → deliberately not debt.
3. **Instance state**: `SELECT INST_ID, STATE, DUE_DATE, CREATED_DATE FROM DEBIT_ACCT_OVERDUE_INST WHERE ACCT_ID = :id ORDER BY CREATED_DATE DESC` — `STATE='C'` means the flow considers it closed (check who closed it: Auto-Dialer also closes instances, §4.2).
4. **Config scope**: `DEBIT_DEAL_SEARCH_SQL` (CONFIG_ITEM_ID 46/234) — leftover `TMP_DUNNING` from a simulation session means the nightly job only scans the temp table. Restore original.
5. **Job ran?** Scheduler logs for `DebitActionJob` 03:00.
6. **Action queued but not executed?** §7.2.

### 7.2 "Action exists in DEBIT_ACTION but never executes"

```sql
SELECT COUNT(*) FROM DEBIT_ACTION WHERE STATE='A' AND SCHED_TIME < SYSDATE;  -- backlog
SELECT D.DEBIT_ACTION_ID, D.STATE, D.SCHED_TIME, I.ACCT_ID
  FROM DEBIT_ACTION D
  JOIN DEBIT_ACCT_OVERDUE_RELA_ACTION R ON D.DEBIT_ACTION_ID = R.DEBIT_ACTION_ID
  JOIN DEBIT_ACCT_OVERDUE_INST I ON R.INST_ID = I.INST_ID
 WHERE D.STATE='A' AND D.SCHED_TIME < SYSDATE
 ORDER BY D.SCHED_TIME FETCH FIRST 100 ROWS ONLY;
```

Backlog → **known issue: `DebitActionDealJob` drops rows when the scan paginates under load.** Re-trigger the job (§6) to sweep the remainder. If it persists, escalate to the platform team.

### 7.3 "Paid but not restored (still barred / blacklisted)"

1. §2.1 `Is In Debt` with the acct id — `V_OVERDUE_CHARGE` must be ≤ 10000 for exit actions to become reachable.
2. Check each node's own guard: one-way restore needs `PROD_STATE='D'` **and** reason char 3 = '1'; two-way restore needs `PROD_STATE='E'` (note the §2.3 known gap); IMEI/CTOS removals run under rule 45 with per-action guards.
3. `SELECT STATE FROM DEBIT_ACTION_HIS WHERE DEBIT_ACTION_ID = :act_id;` and `SELECT ERROR_MSG, * FROM DEBIT_RULE_ACTION_INST_HIS WHERE INST_ID = :inst_id AND ERROR_MSG IS NOT NULL;` for execution errors.
4. Dunning Instance Management screen: instance should show Completed.
5. For CTOS removal specifically, verify the 4 CTOS config items (§8.2) — wrong URL/credentials make the removal call fail silently if `CONTINUE_ON_ERROR='Y'`.

### 7.4 "Notification didn't send"

1. §7.3 step 3 — errors in `DEBIT_RULE_ACTION_INST_HIS`.
2. Template code vs §1.5 table (wrong/renamed template is a config-sync classic).
3. Account Special Management → Message Template / Soap Info ID for CTOS-class sends.
4. After-bill SMS: the `INVOICE_DATE = SYSDATE-1` gate (§5).

### 7.5 "Auto-Dialer data not syncing"

1. Server alive? `ssh 10.25.178.66 … ps -ef | grep auto-dialer`; restart with `./auto-dialer.sh` in `/home/auto-dialer/auto-dialer/`; stop is `kill -9 <taskId>`.
2. `application.yml` — Oracle + SQL Server connection settings.
3. Eligibility §4.1 — `BLOCK_REASON` must be exactly `'00200000000000'` with `PROD_STATE='E'`.
4. Did `DebitActionJobAutoDialer` run at 08:00? Check `tbyccollection2` increments.
5. Remember the dialer scan **closes the instance** — after it runs, dunning stops touching that account. That is by design, not a bug.

### 7.6 "Long-running instances"

```sql
SELECT INST_ID, ACCT_ID, STATE, DUE_DATE, CREATED_DATE
  FROM DEBIT_ACCT_OVERDUE_INST
 WHERE STATE='A' AND CREATED_DATE < SYSDATE - 150
 ORDER BY CREATED_DATE;
```

Instances still `A` past the full 105-day cycle are stuck: re-check §7.1 (root filter, threshold, instance `DUE_DATE` anomaly) and whether the Auto-Dialer step closed or missed it.

### 7.7 Reading an account's current level

```sql
-- instance
SELECT INST_ID, ACCT_ID, STATE, DUE_DATE, CREATED_DATE FROM DEBIT_ACCT_OVERDUE_INST
 WHERE ACCT_ID = :ACCT_ID ORDER BY CREATED_DATE DESC;
-- levels already fired under that instance
SELECT R.DEBIT_RULE_ID, R.DEBIT_ACTION_ID, R.EXEC_TIME
  FROM DEBIT_ACCT_OVERDUE_RELA_ACTION R WHERE R.INST_ID = :INST_ID
 ORDER BY R.DEBIT_RULE_ID;
-- line state & reason
SELECT S.ACC_NBR, P.PROD_STATE, P.BLOCK_REASON
  FROM SUBS S JOIN PROD P ON S.SUBS_ID = P.PROD_ID WHERE S.ACCT_ID = :ACCT_ID;
```

Rule-id → level map (MASS group 4): 14=L0, 15=L1, 17=L2, 18=L3, 19=L4, 21=L5, 23=L6, 25=L7, 26=L8, 27=L9, 28=post-term. Enterprise group 5: 31=L0, 32=L1, 34=L2, 35=L3, 37=L4, 40=L5.

---

## 8. Configuration knowledge you must keep loaded

### 8.1 The three rule-config screens

- **Debt Rule Optimize** — rule trees, conditions, data assignments, actions.
- **Debt Element** — parameters: **Variable** (computed/stored values), **Constant**, **Data Field** (SQL in/out params).
- **Debt Sql** — the SQLs themselves (everything in §1–§5).

### 8.2 The CTOS quartet — re-check after EVERY preprod→prod config sync

Sync overwrites these; if you forget, prod silently posts CTOS calls to wrong URL/creds:

| Item | Value |
|---|---|
| `CTOS_URL` | `https://telco.ctos.com.my/telcoservices/ws/xml/adddel` |
| `CTOS_USERNAME` | `ytl_xml` |
| `CTOS_PASSWORD` | *(redacted — kept in config.json / password vault, not in handover docs)* |
| `CTOS_PROXY_HOST` | `10.25.112.192` |

Related items: `BILLING.CTOS.RECEIVE_EMAIL_LIST`, `BILLING.CTOS.RECEIVE_CC_EMAIL_LIST`, `BILLING.CTOS.EMAIL_FORMAT_CODE`, `BILLING.CTOS.MAIL_SUBJECT`, IMEI: `ACCT.COMMON.IMEI_BLACKLIST_REST_URL`, `PUBLIC.SYSTEM_PARAM.SYN_PROFILE_TO_THIRD_INFO`.

### 8.3 The 18 config-sync tables

```
DEBIT_ACTION_TYPE  DEBIT_ADVANCE_BE   DEBIT_AE           DEBIT_BE
DEBIT_ELEMENT      DEBIT_ELEMENT_INST DEBIT_ELEMENT_TYPE DEBIT_FUNCTION
DEBIT_GROUP        DEBIT_RULE         DEBIT_RULE_ACTION  DEBIT_RULE_SQL
DEBIT_RULE_STAT    DEBIT_RULE_STAT_TYPE DEBIT_RULE_TYPE  DEBIT_SQL
DEBIT_SQL_FIELD    DEBIT_SQL_PARAM
```

Runtime tables (never synced): `DEBIT_ACTION`, `DEBIT_ACTION_HIS`, `DEBIT_ACCT_OVERDUE_INST`, `DEBIT_ACCT_OVERDUE_RELA_ACTION`, `DEBIT_RULE_ACTION_INST_HIS`.

### 8.4 Change-management discipline

Keep a ledger (date/person/environment/object/before→after incl. full SQL/reason+ticket/verification account/synced-to-prod flag), verify in preprod with the simulation tool *before* syncing, and re-check the CTOS quartet *after* every sync.

---

## 9. Working with the simulation tool in advanced scenarios

- **Tool = nightly-job equivalent.** It updates `BILLING_CYCLE.DEBT_DATE` / instance `DUE_DATE`, then triggers the same two jobs via the §6 API. Rule evaluation is untouched, so tool results faithfully reflect config changes.
- **Scoping side effect.** Initial setup rewrites `DEBIT_DEAL_SEARCH_SQL` to `SELECT ACCT_ID FROM TMP_DUNNING` (CONFIG_ITEM_ID 46/234). Not auto-restored — restore manually after each session in any shared environment; this is also why the tool is **test-env only**.
- **Late-level jumps.** Because of data-forward propagation (§0.2), jumping straight to L7/L9 works: the shared §1.4 SQL recomputes `TERMINATION_DATE` locally. Don't be surprised that a Level 9 run still produces correct termination dates.
- **Job param quirk (SKG-era lesson).** The server tokenises job params on `|` **and** `-`; hyphenated values get truncated and persist into `CC.POLL_JOB_DETAILS.JOB_DATA`, making a broken param sticky. Keep wire params hyphen-free (compact `yyyyMMdd` for dates).
- **Debugging chain for a tool run**: DB `JOB_DATA` blob → `jobserverBusiServices.log` TaskRunner lines → console `JOB_UPDATE`. Regression suite: `.venv\Scripts\python.exe -m unittest discover -s tests` from the repo root.

---

## 10. One-page mental model

```
nightly job  →  root filter (segment? items? auto-pay?)  →  Is Debit (due_date, diff_days, overdue_charge>10000)
            →  level node condition on diff_days  →  [SCHED_TIME]  →  DEBIT_ACTION row
deal job     →  executes DEBIT_ACTION  →  notification / OWB / TWB / IMEI / CTOS / termination
payment      →  Reactivation chain: Is In Debt (<=10000) → TWO restore → OWB restore → add-on → IMEI/CTOS purge
instance     →  DEBIT_ACCT_OVERDUE_INST: A = in the flow (its DUE_DATE overrides), C = out (paid or dialer-took-over)
```

When something misbehaves, locate it on this map first: *filter* (§1.1), *judgement* (§1.2/§2.1), *queue* (§7.2), *execute* (§7.3), *notify* (§7.4), *external* (§4/§8.2). Then run the SQL for that node with a real `:ACCT_ID` and the truth is usually one query away.
