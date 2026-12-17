# Root-Cause Test Report — Level 9 (Termination) Executing Together with Level 1 (Barring)

**Date:** 2026-12-10
**Reported account:** ACCT_NBR 300409151 (ACCT_ID 1250481615, MASSIVE / rule group 4)
**Test accounts:** 300316536, 300315832, 300316125
**Classification:** NOT a tool defect — expected behaviour of the Dunning rule tree combined with the jobserver's batch action executor.

---

## 1. Issue Summary

The customer reported that while simulating **Level 9 (Termination)**, a **Level 1 (Barring)** action was also executed. The customer executed the levels in the following order:

> 0. Barring Reminder → 1. Barring → 2. Suspension → 3. CTOS Blacklist → 4. Termination

This report verifies the customer's stated sequence against database records, explains the root cause, and documents a full live reproduction on a clean test account.

---

## 2. Root Cause

### 2.1 Rule-tree dependency (DEBIT_RULE, group 4)

The MASSIVE dunning rule tree is strictly hierarchical. The relevant parent chain is:

```
L0 Barring Reminder (rule 14, -5d)
  └─ L1 Barring (rule 15, +1d)            <-- ancestor of L9
       └─ L1.1 manual (rule 82, +5d)
            └─ L2 (rule 17, +10d)
                 └─ L3 (rule 18, +20d)
                      └─ L4 Suspension (rule 19, +30d)   <-- parent of L9
                           └─ ...
                                └─ L9 Termination (rule 27, +105d)
```

`DEBIT_RULE` shows `rule 27 (L9) PARENT_RULE_ID = 19 (L4)` and `rule 19 PARENT_RULE_ID = 15 (L1)` — **Level 1 is a direct ancestor of Level 9**. Every Level 9 precondition implicitly includes Level 1.

### 2.2 Two jobserver mechanisms combine

1. **DebitActionJob (instance generation):** every time the overdue instance is rebuilt (which happens at the start of every level simulation), the jobserver **automatically creates a Level 1 debit_action with `SCHED_TIME = create_time + 30 minutes`**. This is jobserver business logic; the tool neither creates nor schedules this action.
2. **DebitActionDealJob (action execution):** a **batch executor**. When triggered, it processes **all `STATE='A'` actions of the account whose `SCHED_TIME <= SYSDATE`** — regardless of which simulation run created them.

### 2.3 The tool's role

For each level simulation the tool only:
- advances `sched_time` of the **target-level** action,
- triggers one DebitActionDealJob run,
- polls EXEC_TIME of the target action.

It never advances, executes, or schedules the leftover Level 1 action.

### 2.4 Trigger condition

**If the gap between the Barring step (or any earlier instance rebuild) and the Termination step exceeds 30 minutes, the leftover Level 1 action is already due and is swept into the same DebitActionDealJob batch as the Level 9 action.**

The customer's gap was **33 minutes** (17:13 → 17:46), satisfying the condition.

---

## 3. Verification of the Customer's Sequence (account 300409151)

`DEBIT_ACTION_HIS` records for 2026-12-09 confirm the customer's stated order exactly:

| Customer step | Level / rule | Executed at | HIS state |
|---|---|---|---|
| 0. Barring Reminder | L0 / 14 | 17:13:57 | S |
| 1. Barring | L1 / 15 | 17:16:22 | S |
| 2. Suspension | L4 / 19 | 17:21:03 | X (external iQIYI service error, see §6) |
| 3. CTOS Blacklist | L6 / 23 | 17:28:15 | S |
| 4. Termination | L9 / 27 | 17:46:50 | S — **with leftover L1 110769001 executed in the same batch at 17:46:50** |

The reported phenomenon occurred at step 4: the L1 action created at 17:13:24 (instance 16060094 rebuild, `SCHED_TIME ≈ 17:43:24`) became due at 17:43 and was executed by the same deal-job batch that ran the Level 9 action.

---

## 4. Reproduction on Test Accounts

### 4.1 Control — single Level 9 run, leftover L1 NOT due (account 300316536)

| Event | Time | Result |
|---|---|---|
| Initial setup + L9 simulation | 10:53–10:54 | L9 110771003 executed 10:54:28 (S) |
| L1 created by the same instance rebuild | 10:54:13, sched 11:24:13 | **NOT executed** (not due; still `STATE='A'`, `EXEC_TIME` empty) |

**Conclusion:** the tool does not proactively execute Level 1. A not-yet-due leftover L1 simply stays pending.

### 4.2 Minimal reproduction — two Level 9 runs spanning the due time (account 300315832)

| Event | Time | Result |
|---|---|---|
| 1st L9 run | 11:01:24 | L9 110772003 executed (S); L1 110772002 created 11:01:09, sched 11:31:09, not executed |
| L1 becomes due | 11:31:09 | — |
| 2nd L9 run | 11:33:46 | **L1 110772002 executed 11:33:46, L9 110776002 executed 11:33:47 — same deal-job batch**, identical to the customer's 17:46:50 signature |

### 4.3 Full customer-sequence reproduction (account 300316125)

Script `tools\test_sequence_repro.py` executed the customer's five steps in order with ~10 s gaps, then dynamically waited for the earliest pending L1 to become due before running Level 9:

| Step | Executed at | Observations |
|---|---|---|
| 0. Barring Reminder (L0) | 12:32:29 (S) | leftover L1 110778001 created 12:32:04, sched 13:02:04 |
| 1. Barring (L1) | 12:34:56 (S) | new instance rebuild creates another pending L1 |
| 2. Suspension (L4) | 12:37:56 (S) | |
| 3. CTOS Blacklist (L6) | 12:39:57 (S) | tool's prerequisite chain first executes parent L4 (110778007) — normal rule-tree dependency |
| 4. Termination (L9) | 13:03:28 (S) | **leftover L1 110778001 executed 13:03:27 in the same deal-job batch — VERDICT: REPRODUCED** |

The Level 9 execution window (13:03:04–13:03:45) contains exactly two `DEBIT_ACTION_HIS` rows: the L1 (13:03:27) and the L9 (13:03:27/28) — the same one-second signature observed on the customer's account.

### 4.4 Control observation (account 300316131)

This account had been terminated in production (L4/L6 executed 2026-03-31). After closing its old instance the jobserver followed the Exit/Reactivation branch and no dunning instance could be rebuilt. **Terminated accounts are not usable for level simulations** — unrelated to this issue, but worth noting for test-data selection.

---

## 5. Evidence Chain

| # | Fact | Source |
|---|---|---|
| 1 | L1 (rule 15) is an ancestor of L9 (rule 27) via L4 (rule 19) | `DEBIT_RULE.PARENT_RULE_ID` |
| 2 | Customer's five-step order is real | `DEBIT_ACTION_HIS.STATE_DATE` 17:13 → 17:46, 2026-12-09 |
| 3 | Every instance rebuild auto-creates an L1 action with sched = +30 min | `debit_action` rows on all three test accounts |
| 4 | Deal job executes ALL due actions of the account in one batch | same-second HIS rows for L1+L9 (customer 17:46:50; repro 11:33:46 and 13:03:27) |
| 5 | Not-due leftover L1 is not executed | 300316536: L1 stayed `STATE='A'`, `EXEC_TIME` NULL |
| 6 | All deal-job triggers in the customer's window came from the tool's API calls | `CC.POLL_SCHEDULER_MONITOR` (job add/trigger events 17:46:34–17:46:50, 18:44:23–18:44:30) |

---

## 6. Side Observations (not defects)

- **18:44:31 X-state L1 actions on the customer account:** the four Level 1 actions that ended in state X failed inside `Unsubscribe iQIYI` with `S-SYS-00016` (external service exception). This is an external dependency failure, unrelated to the tool.
- **L6 run executes its parent L4 first:** the tool's prerequisite-chain logic executes the parent action before regenerating the target (observed as 110778007 within the L6 step). This mirrors the rule tree and is by design.
- The same batch behaviour exists in production (the production deal job is also a batch executor), so the observed simulation behaviour is consistent with production semantics.

---

## 7. Conclusion

1. **The customer's reported sequence is factual** and was verified against database history.
2. **The "Termination executes Barring" phenomenon is reproducible** on a clean test account by following the same five-step sequence with a >30-minute gap before Termination — reproduced with a one-second same-batch signature identical to the customer's records.
3. **Root cause:** jobserver auto-schedules a Level 1 action (+30 min) at every instance rebuild, and DebitActionDealJob batch-executes all due actions of the account. The tool only advances and executes the target-level action.
4. **Not a tool defect** and not a business error: Level 1 is a rule-tree ancestor of Level 9, so its execution alongside Termination is consistent with the configured business rules.

## 8. Recommendations for Testers

1. **Keep ≥30 minutes between level simulations on the same account** — this lets any auto-created Level 1 action pass its due window naturally (it will then be swept by the *next* deal-job trigger in a controlled, predictable way, or the account can be left clean).
2. **Check for leftover pending actions before a high-level run** — use the Dunning Instance tab (TAB4) to inspect `STATE='A'` debit_action rows and their `SCHED_TIME`.
3. **Use a fresh test account per full sequence** for the cleanest results.
4. Avoid already-terminated accounts for level simulations (they cannot rebuild dunning instances).

## 9. Retained Tooling

All scripts are read-only or live-test tools kept in `tools\` for future re-use:

| Script | Purpose |
|---|---|
| `read_account_dunning.py <acct_nbr>` | Read-only audit: rule chain, instances, actions, HIS |
| `audit_dealjob_runs.py "YYYY-MM-DD HH:MM" [acct_id]` | Read-only audit: deal-job executions + CC.POLL scheduler events |
| `check_l1_evidence.py <acct_nbr>` | Read-only: HIS rows + pending L1 actions with SCHED_TIME |
| `test_level9_side_effects.py <acct_nbr> [--level N] [--dry]` | Headless single-level live test with before/after snapshot diff |
| `test_sequence_repro.py <acct_nbr> [--gaps s,s,s]` | Full five-step sequence reproduction with dynamic due-time wait |

Raw evidence logs are archived under `debug_probes\` (`_acct_300409151_full.txt`, `_dealjob_20261209.txt`, `_level9_*.log`, `_seq_*.log`).


---

## 10. Fix — Deal-Job Batch Isolation (v4.5, 2026-12-11)

Although the behaviour is not a defect, the tool was enhanced so that a
simulation executes ONLY the selected level: before triggering
DebitActionDealJob, `engine._execute_action` now calls
`_defer_unrelated_actions(rule_id)`, which pushes every pending
(`STATE='A'`) action of the account whose rule differs from the current
node to `SYSDATE+30` (db: `defer_unrelated_pending_actions`). The target
action is then advanced to `SYSDATE-1`, so the deal-job batch contains
only the current node's action.

Key decisions:
1. Only the CURRENT rule is kept, not its rule-tree ancestors - ancestry
   is a business hierarchy, not an execution dependency (the prerequisite
   chain executes ancestors via their own `_execute_action` call, which
   isolates again with that ancestor as the current node).
2. Deferral happens BEFORE the target advance, so even soon-due
   leftovers are kept out of the batch.
3. Not-yet-due leftovers are deferred too (reset to SYSDATE+30); they
   simply become due again 30 minutes later.
4. Every deferral is logged (`Deferred unrelated action ... to
   SYSDATE+30`), keeping the operation auditable.

Verification: 11 offline tests (`tests/test_action_isolation.py`), full
regression 142/142; live test on account 300316536 - the L9 run showed
`Isolated 1` in its log while the same-second L1 action stayed unexecuted
(EXEC_TIME NULL, sched pushed +30 min), where the pre-fix run on
2026-12-10 executed both. Maintenance documentation: 交接文档/05 §9.
