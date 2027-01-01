"""权限口径一致性：同一张单据在详情、时间线、评论与 @提醒 里的读取范围一致，金额按单据所属项目脱敏。

依据 docs/ROLE_RESPONSIBILITIES.md 与 docs/OPERATIONAL_HARDENING.md：兼岗不扩大另一岗位的数据范围；
凭证、全员考勤核对只给财务、人事、管理员或获授权的总经理；公司类报销由人事行政与财务审批；
公共备库项目只为补库采购开放给项目经理，不开放项目维护、预算与成本。
"""

import csv
import io
import uuid
from decimal import Decimal

from django.test import TestCase
from django.urls import get_resolver
from django.urls.resolvers import URLPattern, URLResolver
from django.utils import timezone

from apps.business.models import BOMLine, Entry, ExpenseClaim, HRRequest, Project, PurchaseOrder, StockMove, Task
from apps.core.models import AuditLog
from apps.core.permissions import RolePermission

from .test_commercial_chain import TODAY
from .test_money_scope import MoneyScopeFixtures

# 审计详情里不能让看不到金额的人看到的键（含嵌套）。
MONEY_KEYS = {
    'amount',
    'unit_price',
    'before_price',
    'after_price',
    'budget_check',
    'price_overruns',
    'estimate',
    'estimate_before',
    'materials',
    'labor',
    'expenses',
    'payable',
    'before_payable',
    'after_payable',
    'receivables',
}


def keys_in(value):
    if isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from keys_in(item)
    elif isinstance(value, list):
        for item in value:
            yield from keys_in(item)


class PermissionScopeTests(MoneyScopeFixtures, TestCase):
    def timeline(self, role, resource):
        return self.clients[role].get('/api/core/audit/timeline/', {'resource': resource})

    def comments(self, role, resource):
        return self.clients[role].get('/api/core/comments/', {'resource': resource})

    def grant_reports(self, user):
        user.management_reports = True
        user.save(update_fields=['management_reports'])

    def readable_resources(self):
        """有详情接口的单据：(审计资源名, 主键, 详情路径)。"""
        receipt = StockMove.objects.filter(project=self.other, kind='receipt').first()
        own_receipt = StockMove.objects.filter(project=self.own, kind='receipt').first()
        other_task = Task.objects.filter(project=self.other).first()
        other_line = BOMLine.objects.filter(project=self.other).first()
        payable = Entry.objects.get(purchase=self.approved)
        hr_request = HRRequest.objects.create(
            applicant=self.users['member'],
            approver=self.users['hr_admin'],
            category='leave',
            leave_type='annual',
            start_date=timezone.localdate(),
            end_date=timezone.localdate(),
            duration_days=Decimal('1.0'),
            reason='年假',
            code='HR-SCOPE-1',
        )
        rows = [
            ('project', self.own.pk, 'projects'),
            ('project', self.other.pk, 'projects'),
            ('salesorder', self.sale_id, 'sales'),
            ('salesorder', self.own.sale.pk, 'sales'),
            ('purchaseorder', self.approved.pk, 'purchases'),
            ('purchaseorder', self.own_approved.pk, 'purchases'),
            ('entry', payable.pk, 'entries'),
            ('reconciliation', self.statement, 'reconciliations'),
            ('stockmove', receipt.pk, 'moves'),
            ('stockmove', own_receipt.pk, 'moves'),
            ('stock', receipt.stock_id, 'stocks'),
            ('task', other_task.pk, 'tasks'),
            ('bomline', other_line.pk, 'bom'),
            ('item', self.item.pk, 'items'),
            ('partner', self.customer.pk, 'partners'),
            ('partner', self.supplier.pk, 'partners'),
            ('hrrequest', hr_request.pk, 'hr-requests'),
        ]
        return rows

    def test_timeline_and_comments_follow_the_detail_scope_for_every_role(self):
        """时间线与评论不另写范围：任何岗位（含兼岗）能打开详情才能看，打不开详情就看不到。"""
        resources = self.readable_resources()
        mismatches = []
        combos = [(role, ()) for role in self.users] + [
            ('manager', ('warehouse',)),
            ('manager', ('purchaser',)),
            ('manager', ('finance',)),
            ('member', ('mechanical_engineer',)),
        ]
        for role, extras in combos:
            user = self.users[role]
            user.additional_roles = list(extras)
            user.save(update_fields=['additional_roles'])
            for model_name, pk, path in resources:
                detail = self.clients[role].get(f'/api/business/{path}/{pk}/').status_code == 200
                resource = f'{model_name}:{pk}'
                timeline = self.timeline(role, resource).status_code == 200
                comments = self.comments(role, resource).status_code == 200
                if not detail == timeline == comments:
                    mismatches.append(f'{role}+{extras} {resource}: 详情 {detail} 时间线 {timeline} 评论 {comments}')
            user.additional_roles = []
            user.save(update_fields=['additional_roles'])
        self.assertEqual(mismatches, [])

    def test_previous_scope_drift_is_closed(self):
        """评审发现的越界：经理兼仓管看其他项目对账、工程师看库存流水、仓管看纯客户、销售经理看物料。"""
        receipt = StockMove.objects.filter(project=self.other, kind='receipt').first()
        self.act_as('warehouse')
        self.assertEqual(self.timeline('manager', f'reconciliation:{self.statement}').status_code, 403)
        self.assertEqual(self.timeline('manager', f'stockmove:{receipt.pk}').status_code, 200)
        self.assertEqual(self.timeline('mechanical_engineer', f'stockmove:{receipt.pk}').status_code, 403)
        self.assertEqual(self.timeline('warehouse', f'partner:{self.customer.pk}').status_code, 403)
        self.assertEqual(self.timeline('sales_manager', f'item:{self.item.pk}').status_code, 403)
        self.assertEqual(self.timeline('finance', f'reconciliation:{self.statement}').status_code, 200)
        # 看不到单据的人不能被 @：提交时整条评论被拒绝。
        response = self.clients['finance'].post(
            '/api/core/comments/',
            {
                'resource': f'reconciliation:{self.statement}',
                'body': '请确认预付',
                'mentions': [self.users['mechanical_engineer'].pk],
            },
            format='json',
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
        )
        self.assertEqual(response.status_code, 400, response.data)

    def test_expense_claim_and_hr_request_timelines_follow_their_lists(self):
        member, outsider = self.users['member'], self.outsider
        company = self.post(
            'member',
            'expense-claims/',
            {'category': 'office', 'expense_date': TODAY, 'amount': '88.00', 'title': '打印纸', 'submit': True},
            status=201,
        )['id']
        other_claim = ExpenseClaim.objects.create(
            code='BX-OTHER-1',
            applicant=outsider,
            project=self.other,
            category='travel',
            expense_date=timezone.localdate(),
            amount=Decimal('120.00'),
            title='外部项目差旅',
            status='submitted',
        )
        AuditLog.objects.create(
            actor=outsider, operation='expenseclaim.create', resource=f'expenseclaim:{other_claim.pk}'
        )
        self.assertEqual(self.timeline('manager', f'expenseclaim:{company}').status_code, 403)
        self.assertEqual(self.timeline('manager', f'expenseclaim:{other_claim.pk}').status_code, 403)
        self.assertEqual(self.timeline('hr_admin', f'expenseclaim:{company}').status_code, 200)
        self.assertEqual(self.timeline('finance', f'expenseclaim:{other_claim.pk}').status_code, 200)
        self.assertEqual(self.timeline('member', f'expenseclaim:{company}').status_code, 200)

        leave = HRRequest.objects.create(
            applicant=member,
            approver=self.users['hr_admin'],
            category='leave',
            leave_type='annual',
            start_date=timezone.localdate(),
            end_date=timezone.localdate(),
            duration_days=Decimal('1.0'),
            reason='年假',
            code='HR-SCOPE-2',
        )
        # 审批人岗位不等于能看全员申请：销售经理只看本人提交或指定本人审批的申请。
        self.assertEqual(self.timeline('sales_manager', f'hrrequest:{leave.pk}').status_code, 403)
        self.assertEqual(self.timeline('hr_admin', f'hrrequest:{leave.pk}').status_code, 200)
        self.assertEqual(self.timeline('member', f'hrrequest:{leave.pk}').status_code, 200)

    def test_timeline_money_follows_the_resource_project(self):
        own_budget = self.own.budget_revision
        self.post(
            'manager',
            f'projects/{self.own.pk}/budget/',
            {
                'materials': '3000.00',
                'labor': '2000.00',
                'expenses': '500.00',
                'expected_revision': own_budget,
                'reason': '首版预算',
            },
        )
        member_view = self.timeline('member', f'project:{self.own.pk}').data['results']
        budget = next(row for row in member_view if row['operation'] == 'project.budget')
        self.assertEqual(budget['detail'].get('reason'), '首版预算')
        self.assertFalse(MONEY_KEYS & set(keys_in(budget['detail'])), budget['detail'])
        manager_view = self.timeline('manager', f'project:{self.own.pk}').data['results']
        budget = next(row for row in manager_view if row['operation'] == 'project.budget')
        self.assertEqual(budget['detail']['after']['materials'], '3000.00')

        # 经理兼仓管：仓管岗位能看其他项目的采购单时间线，但单价、预算核对只按经理本人的项目范围给。
        self.act_as('warehouse')
        rows = self.timeline('manager', f'purchaseorder:{self.approved.pk}').data['results']
        self.assertTrue(rows)
        leaked = [row['operation'] for row in rows if MONEY_KEYS & set(keys_in(row['detail']))]
        self.assertEqual(leaked, [])
        finance_rows = self.timeline('finance', f'purchaseorder:{self.approved.pk}').data['results']
        self.assertTrue(any(MONEY_KEYS & set(keys_in(row['detail'])) for row in finance_rows))

        # 非参与项目的已签约销售单：项目经理看不到该销售单，时间线同样拒绝。
        self.assertEqual(self.timeline('manager', f'salesorder:{self.sale_id}').status_code, 403)
        admin_quote = next(
            row
            for row in self.timeline('admin', f'salesorder:{self.sale_id}').data['results']
            if row['operation'] == 'sale.quote'
        )
        self.assertEqual(admin_quote['detail']['after'], '20000.00')

    def test_material_tracking_prices_follow_each_project(self):
        self.act_as('warehouse')
        rows = self.fetch('material-tracking/', {'page_size': 200}).data['results']
        by_project = {}
        for row in rows:
            by_project.setdefault(row['project'], []).append(row)
        self.assertIn(self.other.pk, by_project)
        self.assertIn(self.own.pk, by_project)
        for row in by_project[self.other.pk]:
            self.assertIn('purchase_codes', row)
            self.assertNotIn('unit_prices', row)
            self.assertNotIn('amount', row)
        self.assertTrue(any('unit_prices' in row for row in by_project[self.own.pk]))

        response = self.fetch('material-tracking/export/', {'file_format': 'csv'})
        self.assertEqual(response.status_code, 200)
        exported = list(csv.DictReader(io.StringIO(response.content.decode('utf-8-sig'))))
        other_rows = [row for row in exported if row['项目号'] == self.other.code]
        own_rows = [row for row in exported if row['项目号'] == self.own.code]
        self.assertTrue(other_rows and own_rows)
        self.assertTrue(all(row['单价'] == '' for row in other_rows))
        self.assertTrue(any(row['单价'] for row in own_rows))

    def test_vouchers_need_finance_or_reports_grant(self):
        params = {'start': TODAY, 'end': timezone.localdate().isoformat()}
        self.get('manager', 'vouchers/', params, status=403)
        self.get('manager', 'vouchers/accounts/', status=403)
        self.act_as('warehouse', 'purchaser')
        self.get('manager', 'vouchers/', params, status=403)
        self.get('finance', 'vouchers/', params)
        self.get('admin', 'vouchers/accounts/')
        self.grant_reports(self.manager)
        self.get('manager', 'vouchers/', params)
        self.get('manager', 'vouchers/accounts/')

    def test_attendance_compare_follows_attendance_ledger_readers(self):
        month = timezone.localdate().strftime('%Y-%m')
        self.get('manager', 'time/attendance-compare/', {'month': month}, status=403)
        for role in ('hr_admin', 'finance', 'admin'):
            self.get(role, 'time/attendance-compare/', {'month': month})
        self.grant_reports(self.manager)
        rows = self.get('manager', 'time/attendance-compare/', {'month': month})['results']
        # 全员口径：其他项目经理的工时也计入，不按本人项目截断。
        outsider = next(row for row in rows if row['employee'] == self.outsider.pk)
        self.assertEqual(Decimal(outsider['project_hours']), Decimal('2'))

    def test_company_claims_are_approved_by_hr_or_finance_not_project_managers(self):
        company = self.post(
            'member',
            'expense-claims/',
            {'category': 'office', 'expense_date': TODAY, 'amount': '66.00', 'title': '文具', 'submit': True},
            status=201,
        )['id']
        project_claim = self.post(
            'member',
            'expense-claims/',
            {
                'category': 'travel',
                'project': self.own.pk,
                'expense_date': TODAY,
                'amount': '200.00',
                'title': '现场差旅',
                'submit': True,
            },
            status=201,
        )['id']
        listed = {row['id'] for row in self.get('manager', 'expense-claims/', {'page_size': 200})['results']}
        self.assertNotIn(company, listed)
        self.assertIn(project_claim, listed)
        response = self.clients['manager'].post(
            f'/api/business/expense-claims/{company}/approve/',
            {'note': '同意'},
            format='json',
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
        )
        self.assertIn(response.status_code, {403, 404})
        self.post('manager', f'expense-claims/{project_claim}/approve/', {'note': '核对属实'})
        hr_rows = {row['id']: row for row in self.get('hr_admin', 'expense-claims/', {'page_size': 200})['results']}
        self.assertTrue(hr_rows[company]['can_approve'])
        self.post('hr_admin', f'expense-claims/{company}/approve/', {'note': '同意'})

    def test_stock_pool_is_open_to_managers_only_for_purchase_work(self):
        from apps.business.services.supply import ensure_stock_pool

        pool = ensure_stock_pool(self.users['admin'])
        self.assertNotEqual(pool.manager_id, self.manager.pk)
        created = self.post(
            'purchaser',
            'purchases/replenish/',
            {
                'supplier': self.supplier.pk,
                'due_date': TODAY,
                'note': '安全库存补库',
                'lines': [{'item': self.item.pk, 'quantity': '4', 'unit_price': '25.00'}],
            },
            status=201,
        )
        po = PurchaseOrder.objects.get(pk=created['id'])
        self.assertEqual(po.project_id, pool.pk)
        self.post('purchaser', f'purchases/{po.pk}/submit/', {})
        detail = self.get('manager', f'purchases/{po.pk}/')
        self.assertTrue(detail['can_approve'])
        self.assertEqual(self.timeline('manager', f'purchaseorder:{po.pk}').status_code, 200)

        # 备库项目本身：维护、预算、成本、财务汇总、任务都不向非负责经理开放。
        self.assertEqual(self.fetch(f'projects/{pool.pk}/').status_code, 404)
        for path in ('cost/', 'cost-analysis/', 'finance-summary/'):
            self.assertIn(self.fetch(f'projects/{pool.pk}/{path}').status_code, {403, 404}, path)
        response = self.clients['manager'].post(
            f'/api/business/projects/{pool.pk}/budget/',
            {
                'materials': '1.00',
                'labor': '0.00',
                'expenses': '0.00',
                'expected_revision': pool.budget_revision,
                'reason': '越权',
            },
            format='json',
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
        )
        self.assertIn(response.status_code, {403, 404})
        self.assertEqual(self.timeline('manager', f'project:{pool.pk}').status_code, 403)
        self.assertEqual(Project.objects.get(pk=pool.pk).budget_revision, pool.budget_revision)

        # 补库采购的批准与预付款核准仍由经理办理。
        self.post('manager', f'purchases/{po.pk}/approve/', {})
        payable = Entry.objects.get(purchase=po)
        statement = self.post(
            'purchase_manager',
            'reconciliations/',
            {
                'entry': payable.pk,
                'kind': 'prepayment',
                'counterparty_balance': '100.00',
                'approved_amount': '30.00',
                'basis': '补库合同预付30%',
                'reason': '补库预付申请',
            },
            status=201,
        )['id']
        listed = {row['id'] for row in self.get('manager', 'reconciliations/', {'page_size': 200})['results']}
        self.assertIn(statement, listed)
        workbench = self.get('manager', 'workbench/')
        self.assertIn(statement, [row['id'] for row in workbench.get('prepayments', {}).get('results', [])])
        self.post('manager', f'reconciliations/{statement}/confirm/', {'reason': '按合同确认'})


# 只靠服务层自行鉴权（IsAuthenticated）或无需登录的接口：新增接口须用 RolePermission，确需例外时在此登记并说明。
SERVICE_CHECKED = {
    'apps.accounts.api.MeView',  # 本人资料
    'apps.accounts.api.PasswordView',  # 本人改密
    'apps.business.api.bom.RevisionChangeView',
    'apps.business.api.material_tracking.MaterialTrackingExportView',
    'apps.business.api.material_tracking.MaterialTrackingView',
    'apps.business.api.material_tracking.StockSummaryView',
    'apps.business.api.procurement.InquiryActionView',
    'apps.business.api.procurement.InquiryDetailView',
    'apps.business.api.procurement.InquiryView',
    'apps.business.api.procurement.PriceAgreementRemoveView',
    'apps.business.api.procurement.PriceAgreementView',
    'apps.business.api.procurement.ProcurementRuleView',
    'apps.business.api.procurement.SupplierScorecardView',
    'apps.business.api.unit_templates.QuoteCostRollupView',
    'apps.business.api.unit_templates.SaleEstimateBOMSaveView',
    'apps.business.api.unit_templates.UnitTemplateDetailView',
    'apps.business.api.unit_templates.UnitTemplateListView',
    'apps.business.api.vouchers.VoucherAccountView',
    'apps.business.api.vouchers.VoucherView',
    'apps.business.reports.ReportsView',
    'apps.business.workbench.WorkbenchView',
    'apps.core.setup.SetupView',
}
PUBLIC = {
    'apps.accounts.api.LoginView',
    'apps.accounts.api.LogoutView',
    'apps.accounts.api.RefreshView',
    'apps.accounts.api.WeComCallbackView',
    'apps.accounts.api.WeComConfigView',
    'apps.core.backups.BackupDownloadView',  # 一次性签名链接
    'apps.core.ota.AgentView',  # 升级代理以独立令牌鉴权
    'apps.core.views.health',
}
# 窄岗位账号（只做人事行政、只做销售）读得到的无参数接口。新增接口对它们可读时须确认属于其职责后再更新。
NARROW_ROLE_ROUTES = {
    'hr_admin': {
        # 行政人事审批非项目报销，待批清单只列本人能批的。
        'api/business/batch-approvals/',
        'api/business/partners/',
        # 可维护供应商档案，要能看到并撤回自己登记的收款账号改动。
        'api/business/partner-bank-changes/',
        'api/business/partners/export/',
        'api/business/partners/import-schema/',
        'api/business/partners/import-template/',
        'api/business/partners/supplement-template/',
        'api/auth/directory/',
        'api/auth/me/',
        # 只返回本人提交或批过的单据。
        'api/business/approval-progress/',
        'api/auth/preferences/',
        'api/auth/wecom/config/',
        'api/business/documents/',
        'api/business/documents/export/',
        'api/business/expense-claims/',
        'api/business/agents/suggestions/',
        'api/business/assistant/',  # 只返回本人的对话和卡片
        'api/business/assistant/skills/',  # 只列本岗位可用的
        'api/business/auto-records/',  # 只返回以本人名义自动办的
        'api/business/ask/',
        'api/business/inbox/entries/',
        'api/business/inbox/files/',
        'api/business/inbox/folders/',
        'api/business/hr-attendance/',
        'api/business/hr-attendance/template/',
        'api/business/hr-compensation/',
        'api/business/hr-payroll/',
        'api/business/hr-quotas/',
        'api/business/hr-requests/',
        'api/business/hr-requests/approvers/',
        'api/business/hr-requests/export/',
        'api/business/hr-requests/monthly-summary/',
        'api/business/hr/my-overview/',
        'api/business/search/',
        'api/business/time/attendance-compare/',
        'api/business/workbench/',
        'api/business/workbench/exceptions/',
        'api/core/comments/mentions/',
        'api/core/company/',
        'api/health/',
    },
    'sales_manager': {
        'api/auth/directory/',
        'api/auth/me/',
        # 只返回本人提交或批过的单据。
        'api/business/approval-progress/',
        'api/auth/preferences/',
        'api/auth/wecom/config/',
        'api/business/agents/suggestions/',
        'api/business/assistant/',  # 只返回本人的对话和卡片
        'api/business/assistant/skills/',  # 只列本岗位可用的
        'api/business/auto-records/',  # 只返回以本人名义自动办的
        'api/business/ask/',
        'api/business/inbox/entries/',
        'api/business/inbox/files/',
        'api/business/inbox/folders/',
        'api/business/mail/',
        'api/business/sales/read-contract/',
        'api/business/deliveries/ledger/',
        'api/business/delivery-notes/',
        'api/business/documents/',
        'api/business/documents/export/',
        'api/business/expense-claims/',
        'api/business/hr-requests/',
        'api/business/hr-requests/approvers/',
        'api/business/hr-requests/export/',
        'api/business/hr/my-overview/',
        'api/business/invoices/',
        'api/business/partners/',
        'api/business/partners/export/',
        'api/business/partners/import-schema/',
        'api/business/partners/import-template/',
        'api/business/sales/',
        'api/business/sales/customer-reconciliation/',
        'api/business/sales/export/',
        'api/business/sales/import-schema/',
        'api/business/sales/import-template/',
        'api/business/search/',
        'api/business/unit-templates/',
        'api/business/workbench/',
        'api/business/workbench/exceptions/',
        'api/core/comments/mentions/',
        'api/core/company/',
        'api/health/',
    },
}


def api_routes():
    def walk(patterns, prefix=''):
        for pattern in patterns:
            if isinstance(pattern, URLResolver):
                yield from walk(pattern.url_patterns, prefix + str(pattern.pattern))
            elif isinstance(pattern, URLPattern):
                yield prefix + str(pattern.pattern), pattern.callback

    return [(route, callback) for route, callback in walk(get_resolver().url_patterns) if route.startswith('api/')]


class RouteGuardTests(MoneyScopeFixtures, TestCase):
    def test_every_api_view_declares_role_permission_or_is_listed(self):
        unlisted = set()
        for route, callback in api_routes():
            view = getattr(callback, 'cls', None) or getattr(callback, 'view_class', None)
            name = f'{view.__module__}.{view.__name__}' if view else f'{callback.__module__}.{callback.__name__}'
            classes = tuple(getattr(view, 'permission_classes', ()) or ())
            if any(issubclass(cls, RolePermission) for cls in classes):
                self.assertNotIn(name, SERVICE_CHECKED | PUBLIC, f'{name} 已用 RolePermission，请从例外清单删除')
                continue
            if name not in SERVICE_CHECKED | PUBLIC:
                unlisted.add(f'{name} ({route})')
        self.assertEqual(unlisted, set(), '新接口须声明 RolePermission（read_roles/write_roles）')

    def test_narrow_roles_only_reach_their_own_routes(self):
        routes = sorted(
            {
                route.replace('^', '').replace('$', '')
                for route, _ in api_routes()
                if '<' not in route and '(?P' not in route
            }
        )
        routes = [route for route in routes if '\\.' not in route]
        skip = {'api/auth/logout/', 'api/auth/login/', 'api/auth/refresh/', 'api/auth/wecom/callback/'}
        params = {
            'month': timezone.localdate().strftime('%Y-%m'),
            'start': self.today,
            'end': self.today,
            'page_size': 5,
        }
        for role, expected in NARROW_ROLE_ROUTES.items():
            reachable = {
                route
                for route in routes
                if route not in skip and self.clients[role].get('/' + route, params).status_code == 200
            }
            self.assertEqual(reachable - expected, set(), f'{role} 新增可读接口，请核对岗位职责')
            self.assertEqual(expected - reachable, set(), f'{role} 失去原有接口，请核对')
