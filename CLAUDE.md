# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

# 项目约束

遵循根目录 [AGENTS.md](AGENTS.md) 的项目约束和协作约定。当前系统只维护 Lean ERP，旧架构文档不作为现行要求。使用当前客户端已有工具，直接读取[仓库技能](skills/lean-erp-validation/SKILL.md)中与本次业务相关的检查。纯说明和静态样式沿用根目录的验证边界。

按用户目标选用[任务提示词示例](skills/lean-erp-validation/references/task-prompts.md)。排查时说明复现条件和能排除的原因。实施时保存原始业务关联，并以实际读回结果验证。接续其他客户端的工作时，先检查本地差异和已有证据，区分已完成的改动与未执行的部署。

## 常用命令速查

后端测试使用 `config.test_settings`，必须显式提供独立库的 `PG_TEST_HOST`、`PG_TEST_USER`、`PG_TEST_PASSWORD`（可选 `PG_TEST_PORT`），不读取 `DB_*`；`SECRET_KEY` 由测试设置自带默认值，无需提供（`config.settings` 本身要求至少 32 字符）。测试设置用本地内存缓存代替 Redis，并关闭导出、导入和普通接口（`user`）限流，登录、刷新令牌、改密码的限流仍按生产速率生效：

```bash
# 在 backend/ 下运行单个测试模块、类或用例（Django 测试标签）
python manage.py test apps.business.tests.test_inventory --noinput --settings=config.test_settings
python manage.py test apps.business.tests.test_document_reversal.ReceiptReversalTests.test_one_receipt_is_reversed_and_received_again --noinput --settings=config.test_settings

# 在仓库根目录运行静态检查（矩阵登记校验、Ruff check/format、manage.py check、迁移检查）
# 需设 DJANGO_SETTINGS_MODULE=config.test_settings 和 PG_TEST_*（与 CI 一致）；否则 manage.py 默认用 config.settings，会要求至少 32 字符的 SECRET_KEY
python run_all_tests.py --stage checks
python run_all_tests.py --stage business --plan-only   # 只打印阶段命令；后端阶段为 platform/business/concurrency

# 在 frontend/ 下
npm run lint && npm run typecheck
npm run test -- src/modules/milestones.spec.ts            # 单个 Vitest 文件
E2E_BASE_URL=... E2E_ADMIN_PASSWORD=... npm run test:e2e -- e2e/project-milestones.spec.ts --project=desktop
```

- 模块 → 测试的映射只维护在 `scripts/ci/backend_test_matrix.py` 的 `MODULE_TESTS`/`TARGETS`；新增 `test_*.py` 必须登记，否则 checks 阶段的 `validate_coverage` 会失败。
- Playwright 没有设置 `E2E_BASE_URL`、`E2E_ADMIN_PASSWORD` 会直接报错，只能指向隔离测试安装。
- 本地联调：后端 `APP_ENVIRONMENT=development python manage.py runserver 127.0.0.1:18301`，前端 `npm run dev`（`127.0.0.1:18310/erp/`，代理到 18301）。
- 发版：在 `chore/release-vX.Y.Z` 分支同步改 `backend/apps/core/version.py`、`frontend/package.json` 与 `package-lock.json`，按 `docs/releases/TEMPLATE.md` 写 `docs/releases/vX.Y.Z.md`（保留底部 Installation/Documentation 区块）→ PR 合并 main → 在 main 上打 `vX.Y.Z` tag 并 push，Release 工作流强制 `suite=release` 后发布。默认只递增补丁号。

## 架构要点

- 后端请求路径：`business/urls.py` → `business/api/<领域>.py`（DRF 视图、权限、范围过滤）→ `business/services/<领域>.py`（状态校验、加锁事务、ActionReceipt 去重）→ `business/models/<领域>.py`（按领域分文件，统一从 `apps.business.models` 导入；`BaseModel` 提供审计和软删除）。跨领域的写入逻辑放在 services，不写在视图或序列化器里。
- 业务写动作的幂等链路：前端 `src/api/index.ts` 为每次动作带上 `Idempotency-Key` 请求头 → services 调用 `apps/core/actions.py` 的 `perform(actor, key, operation, payload, authorize, execute)`，在同一事务里重新取用户、授权、写 `ActionReceipt`，再执行业务写入。新增写动作沿用这条链路，不自行实现去重。
- `apps/core` 放跨领域基础设施：`models.py`（`BaseModel`、`CodeRule`、`ActionReceipt`）、`permissions.py`、`periods.py`（期间锁与写入锁）、`schema_guard.py`（拒绝旧表或旧迁移）、`ota.py`、`version.py`。
- 权限按用户所有角色的并集判断，统一走 `apps/core/permissions.py` 的 `has_role`/`PermissionMixin`。前端导航和动作按钮只做展示层过滤，必须与后端角色一致。
- 前端：`src/business.ts` 用 `owners` 表把资源名（如 `tasks`、`stocks`、`bank-records`）分发到 `src/modules/<领域>.ts`（列、表单、动作定义），新增资源要在这里登记。HTTP 请求一律经过 `src/api/` 和 `src/utils/request.ts`。
- CI 按影响范围挑选测试：`scripts/ci/impact.py`（共享核心文件走其中的 `SHARED_PATHS` 映射）、`select_suites.py` 计算要跑的模块，发版本强制发版验证，由 `release_gate.py` 核验能否复用同一代码树的结果。详见 `docs/CI_OPERATIONS.md`。
