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
| 一句话办完、点一下确认 | `services/chat/` 一个小文件，用 `items.offer` 出卡片、`items.register` 登记办理函数 | `fixes.py` |
| 问某张单现在卡在哪 | `services/chat/diagnose.py` 加一类单据 | `_purchase` |
| 收到文件自动对上单据 | `services/chat/papers.py` 的 `NAMES/ABOUT/choices/handle` | `signed.py` |
| 到时候主动找人 | 模块里写 `ready(user, now)`，由 `watch.py` 调用 | `shipping.ready` |
| 条件明确、不用人点 | `services/autopilot/` 加规则，管理员启用并指定办理人 | `statements.py` |

## 必须守住的

- 只调用页面在用的业务服务，以本人账号执行；不直接写模型，不另写一套校验，不多给权限。
- AI 只分类和照抄原话。日期、数量、项目、人员由程序对应；原话里没有的不采用，对不上就问，不猜。
- 说得明白的句子先用程序识别（`spoken`），省一次 AI 调用，没启用 AI 也能用。问句不能当成办理指令。
- 会写数据的都先出卡片；卡片写清对象、数量、日期和后果，`waiting` 判断单据是否已变过，变过就作废。
- 付款登记、改收款账号、工资、签约不做成卡片或规则；申请人不能是批准人。
- 诊断和拒绝要说三件事：还差什么、找谁、去哪办。检查项复用页面的预检函数，不带本人看不到的金额。
- 识别文件只在唯一对得上、数量都读清时出确认卡片，否则给出页面入口；原件存为凭证。

## 做完要对上的

1. `talk.KINDS`、`RULES`、`HELP` 和技能的 `does` 一致；技能引用的手册章节、页面存在，手册每一节都有技能引用（`tests/test_chat_web.py` 核对）。
2. 使用手册“在企业微信里办事”的表格写上怎么说、系统怎么办；改完运行 `python scripts/ci/help_pages.py`。
3. 新的 AI 用途登记到 `apps/core/ai.py` 的 `PURPOSES`；新测试文件登记到 `scripts/ci/backend_test_matrix.py`。
4. 测试至少覆盖：办成并读回业务数据、别的岗位说同一句话、对不上或缺信息时没有留下数据、卡片发出后单据变过、没启用 AI。
