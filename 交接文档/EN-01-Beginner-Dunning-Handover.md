# Dunning Handover — Beginner Edition (English)

> Audience: a developer who has **never heard of "dunning"** and has just joined the team.
> Goal: after reading this document you will understand what dunning is, what the core tables are, and how a subscriber goes from *billing* → *reminder* → *one-way bar* → *two-way suspension* → *blacklists* → *termination*.
> Companion documents: `01-Collection模块业务流程与SQL逻辑.md` (full SQL detail), `02/03/06` (config, ops, scripts), and the **Advanced English edition** (`EN-02-Advanced-Dunning-Handover.md`) for per-rule SQL and troubleshooting.

---

## 1. What is "Dunning"? (One paragraph, no jargon)

**Dunning is the debt-collection process of the billing system.**

In a postpaid telecom business, the customer uses the service first and pays later. Every month the billing engine produces a **bill**; each bill has a **due date**. If the customer does not pay by the due date, the account becomes **overdue / in debt**, and the system must chase the money. "Dunning" is the standard industry word for that chasing process: **reminders → service restrictions → termination**, escalating automatically as the debt gets older.

In this project the module is also called **Collection** (the ZSmart Billing module name), so "Dunning", "Collection" and "debt management" all mean the same thing here.

The name is old-fashioned (it comes from 17th-century English: "to dun someone" = to demand payment), but in a telco BSS it is the standard term for exactly this flow.

---

## 2. The 30,000-foot view

```
                    ┌─────────────┐
                    │   Billing   │  monthly bill run
                    │  (BILL /    │  produces bills
                    │BILLING_CYCLE)│
                    └──────┬──────┘
                           │ bill not paid by DUE_DATE
                           ▼
                ┌─────────────────────┐
                │  Dunning / Collection│  nightly job scans accounts
                │  (Debit Rule engine) │
                └──────────┬──────────┘
                           │ debt confirmed (amount > 10000 in minor units)
                           ▼
   Level 0  reminder ──► Level 1 one-way bar ──► Level 4 two-way bar + IMEI block
        (SMS/email/push)     (can receive,           (fully blocked, device
                               cannot call)            IMEI blacklisted)
                           │
                           ▼
   Level 6  CTOS blacklist (national credit bureau) ──► Level 9  termination
                                                           (service torn down,
                                                            account closed)
                           │
                           ▼
                   customer pays at ANY point ──► Reactivation flow
                                                   (un-bar, un-block, remove
                                                    from blacklists, restore
                                                    add-ons)
```

Two jobs drive everything:

1. **`DebitActionJob`** (03:00 daily) — the *scanner*. It walks the rule trees and decides what should happen to each overdue account. Rules that are configured with a `SCHED_TIME` do not act immediately; instead they write a row into the `DEBIT_ACTION` table.
2. **`DebitActionDealJob`** (04:00/05:00/06:00 daily) — the *executor*. It picks up pending `DEBIT_ACTION` rows whose scheduled time has arrived and performs them (send the SMS, bar the line, blacklist the IMEI, …).

This two-step design (scan → schedule → execute) is the single most important architectural fact about the whole module. When something "didn't happen", the first question is always: **did the scanner not create the action, or did the executor not run it?**

---

## 3. The core tables (learn these first)

### 3.1 The billing-side tables the dunning rules read

| Table | Meaning | What dunning uses it for |
|-------|---------|--------------------------|
| `ACCT` | Account (the billing entity, one customer's money bucket) | `ACCT_ID` is the key everything is keyed on; `POSTPAID='Y'` marks postpaid accounts |
| `CUST` | Customer (the legal person owning accounts) | `CUST_TYPE` 'A' = individual, 'C' = enterprise → decides MASS vs Enterprise flow |
| `ACCT_ATTR_VALUE` + `ATTR` | Account attribute values | market-segment attributes (`FIZ_CONSUMER`, `MOE_BNTEACHER`, …) and `POST_PAYMENT_MONTHS` (payment term length) |
| `BILL` | One bill (invoice) of an account | `SETT_CHARGE + DUE + ADJUST_CHARGE + WRITEOFF_CHARGE` = how much that bill is still owed |
| `BILLING_CYCLE` | Billing cycle (the "month") a bill belongs to | `STATE='C'` (closed) bills with `DEBT_DATE` are the debt source; `INVOICE_DATE` drives the after-bill notification |
| `ACCT_ITEM` | Open bill items | `STATE='C'` items = unpaid balance exists |
| `SUBS` / `PROD` | Subscriber (service instance, i.e. the number) / product state | `PROD_STATE`: **A** active, **D** one-way barred, **E** two-way barred, **B** terminated; `BLOCK_REASON` tells *why* it was barred (dunning or something else) |
| `POST_AUTO_PAY_SIGN` | Auto-payment (direct debit) sign-up | an active, error-free sign-up **excludes** the account from dunning flows |
| `SUBS_UPP_INST` / `OFFER` | Price-plan subscription instances / offers | used to identify 1BN Teacher add-on subscribers |
| `DEBIT_ACCT_OVERDUE_INST` | **The dunning instance** — one row per account currently "in collection" | `STATE='A'` active (in the flow), `'C'` completed (paid / exited); its `DUE_DATE` is the authoritative due date once active |
| `DEBIT_ACCT_OVERDUE_RELA_ACTION` | Which rules/actions have already fired for an instance | reading the current level of an account |
| `DEBIT_ACTION` / `DEBIT_ACTION_HIS` | Pending actions / executed action history | what the executor still has to do, and what it already did |
| `DEBIT_RULE` / `DEBIT_RULE_ACTION` | The configuration: rule tree nodes and their actions | the "source code" of the dunning logic, edited in the Billing Center Portal |

> You do not need to memorise the SQL in this document. You do need to remember **which table answers which question** — that is 80% of day-to-day investigation.

### 3.2 Quick decoder ring

| Code | Meaning |
|------|---------|
| `PROD_STATE='D'` | One-way bar (can still receive calls) |
| `PROD_STATE='E'` | Two-way suspension (fully blocked) |
| `PROD_STATE='B'` | Terminated (torn down) |
| `BLOCK_REASON` 3rd char = `'1'` | Barred *because of debt* (one-way) |
| `BLOCK_REASON='00200000000000'` | Two-way barred because of debt |
| Amounts | Stored in **minor units**; the SQLs divide by 10000 for display (local currency precision) |
| **The 10000 threshold** | Cumulative overdue amount must exceed **10000** (minor units ≈ 1 currency unit) before the account counts as "in debt" |

---

## 4. The escalation timeline (MASS market flow)

For an ordinary individual postpaid customer (`CUST_TYPE='A'`, MASS MARKET V2 flow, Rule Group 4), dunning runs on a fixed clock measured in **days past the payment due date**:

| Level | Days vs due date | What happens | What the customer feels |
|-------|------------------|--------------|------------------------|
| 0 | **−5** (5 days *before*) | First reminder | SMS + email + push: "your bill is due soon" |
| 1 | **+1** | One-way bar | Can still receive calls/texts, cannot call out; "your line is barred" notifications |
| 2 | +10 | Reminder escalation | "Still barred" notifications |
| 3 | +20 | Reminder escalation | "Final warnings" style notifications |
| 4 | **+30** | **Two-way bar + IMEI blacklist** | Line fully dead; the *device* (IMEI) is blacklisted so the phone can't be revived by swapping SIM |
| 5 | +40 | Pre-CTOS warning | "You are about to be reported to the credit bureau" |
| 6 | **+45** | **CTOS blacklist** | Account reported to CTOS (Malaysia's credit reporting agency) |
| 7 | +60 | Payment reminder | After CTOS, keep reminding |
| 8 | +95 | Final reminder | Last warning before termination |
| 9 | **+105** | **Termination** | All services under the account are terminated; termination SMS/email |
| — | +140 after termination | Post-termination CTOS notification | Final blacklisting confirmation |

> Enterprise customers (`CUST_TYPE='C'`, Rule Group 5) run a gentler timeline: reminder at −25, bar at +1, notifications at +20/+30, pre-termination warning at +80, termination at +105 — no IMEI blocking.
> The 1BN flow (Rule Group 6, Teacher add-on) exists mainly to remove the Teacher add-on subscription when payment fails.
> **Reactivation** (Rule Group 2) is the "undo" flow — it is triggered *immediately* by any payment/adjustment, not by the nightly job.

### The bar → suspension → termination ladder in plain words

1. **One-way bar (single stop, 单停)** — the mildest restriction. Incoming calls still work. Applied at Level 1.
2. **Two-way suspension (double stop, 双停)** — nothing works. Applied at Level 4, together with putting the device IMEI on the internal blacklist.
3. **CTOS blacklist** — external consequences: the unpaid debt is reported to the national credit bureau at Level 6. This is what hurts the customer's credit record.
4. **Termination (拆机)** — at Level 9 the contract is torn down: services terminated, numbers released. This is the point of no return for the subscription.

At *any* point in this ladder, a payment triggers the **Reactivation** flow, which walks the ladder back down: restore two-way suspended lines, restore one-way barred lines, remove the IMEI blacklist entry, remove CTOS entries, re-subscribe Teacher add-ons, and close the dunning instance.

---

## 5. The rule engine in 5 sentences

1. All dunning logic is configured (not hard-coded) as **rule trees** in the Billing Center Portal (`Debt Rule Optimize` screen); the trees live in the `DEBIT_RULE` / `DEBIT_RULE_ACTION` tables.
2. Each tree has a **root filter** ("is this a MASS customer with unpaid items?"), an **"Is Debit"** node that computes the debt amount, due date and diff-days, and then **level nodes** (Level 0 … Level 9) whose conditions compare `diff_days` against the thresholds.
3. SQLs are bound to rules through the **Debt Sql / Debt Element** screens; data flows *forward*: values assigned in an early rule (e.g. `overdue_charge`, `sched_time`) are visible to every later rule in the same run.
4. When a level node matches, it fires its configured **actions** (send notification, bar the line, blacklist IMEI, …). If the rule has a `SCHED_TIME`, the action is *not* executed immediately — a `DEBIT_ACTION` row is queued for the second job.
5. A dunning **instance** (`DEBIT_ACCT_OVERDUE_INST`) is created the first time an account enters the flow and turned `'C'` (completed) when the debt is cleared; while active, its `DUE_DATE` **overrides** the computed due date in every later rule evaluation.

---

## 6. Where things run (environments)

| Piece | Where |
|-------|------|
| Billing database (test) | Oracle `10.26.128.32:11521`, service `cc`, user `cc` |
| Job server (test) | `10.26.128.43` (SSH user `cvbsjob`), job trigger API `http://10.26.128.43:7000/jobservermgr/api/triggerJob`, BOSS dir `/job/cvbsjob/r13` |
| Rule configuration UI | Billing Center Portal → **Debt Rule Optimize** / **Debt Element** / **Debt Sql** |
| Auto-Dialer sync service (production) | `10.25.178.66:/home/auto-dialer/auto-dialer/` — syncs dunning results to the outbound-call system |

**The jobs (test = same names, triggered manually):**

| Job | Schedule | Role |
|-----|----------|------|
| `DebitActionJob` | 03:00 | scan accounts, match rules, create instances + queued actions |
| `DebitActionDealJob` | 04/05/06 | execute due `DEBIT_ACTION` rows |
| `DebitActionJobAutoDialer` | 08:00 | scan for Auto-Dialer eligibility (Rule Group 11) |
| `DebitActionJobNotificationAfterBill` | after each bill run (manual) | "your bill is ready" SMS (Rule Group 12) |
| `CTOSTradeBlacklistEmailJob` | *not configured/unused* | CTOS Trade e-mail notifications |

---

## 7. The Dunning Simulation Tool (why this repo exists)

Testing a 105-day escalation ladder by waiting 105 real days is impossible. **DunningTool_v4** (this workspace) is a GUI tool used **in the test environment only** that compresses the whole journey into minutes:

1. It rewrites `BILLING_CYCLE.DEBT_DATE` (and the instance `DUE_DATE`) of a chosen test account so that the account *pretends* to be N days overdue.
2. It triggers the same `DebitActionJob` / `DebitActionDealJob` the production scheduler would run.
3. You then inspect `DEBIT_ACTION_HIS` / `EXEC_TIME` to confirm each level's actions fired correctly.

> ⚠️ One thing every beginner must know before touching the tool: to make the job scan *only* your test account, the tool changes the config item `DEBIT_DEAL_SEARCH_SQL` (CONFIG_ITEM_ID 46/234) to point at a `TMP_DUNNING` table — **and it does not restore the original value afterwards.** Always check/restore that config when you are done. This is the #1 operational trap in this module.

Typical usage: enter account → *Get Account* → *Run Initial Setup* → pick a Level → *Run Simulation* → check results. Deployment details are in `04-Dunning模拟工具部署手册.md`, internals in `05`.

---

## 8. Glossary (read once, keep forever)

| Term | Meaning |
|------|---------|
| **Dunning / Collection** | The debt-chasing module of the billing system |
| **Due date / DUE_DATE** | Payment deadline of a bill = billing cycle `DEBT_DATE` + (`POST_PAYMENT_MONTHS` − 1) months |
| **Diff days** | `SYSDATE − due_date`; negative = not yet due; the level thresholds compare against this |
| **Overdue charge** | `SETT_CHARGE + DUE + ADJUST_CHARGE + WRITEOFF_CHARGE` summed over closed cycles; must exceed 10000 minor units to count as debt |
| **One-way bar / OWB** | `PROD_STATE='D'` — can receive, cannot call |
| **Two-way block / TWB** | `PROD_STATE='E'` — fully suspended |
| **Termination** | `PROD_STATE='B'` — service torn down |
| **IMEI blacklist** | Device-level block so a barred SIM can't be revived in another handset (relevant for device-bundle plans) |
| **CTOS** | Malaysia's credit reporting agency; being listed hurts the customer's credit record |
| **1BN** | Teacher assistance plan (`MOE_BNTEACHER` attribute, offers `PRD03145`/`PRD05578`); add-on is removed on non-payment |
| **Auto-Dialer** | Outbound-calling system; dunning marks eligible accounts for it via `tbyccollection2` |
| **Dunning instance** | `DEBIT_ACCT_OVERDUE_INST` row tracking one account's journey; `A`=running, `C`=completed |
| **DEBIT_ACTION** | A queued dunning action waiting for its scheduled execution time |
| **Rule Group** | One rule tree: 2=Reactivation, 4=MASS, 5=Enterprise, 6=1BN, 11=Auto-Dialer, 12=Notification After Bill |
| **SCHED_TIME** | The "execute after" timestamp; rules with one write to `DEBIT_ACTION`, rules without one act immediately |

---

## 9. Suggested first week

1. Read this document, then skim `01-Collection模块业务流程与SQL逻辑.md` §1–§3 (the MASS flow) without trying to memorise SQL.
2. Log into the Billing Center Portal and find the 7 screens listed in `02` §1 (Debt Rule Optimize, Debt Element, Debt Sql, Manual Debt Management, Dunning Instance Management, IMEI Blacklist Management, Account Special Management).
3. In the test DB, run the "which level is this account at" query from `03` §2.2 for a known test account (e.g. `ACCT_NBR=845202832`) and read its `DEBIT_ACCT_OVERDUE_INST` + `DEBIT_ACCT_OVERDUE_RELA_ACTION`.
4. Run one full Level 0 simulation with the tool end-to-end (see `04`), then check what changed in the tables.
5. Read the **Advanced edition** (`EN-02-Advanced-Dunning-Handover.md`) when you are comfortable with the vocabulary — it goes rule by rule through the actual SQL, how each level is triggered, and how to troubleshoot every failure mode.
