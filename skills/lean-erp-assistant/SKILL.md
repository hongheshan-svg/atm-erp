---
name: lean-erp-assistant
description: 给 Lean ERP 的 AI 助手增加或修改能力时使用：让助手会办一件新事、会识别一种新文件、会回答一类新问题、会主动找人，或新增一个自动办理规则。只排查或验证现有业务行为时用 lean-erp-validation。
---

# 让助手学会一件新事

目标是员工说一句话、拍一张照片或点一下按钮就办完。先在现有能力里找，确实没有再加。路径相对 `backend/apps/business/`。

## 先选对入口

| 要做的事 | 加在哪里 | 参照 |
| --- | --- | --- |
| 只是讲清楚怎么操作 | 使用手册加一节，`services/chat/catalog.py` 加一条技能引用它 | 任意 `does=''` 的技能 |
| 页面上已有的操作，说一句话打开表单 | `frontend/src/doing.ts` 登记动作名，技能写 `does='do'` | “撤销采购退货” |
| 一句话办完、点一下确认 | `services/chat/` 一个小文件，用 `items.offer` 出卡片、`items.register` 登记办理函数 | `fixes.py`、`reconcile.py` |
| AI 辅助研判匹配，程序硬校验后分级确认 | `services/` 做候选收敛与硬校验，`services/chat/` 出带风险提醒的确认卡片 | `smart_reconcile.py` + `chat/reconcile.py` |
| 问某张单现在卡在哪 | `services/chat/diagnose.py` 加一类单据 | `_purchase` |
| 收到文件自动对上单据 | `services/chat/papers.py` 的 `NAMES/ABOUT/choices/handle` | `signed.py` |
| 到时候主动找人 | 模块里写 `ready(user, now)`，由 `watch.py` 调用 | `shipping.ready` |
| 条件明确、不用人点 | `services/autopilot/` 加规则，管理员启用并指定办理人 | `statements.py` |

## 必须守住的

- 只调用页面在用的业务服务，以本人账号执行；不直接写模型，不另写一套校验，不多给权限。
- AI 只做分类、照抄原话或在限定候选集内给出建议。日期、数量、金额、项目、人员与目标 ID 必须由程序硬校验（方向、余额上限、项目范围、账号一致性与前置对账状态）；原话或候选里没有的不采用，幻觉/超额/越权项直接过滤，对不上就问，不猜。
- 说得明白的句子先用程序识别（`spoken` / `spoken_ai`），省一次分类 AI 调用，确定规则在没启用 AI 时也能用。问句和撤销不能当成办理指令。
- 会写数据的都先出卡片；卡片写清对象、数量/金额、日期、风险提醒和后果，并可对高置信无风险项与含风险项分级确认；`waiting` 判断单据或余额是否已变过，变过就作废。
- 新发起付款登记、改收款账号、发工资、签约不做成卡片或自动规则；申请人不能是批准人。已实际发生的银行流水与承兑汇票核销/认领须严格走原有 `banking`/`bills` 事务校验与「付款先对账」，AI 辅助匹配默认不静默入账，人工确认后的代付/简称映射由真实核销记录反哺规则层。
- 诊断和拒绝要说三件事：还差什么、找谁、去哪办。检查项复用页面的预检函数，不带本人看不到的金额。
- 识别文件只在唯一对得上、数量都读清时出确认卡片，否则给出页面入口；原件存为凭证。

## 做完要对上的

1. `talk.KINDS`、`RULES`、`HELP`、`chat/inbound.py` 导入登记、`chat/web.py` 快捷提问与技能的 `does` 一致；技能引用的手册章节、页面存在，手册每一节都有技能引用（`tests/test_chat_web.py` 核对）。
2. 使用手册“在企业微信里办事”的表格和内置技能条数同步更新；改完运行 `python scripts/ci/help_pages.py` 同步 `backend/apps/business/help/`。
3. 新的 AI 用途登记到 `apps/core/ai.py` 的 `PURPOSES`；前端新增会等待 AI 或批量写入的接口须登记到 `frontend/src/utils/request.ts` 的 `IMPORT_PATH`（放宽至 5 分钟超时，避免触发默认 25 秒超时）；新增业务/接口文件登记到 `scripts/ci/impact.py`；新测试文件登记到 `scripts/ci/backend_test_matrix.py`。
4. 测试至少覆盖：办成并读回业务数据、别的岗位说同一句话、问句或对不上/超额幻觉时没有留下数据、卡片发出后单据或余额变过、没启用 AI。
