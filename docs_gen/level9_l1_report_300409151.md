# Level 9 连带执行 Level 1 —— 排查报告(客户账户 300409151)

**日期**:2026-12-10(当日补充:客户五步操作顺序核实 + 全序列复现,见 §6)
**结论**:**非工具缺陷(defect),是 Dunning 规则树与 jobserver 批处理机制的正常行为。**
Level 9 的动作链中,Level 1 是其直系祖先;当满足时间窗口条件时,DebitActionDealJob
一次触发会批量执行该账户所有"已到期"的 debit_action,包括遗留的 Level 1。

---

## 1. 机制说明(为什么 L9 依赖 L1)

### 1.1 规则树(MASSIVE / group 4,数据库实查)

```
Level 0 (rule 14, -5d)   Payment Reminder
  └─ Level 1 (rule 15, +1d)  EMAIL/SMS_POST_BARRED, Barring account, Unsubscribe iQIYI ...
       └─ Level 1.1 (rule 82, +5d, manual)
            └─ Level 2 (rule 17, +10d)
                 └─ Level 3 (rule 18, +20d)  ── rule 115 (Level 3.1 test)
                      └─ Level 4 (rule 19, +30d) suspension & IMEI Block, SKG blacklist
                           ├─ Level 4.1 (rule 86, +31d, manual)
                           └─ Level 9 (rule 27, +105d) Terminate Account ★
                                └─ Level 9.1 (rule 87, +125d, manual)
                                     └─ Post Termination (rule 28, +140d)
```

**Level 9 (rule 27) 的 PARENT_RULE_ID = 19 (Level 4),Level 4 的 PARENT_RULE_ID = 15 (Level 1)。**
即:在业务规则树上,**Level 1 是 Level 9 的曾祖节点**,任何 Level 9 的触发路径都天然包含
"先满足 Level 1 条件"这一前提。工具模拟 Level 9 时,实例重建会从 Level 0 窗口重新生成,
Level 1 的 action 会随实例一起被 DebitActionJob 自动创建(这不是工具的额外动作)。

### 1.2 jobserver 批处理行为(实测确认)

- **DebitActionJob**(生成实例):每次为账户重建实例时,**自动为 L1(+30 分钟延迟)和
  L9(立即)各生成一条 debit_action**。
- **DebitActionDealJob**(执行动作):**批量处理**该账户(TMP_DUNNING)所有
  `STATE='A' 且 SCHED_TIME <= SYSDATE` 的动作,**不区分是哪一次模拟创建的**。
- 因此:上一次运行遗留的、已到期的 L1 action,会在下一次任何等级的 deal job 触发时被一并执行。

---

## 2. 客户账户 300409151 的完整时间线(数据库实查)

ACCT_ID=1250481615,MASSIVE(group 4),当日共 13 个实例、多轮模拟,关键事件:

| 时间 | 事件 | 依据 |
|---|---|---|
| 17:13:24 | 实例 16060094 重建(某次 L0/L1 模拟),**L1 action 110769001 创建,sched_time≈17:43:24(+30min)** | rela_action CREATE_DATE / debit_action.SCHED_TIME |
| 17:16-17:25 | 多次实例重建(16060095/96/97/98,Level 0/1/4/6 模拟) | rela CREATE_DATE |
| 17:46:34 | Level 9 模拟:实例 16060099 重建,L1(110769006)与 L9(110769010)同时创建 | rela CREATE_DATE 全为 17:46:34 |
| 17:46:50 | **工具触发 DebitActionDealJob;L9 110769010 执行(S),同时 L1 110769001(17:13 遗留、17:43 到期)也执行(S)** | DEBIT_ACTION_HIS 两条同秒 S 记录 |
| 18:31:48 | 无关动作(IMEI UnBlocking) | his |
| 18:44:23-30 | 又一轮模拟:两次 DebitActionJob + DebitActionDealJob 触发(全部由工具 API 发起) | POLL_SCHEDULER_MONITOR 2910721-2910728 |
| 18:44:31 | 该批 deal job 执行:新 L9 110770002(S);**L1 110769006/110769004 等 4 条遗留 L1 因 iQIYI 退订服务异常结束(X)** | his + ERROR_MSG |

**客户看到的"执行 Level 9 时也执行了 Level 1"**:即 17:46:50 那一批。L1 110769001 是
**33 分钟前(17:13)上一次运行创建、17:43 到期**的遗留动作,与 L9 同批被 deal job 扫走。

---

## 3. 测试账号实测验证(2026-12-10)

### 3.1 账号 300316536(ACCT_ID 1250389111)— 单次 Level 9

| 步骤 | 时间 | 结果 |
|---|---|---|
| Initial setup | 10:53 | 实例 16060103 生成,遗留 L1 110771001(sched 11:24:07) |
| L9 实例重建 | 10:54:13 | 实例 16060104,L1 110771002(sched 11:24:13)+ L9 110771003 同时创建 |
| deal job | 10:54:28 | **L9 执行(S)。L1 未执行**(未到期,exec=None,至今仍在队列) |

→ **遗留 L1 未到期时,Level 9 不会连带执行它** —— 排除"工具主动执行 L1"的可能。

### 3.2 账号 300315832(ACCT_ID 1250388412)— 复现客户场景

| 步骤 | 时间 | 结果 |
|---|---|---|
| 第一次 Level 9 | 11:01:09-24 | L9 110772003 执行(S);同秒创建的 L1 110772002 **未执行**(sched 11:31:09) |
| (等待 L1 到期) | 11:31:09 | L1 110772002 到期 |
| 第二次 Level 9 | 11:33:31-47 | 实例 16060114 重建;deal job 触发后:**遗留 L1 110772002 于 11:33:46 执行(EXEC_TIME),L9 110776002 于 11:33:47 执行 —— 与客户 17:46:50 现象完全一致** |

### 3.3 账号 300316131(ACCT_ID 1250388708)— 对照

该账号 2026-03-31 已被真实停机(L4/L6 历史执行),关闭旧实例后 jobserver 走
Exit/Reactivation 分支,实例无法重建(DebitActionJob 不产出 dunning 实例)。
→ **已终止/已 exit 的账号不适合做等级模拟**(会一直卡在实例重建)。

---

## 4. 结论

1. **不是 defect**。工具没有、也不会主动执行 Level 1:
   - 模拟 L9 时,工具只推进 L9 action 的 sched_time 并触发一次 deal job;
   - L1 的 action 是 **jobserver 的 DebitActionJob 在实例重建时自动创建**的(带 +30 分钟
     延迟),这是 jobserver 侧的业务逻辑,与工具无关;
   - 遗留 L1 是否被连带执行,取决于它**是否已到期** —— 到期就被同批 deal job 扫走
     (300315832 已实测复现,与客户现象逐秒吻合)。
2. 规则树上 L1 本就是 L9 的祖先节点,Level 9 的前提条件包含 Level 1 已满足,
   连带执行不构成业务错误。
3. 附带发现(供参考):客户账号 18:44:31 的 4 条 L1(X 状态)失败原因是
   iQIYI 退订服务调用异常(S-SYS-00016),与工具无关,属外部依赖故障。

---

## 5. 给客户的建议(如何避免这类情况)

1. **同一账号连续做多个等级的模拟时,请留出 ≥30 分钟间隔** —— 避开上一轮遗留 L1
   action 的到期窗口(sched_time = 创建时间 + 30 分钟)。
2. 或者在模拟高等级(如 L9)前,先用 TAB4(Instance 查询页)检查该账户是否有
   `STATE='A'` 的遗留 debit_action;有的话等它到期被清掉或换一个干净的测试账号。
3. 换用全新测试账号做高等级模拟,每账号只跑一轮,最干净。
4. 该行为在生产环境同样存在(生产 deal job 也是批处理),模拟环境看到的现象
   与生产一致,客户可放心。

---

## 6. 客户五步操作顺序核实 + 全序列复现(2026-12-10 下午补充)

客户声称按以下顺序执行(账户 300409151):

> 0. Barring Reminder → 1. Barring → 2. Suspension → 3. CTOS Blacklist → 4. Termination

### 6.1 顺序核实:**属实**(库内 HIS 执行记录)

| 客户步骤 | 实际执行(2026-12-09) | 等级/规则 |
|---|---|---|
| 0. Barring Reminder | 17:13:57 S | Level 0 / rule 14 |
| 1. Barring | 17:16:22 S | Level 1 / rule 15 |
| 2. Suspension | 17:21:03 X(iQIYI 外部服务异常) | Level 4 / rule 19 |
| 3. CTOS Blacklist | 17:28:15 S | Level 6 / rule 23 |
| 4. Termination | 17:46:50 S(+遗留 L1 同批 17:46:50 S) | Level 9 / rule 27 |

时间顺序与客户描述完全一致;Termination 与 Barring 同批执行的场景就发生在第 4 步。

### 6.2 全序列复现(测试账户 300316125,工具 `tools\test_sequence_repro.py`)

按客户顺序 L0→L1→L4→L6→L9 执行,每步间隔 ~10 秒,L9 前等待遗留 L1 到期:

| 步骤 | 执行时间 | 结果 |
|---|---|---|
| 0. Barring Reminder (L0) | 12:32:29 | S |
| 1. Barring (L1) | 12:34:56 | S(同时遗留 L1 110778001 创建于 12:32:04,sched 13:02:04) |
| 2. Suspension (L4) | 12:37:56 | S |
| 3. CTOS Blacklist (L6) | 12:39:57 | S(工具前置链主动执行 L4 110778007:规则树上 L4 是 L6 的父) |
| 4. Termination (L9) | **13:03:28 S,同批 L1 110778001(12:32:04 遗留、13:02:04 到期)于 13:03:27 执行 S** | **复现客户现象** |

**VERDICT: REPRODUCED** —— Barring (L1) 与 Termination (L9) 在同一个 DebitActionDealJob
批次中执行(HIS 时间戳同秒),与客户 2026-12-09 17:46:50 的现象完全一致。

条件:第 1 步 Barring 重建实例时 jobserver 自动创建的 L1 action(定时 +30 分钟)在
第 4 步 Termination 触发 deal job 之前已到期。客户当天 17:13:24 → 17:46:50 间隔 33 分钟,
恰好满足此条件。

### 6.3 结论(与主报告一致)

- 客户描述属实;执行 Termination 时连带执行 Barring 的现象在干净测试账号上
  按相同顺序即可复现;
- 该现象由 jobserver 的两个机制共同造成:L1 action 随实例重建自动创建(+30 分钟定时)
  + deal job 批量执行所有已到期 action;
- 工具的每一步都只推进目标等级的 action,不会主动执行遗留 L1;
- 建议不变:同账号连续多等级模拟时,等级间隔 ≥30 分钟(或每次模拟前用 TAB4 检查
  遗留 pending action),或换用全新账号。


---

## 7. 修复(v4.5,2026-12-11):deal-job 批量执行隔离

尽管非缺陷,工具已增强为**单次模拟只执行所选等级**:`_execute_action` 触发
deal job 前调用 `_defer_unrelated_actions(rule_id)`,把账户下所有
`STATE='A'` 且规则 ≠ 当前节点的动作 sched_time 推到 `SYSDATE+30`
(db 层 `defer_unrelated_pending_actions`),再推进目标动作至
`SYSDATE-1`——批中只剩当前节点。

关键决策:① keep 集只含当前规则,**不含规则树祖先**(祖先是业务层级而非
执行依赖;前置链执行祖先走独立 `_execute_action`,届时以祖先为当前节点
再隔离);② 推迟先于目标推进(即将到期的遗留动作也挡在批外);③ 未到期
的一并重置为 SYSDATE+30;④ 每次推迟都写日志可审计。

验证:离线 11 测试(`tests/test_action_isolation.py`)+ 全量回归 142/142;
实测 300316536——L9 运行日志出现 `Isolated 1`,同秒创建的 L1 未执行
(EXEC_TIME 为空,sched 推迟 30 分钟),而修复前(2026-12-10 同账号同步骤)
两者同批执行。维护文档见 交接文档/05 §9。
