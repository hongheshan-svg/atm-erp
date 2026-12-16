import io
import uuid
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone
from openpyxl import load_workbook

from apps.core import wecom
from apps.core.models import AuditLog, Company

from ..models import BankMatch, BankRecord, Entry, Item, Partner, Payment, Project, PurchaseOrder, Stock
from .test_commercial_chain import BusinessFixtures

TODAY = timezone.localdate().isoformat()


class P1AWeComSupplyTests(BusinessFixtures, TestCase):
    def setUp(self):
        self.setup_business()
        cache.clear()
        Company.objects.get_or_create(pk=1, defaults={'name': '测试自动化公司'})
        self.customer = Partner.objects.create(code='C-P1A', name='测试客户甲', kind='customer')
        self.supplier = Partner.objects.create(code='S-P1A', name='测试供应商乙', kind='supplier')
        self.project = Project.objects.create(
            code='P-P1A-01',
            name='装配线一号项目',
            customer=self.customer,
            manager=self.users['manager'],
            status='active',
            due_date=timezone.localdate() + timedelta(days=30),
        )
        self.project.members.add(self.users['member'], self.users['purchaser'])
        self.item_a = Item.objects.create(
            code='STD-001',
            name='M6内六角螺钉',
            specification='M6x20 304',
            part_type='standard',
            unit='盒',
            safety_stock=Decimal('20.000'),
        )
        self.item_b = Item.objects.create(
            code='STD-002',
            name='光电传感器',
            specification='E3Z-D61',
            part_type='standard',
            unit='只',
            safety_stock=Decimal('0.000'),
        )
        self.item_c = Item.objects.create(
            code='STD-003',
            name='气动接头',
            specification='PC8-02',
            part_type='standard',
            unit='个',
        )

    def _key(self):
        return str(uuid.uuid4())

    def _create_approved_po(self, supplier=None, project=None, lines=None, due_date=TODAY):
        supplier = supplier or self.supplier
        project = project or self.project
        lines = lines or [{'item': self.item_b.pk, 'quantity': '10', 'unit_price': '100.00'}]
        res = self.post(
            'purchaser',
            'purchases/',
            {
                'project': project.pk,
                'supplier': supplier.pk,
                'due_date': due_date,
                'lines': lines,
            },
            status=201,
        )
        po_id = res['id']
        self.post('purchaser', f'purchases/{po_id}/submit/', {})
        self.post('purchase_manager', f'purchases/{po_id}/approve/', {})
        return PurchaseOrder.objects.get(pk=po_id)

    def test_wecom_config_sso_and_nonblocking_push(self):
        # 1. 默认关闭，公开接口不泄露任何密钥
        pub = self.client.get('/api/auth/wecom/config/')
        self.assertEqual(pub.status_code, 200)
        self.assertEqual(pub.data['enabled'], False)
        self.assertNotIn('secret', pub.data)

        # 非管理员无权读写企微配置
        r_forbid = self.clients['purchaser'].get('/api/core/wecom/settings/')
        self.assertEqual(r_forbid.status_code, 403)

        # 2. 管理员配置企微并加密落库
        res = self.clients['admin'].post(
            '/api/core/wecom/settings/',
            {
                'enabled': True,
                'corp_id': 'ww_test_corp_001',
                'agent_id': '1000088',
                'secret': 'super-secret-wecom-token',
                'base_url': 'https://erp.demo.local/erp',
            },
            format='json',
            HTTP_IDEMPOTENCY_KEY=self._key(),
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertTrue(res.data['enabled'])
        self.assertTrue(res.data['secret_configured'])
        self.assertNotIn('secret', res.data)

        company = Company.objects.get(pk=1)
        self.assertTrue(company.wecom_secret_encrypted.startswith('enc:v1:'))
        self.assertNotIn('super-secret-wecom-token', company.wecom_secret_encrypted)
        self.assertEqual(wecom.decrypt_secret(company.wecom_secret_encrypted), 'super-secret-wecom-token')

        pub_on = self.client.get('/api/auth/wecom/config/?redirect_uri=https://erp.demo.local/erp/login')
        self.assertTrue(pub_on.data['enabled'])
        self.assertIn('appid=ww_test_corp_001', pub_on.data['authorize_url'])
        self.assertIn('agentid=1000088', pub_on.data['authorize_url'])

        # 3. 绑定 User.wecom_userid（唯一性校验）并通过回调换取 JWT
        pm = self.users['purchase_manager']
        upd = self.clients['admin'].patch(
            f'/api/auth/users/{pm.pk}/',
            {'wecom_userid': 'zhangsan_wc'},
            format='json',
            HTTP_IDEMPOTENCY_KEY=self._key(),
        )
        self.assertEqual(upd.status_code, 200, upd.data)
        self.assertEqual(upd.data['wecom_userid'], 'zhangsan_wc')

        dup = self.clients['admin'].patch(
            f'/api/auth/users/{self.users["purchaser"].pk}/',
            {'wecom_userid': 'zhangsan_wc'},
            format='json',
            HTTP_IDEMPOTENCY_KEY=self._key(),
        )
        self.assertEqual(dup.status_code, 400)

        def fake_http(url, payload=None, *, timeout=5):
            if 'gettoken' in url:
                return {'errcode': 0, 'access_token': 'tok_123', 'expires_in': 7200}
            if 'getuserinfo' in url:
                return (
                    {'errcode': 0, 'userid': 'zhangsan_wc'}
                    if 'good_code' in url
                    else {'errcode': 0, 'userid': 'unbound_user'}
                )
            if 'message/send' in url:
                sent_cards.append(payload)
                return {'errcode': 0, 'errmsg': 'ok'}
            raise AssertionError(f'unexpected url {url}')

        sent_cards = []
        with patch('apps.core.wecom._http_json', side_effect=fake_http):
            cb_ok = self.client.post('/api/auth/wecom/callback/', {'code': 'good_code'}, format='json')
            self.assertEqual(cb_ok.status_code, 200, cb_ok.data)
            self.assertIn('access', cb_ok.data)
            self.assertEqual(cb_ok.data['user']['id'], pm.pk)
            self.assertTrue(AuditLog.objects.filter(operation='user.wecom_login', actor=pm).exists())

            cb_unbound = self.client.post('/api/auth/wecom/callback/', {'code': 'other_code'}, format='json')
            self.assertEqual(cb_unbound.status_code, 403)

            # 4. 提交采购单在 on_commit 触发企微卡片给绑定了 wecom_userid 的采购审批人
            with self.captureOnCommitCallbacks(execute=True):
                created = self.post(
                    'purchaser',
                    'purchases/',
                    {
                        'project': self.project.pk,
                        'supplier': self.supplier.pk,
                        'due_date': TODAY,
                        'lines': [{'item': self.item_b.pk, 'quantity': '2', 'unit_price': '50.00'}],
                    },
                    status=201,
                )
                self.post('purchaser', f'purchases/{created["id"]}/submit/', {})
            self.assertTrue(
                any(
                    card['touser'] == 'zhangsan_wc' and '待审批采购单' in card['textcard']['title']
                    for card in sent_cards
                )
            )

            # 5. 一键推送工作台逾期/待批/低库存预警
            push = self.clients['admin'].post(
                '/api/business/workbench/push-reminders/',
                {},
                format='json',
                HTTP_IDEMPOTENCY_KEY=self._key(),
            )
            self.assertEqual(push.status_code, 200, push.data)
            self.assertTrue(push.data['enabled'])
            self.assertGreaterEqual(push.data['sent_cards'], 1)

        # 6. 企微网络故障绝不阻断业务审批提交
        with patch('apps.core.wecom._http_json', side_effect=OSError('network down')):
            with self.captureOnCommitCallbacks(execute=True):
                self.post('purchase_manager', f'purchases/{created["id"]}/approve/', {})
        self.assertEqual(PurchaseOrder.objects.get(pk=created['id']).status, 'approved')

    def test_price_history_safety_stock_and_replenishment_po(self):
        # 1. 先创建 2 张已批采购单（¥100 和 ¥120）与 1 张草稿（¥999 不应计入历史价）
        self._create_approved_po(lines=[{'item': self.item_b.pk, 'quantity': '5', 'unit_price': '100.00'}])
        self._create_approved_po(lines=[{'item': self.item_b.pk, 'quantity': '5', 'unit_price': '120.00'}])
        self.post(
            'purchaser',
            'purchases/',
            {
                'project': self.project.pk,
                'supplier': self.supplier.pk,
                'due_date': TODAY,
                'lines': [{'item': self.item_b.pk, 'quantity': '1', 'unit_price': '999.00'}],
            },
            status=201,
        )
        hist = self.clients['purchaser'].get(f'/api/business/items/{self.item_b.pk}/price-history/')
        self.assertEqual(hist.status_code, 200, hist.data)
        self.assertEqual(hist.data['count'], 2)
        self.assertEqual(hist.data['last_price'], '120.00')
        self.assertEqual(hist.data['min_price'], '100.00')
        self.assertEqual(hist.data['max_price'], '120.00')
        self.assertEqual(hist.data['avg_price'], '110.00')
        # 仓管无单价权限
        self.assertEqual(
            self.clients['warehouse'].get(f'/api/business/items/{self.item_b.pk}/price-history/').status_code, 403
        )

        # 2. 安全库存预警：STD-001 safety_stock=20，当前库存 0
        low = self.clients['purchaser'].get('/api/business/stocks/low-stock/')
        self.assertEqual(low.status_code, 200)
        self.assertEqual(low.data['count'], 1)
        self.assertEqual(low.data['results'][0]['item_code'], 'STD-001')
        self.assertEqual(Decimal(low.data['results'][0]['deficit']), Decimal('20.000'))

        wb = self.clients['purchaser'].get('/api/business/workbench/?bucket=low_stock')
        self.assertEqual(wb.status_code, 200)
        self.assertEqual(wb.data['low_stock']['count'], 1)

        # 3. 一键生成公共安全库存备库补货采购单（无需客户项目）
        rep = self.post(
            'purchaser',
            'purchases/replenish/',
            {
                'supplier': self.supplier.pk,
                'due_date': TODAY,
                'note': 'M6螺钉安全库存补库',
                'lines': [{'item': self.item_a.pk, 'quantity': '15', 'unit_price': '10.00'}],
            },
            status=201,
        )
        rep_po = PurchaseOrder.objects.get(pk=rep['id'])
        self.assertTrue(rep_po.project.is_stock_pool)

        # 公共备库项目不出现在默认客户项目列表和经营报表项目表中
        prj_list = self.clients['manager'].get('/api/business/projects/').data['results']
        self.assertFalse(any(p['is_stock_pool'] for p in prj_list))
        rep_data = self.clients['admin'].get('/api/business/reports/').data
        self.assertFalse(any(p['code'] == 'STOCK-POOL' for p in rep_data['results']))

        # 补库在途 15 后，低库存缺口降至 5
        low_after = self.clients['purchaser'].get('/api/business/stocks/low-stock/').data
        self.assertEqual(Decimal(low_after['results'][0]['incoming']), Decimal('15.000'))
        self.assertEqual(Decimal(low_after['results'][0]['deficit']), Decimal('5.000'))

        # 审批并收货备库 PO 后进入共享库存，且任何项目可无冲突领用
        self.post('purchaser', f'purchases/{rep_po.pk}/submit/', {})
        self.post('manager', f'purchases/{rep_po.pk}/approve/', {})
        line = rep_po.lines.get()
        self.post(
            'warehouse',
            f'purchases/{rep_po.pk}/receive/',
            {'location': '主仓', 'lines': [{'line': line.pk, 'quantity': '15'}]},
        )
        stock = Stock.objects.get(item=self.item_a, location='主仓')
        self.assertEqual(stock.quantity, Decimal('15.000'))

    def test_draft_po_add_and_remove_lines(self):
        created = self.post(
            'purchaser',
            'purchases/',
            {
                'project': self.project.pk,
                'supplier': self.supplier.pk,
                'due_date': TODAY,
                'lines': [
                    {'item': self.item_a.pk, 'quantity': '5', 'unit_price': '10.00'},
                    {'item': self.item_b.pk, 'quantity': '2', 'unit_price': '50.00'},
                ],
            },
            status=201,
        )
        po = PurchaseOrder.objects.get(pk=created['id'])
        line_a = po.lines.get(item=self.item_a)
        line_b = po.lines.get(item=self.item_b)

        # 不能清空全部明细
        self.post(
            'purchaser',
            f'purchases/{po.pk}/edit/',
            {
                'expected_updated_at': po.updated_at.isoformat(),
                'reason': '测试清空',
                'due_date': TODAY,
                'lines': [],
            },
            status=400,
        )

        # 保留并调增 line_a，移除 line_b，新增 item_c
        self.post(
            'purchaser',
            f'purchases/{po.pk}/edit/',
            {
                'expected_updated_at': po.updated_at.isoformat(),
                'reason': '换选物料并加行',
                'due_date': TODAY,
                'lines': [
                    {'id': line_a.pk, 'quantity': '8', 'unit_price': '12.00', 'due_date': TODAY},
                    {'item': self.item_c.pk, 'quantity': '10', 'unit_price': '5.00', 'due_date': TODAY},
                ],
            },
        )
        active = list(po.lines.order_by('item_id'))
        self.assertEqual(len(active), 2)
        self.assertEqual({l.item_id for l in active}, {self.item_a.pk, self.item_c.pk})
        line_b.refresh_from_db()
        self.assertTrue(line_b.is_deleted)
        log = (
            AuditLog.objects.filter(operation='purchase.edit', resource=f'purchaseorder:{po.pk}')
            .order_by('-id')
            .first()
        )
        self.assertEqual(log.detail['removed_lines'], [line_b.pk])
        self.assertEqual(len(log.detail['added_lines']), 1)

    def test_iqc_concession_acceptance_and_replacement_return_flow(self):
        # A. 让步接收折价扣款：10 件 @ ¥100 先入隔离区，再按 ¥80 让步接收
        po1 = self._create_approved_po(lines=[{'item': self.item_b.pk, 'quantity': '10', 'unit_price': '100.00'}])
        line1 = po1.lines.get()
        self.post(
            'warehouse',
            f'purchases/{po1.pk}/receive/',
            {'location': '主仓', 'lines': [{'line': line1.pk, 'quantity': '0', 'pending_quantity': '10'}]},
        )
        # 折价 >= 原价应拒绝；缺少让步原因应拒绝
        self.post(
            'warehouse',
            f'purchases/{po1.pk}/quality-accept/',
            {
                'location': '主仓',
                'lines': [
                    {'line': line1.pk, 'quantity': '10', 'concession_price': '100.00', 'concession_reason': '无折价'}
                ],
            },
            status=400,
        )
        self.post(
            'warehouse',
            f'purchases/{po1.pk}/quality-accept/',
            {'location': '主仓', 'lines': [{'line': line1.pk, 'quantity': '10', 'concession_price': '80.00'}]},
            status=400,
        )
        # 正常折价让步接收
        self.post(
            'warehouse',
            f'purchases/{po1.pk}/quality-accept/',
            {
                'location': '主仓',
                'lines': [
                    {
                        'line': line1.pk,
                        'quantity': '10',
                        'concession_price': '80.00',
                        'concession_reason': '外观轻微划痕折价让步接收',
                    }
                ],
            },
        )
        stock = Stock.objects.get(item=self.item_b, location='主仓')
        self.assertEqual(stock.quantity, Decimal('10.000'))
        self.assertEqual(stock.value, Decimal('800.00'))
        entry1 = Entry.objects.get(purchase=po1)
        self.assertEqual(entry1.amount, Decimal('1000.00'))
        self.assertEqual(entry1.credit_amount, Decimal('200.00'))

        # B. 退货要求供应商免费补发，并在原 PO 重新收货 4 件
        po2 = self._create_approved_po(lines=[{'item': self.item_c.pk, 'quantity': '10', 'unit_price': '50.00'}])
        line2 = po2.lines.get()
        self.post(
            'warehouse',
            f'purchases/{po2.pk}/receive/',
            {'location': '主仓', 'lines': [{'line': line2.pk, 'quantity': '10'}]},
        )
        po2.refresh_from_db()
        self.assertEqual(po2.status, 'received')
        receipt_move = line2.stockmove_set.get(kind='receipt')
        # 退 4 件并勾选要求补发
        self.post(
            'warehouse',
            f'moves/{receipt_move.pk}/return-purchase/',
            {'quantity': '4', 'reason': '螺纹不良退回补发', 'replace_expected': True},
        )
        po2.refresh_from_db()
        line2.refresh_from_db()
        entry2 = Entry.objects.get(purchase=po2)
        self.assertEqual(po2.status, 'partial')
        self.assertEqual(line2.returned_quantity, Decimal('4.000'))
        self.assertEqual(line2.replace_quantity, Decimal('4.000'))
        self.assertEqual(entry2.credit_amount, Decimal('200.00'))

        # 供应商补发 2 件收货 + 剩余 2 件供应商无法补发改为取消余量（验证不重复冲减应付！）
        self.post(
            'warehouse',
            f'purchases/{po2.pk}/receive/',
            {'location': '主仓', 'lines': [{'line': line2.pk, 'quantity': '2'}]},
        )
        entry2.refresh_from_db()
        self.assertEqual(entry2.credit_amount, Decimal('100.00'))
        self.post(
            'purchaser',
            f'purchases/{po2.pk}/cancel-remainder/',
            {'reason': '剩余2件不再补发按扣款结案'},
        )
        po2.refresh_from_db()
        entry2.refresh_from_db()
        self.assertEqual(po2.status, 'received')
        # 10*50=500，退4件贷200，补收2件回冲100，取消2件待补发不重复扣款 -> 最终贷项 100，净应付 400（与实际净收 8*50=400 完全一致！）
        self.assertEqual(entry2.credit_amount, Decimal('100.00'))

        # C. 供应商月度对账：收退货明细导出（2 个工作表）+ 银行汇总出账一次批量核销 2 笔应付对账单
        month_str = date.today().strftime('%Y-%m')
        monthly = self.clients['finance'].get(
            f'/api/business/reconciliations/supplier-monthly/?supplier={self.supplier.pk}&month={month_str}'
        )
        self.assertEqual(monthly.status_code, 200, monthly.data)
        # po1 净收 800 + po2 净收 400 = 1200.00
        self.assertEqual(monthly.data['totals']['closing'], '1200.00')

        xlsx_resp = self.clients['purchaser'].get(
            f'/api/business/reconciliations/supplier-monthly/?supplier={self.supplier.pk}&month={month_str}&file_format=xlsx&detail=true'
        )
        self.assertEqual(xlsx_resp.status_code, 200)
        wb = load_workbook(io.BytesIO(xlsx_resp.content))
        self.assertEqual(wb.sheetnames, ['月度汇总', '收退货明细'])
        detail_rows = list(wb['收退货明细'].iter_rows(values_only=True))
        self.assertGreaterEqual(
            len(detail_rows), 5
        )  # header + 1 receipt(po1) + 1 receipt + 1 return + 1 repl receipt(po2)

        # 采购完成对账后，月度确认生成 2 张已确认对账单
        self.check_month(month_str)
        conf = self.post(
            'finance',
            'reconciliations/supplier-monthly/',
            {
                'supplier': self.supplier.pk,
                'month': month_str,
                'expected_snapshot': monthly.data['snapshot_hash'],
                'counterparty_balance': '1200.00',
                'reason': '月底对账无差异',
            },
        )
        rec_ids = conf['reconciliations']
        self.assertEqual(len(rec_ids), 2)

        # 登记一笔 ¥1200 银行对公汇总出账，超额尝试应整批回滚，足额则一次原子付款并核销 2 笔应付
        bank = self.post(
            'finance',
            'bank-records/',
            {
                'amount': '-1200.00',
                'date': TODAY,
                'account': '招行基本户',
                'reference': 'CMB-BATCH-001',
                'counterparty': self.supplier.name,
                'reason': '汇总支付月结货款',
            },
            status=201,
        )
        self.post(
            'finance',
            f'bank-records/{bank["id"]}/batch-match/',
            {
                'items': [
                    {'reconciliation': rec_ids[0], 'amount': '800.00'},
                    {'reconciliation': rec_ids[1], 'amount': '500.00'},
                ],
                'reason': '超额测试',
            },
            status=409,
        )
        self.assertEqual(Payment.objects.filter(entry__in=[entry1, entry2]).count(), 0)
        self.assertEqual(BankMatch.objects.filter(bank_id=bank['id']).count(), 0)

        batch_res = self.post(
            'finance',
            f'bank-records/{bank["id"]}/batch-match/',
            {
                'items': [{'reconciliation': rec_ids[0]}, {'reconciliation': rec_ids[1]}],
                'reason': '汇总打款一次核销两笔月结应付',
            },
        )
        self.assertEqual(batch_res['count'], 2)
        self.assertEqual(batch_res['total_amount'], '1200.00')
        bank_after = self.clients['finance'].get(f'/api/business/bank-records/{bank["id"]}/').data
        self.assertEqual(bank_after['remaining_amount'], '0.00')
        self.assertEqual(Payment.objects.filter(entry__in=[entry1, entry2]).count(), 2)
        self.assertEqual(BankMatch.objects.filter(bank_id=bank['id']).count(), 2)
        # 防止同一笔银行流水被重复核销
        self.assertEqual(BankRecord.objects.get(pk=bank['id']).matches.count(), 2)
