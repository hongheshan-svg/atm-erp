"""自定义审批流程测试：覆盖设置校验、严格逐级流转、防越级、在途快照隔离、指定人员及多单据闭环。"""

from django.test import TestCase

from apps.business.models import ApprovalInstance, ExpenseClaim, LogisticsExpense, PurchaseOrder, Reconciliation

from .test_commercial_chain import TODAY, BusinessFixtures, freeze_today


class ApprovalFlowsTests(BusinessFixtures, TestCase):
    def setUp(self):
        self.enterContext(freeze_today())
        self.setup_business()
        self.project = self.active_project()

    def save_flows(self, flows, role='admin', status=200):
        return self.post(role, 'procurement-rules/', {'approval_flows': flows}, status=status)

    def test_settings_metadata_and_validation_reject_admin_and_invalid_configs(self):
        meta = self.get('admin', 'procurement-rules/')['flow_meta']
        keys = [item['key'] for item in meta]
        self.assertEqual(
            keys,
            [
                'purchase',
                'supplier_reconciliation',
                'prepayment',
                'logistics_expense',
                'expense_claim_project',
                'expense_claim_company',
                'boss_approval',
                'payroll',
            ],
        )
        # 纯管理员不可出现在任何流程的候选岗位或候选人员中。
        for item in meta:
            self.assertNotIn('admin', [r['code'] for r in item['domain_roles']])
            self.assertNotIn('admin', [u['username'] for u in item['eligible_users']])

        # 拒绝纯管理员角色与纯管理员用户 ID。
        self.save_flows(
            {
                'purchase': {
                    'strict_order': True,
                    'steps': [{'label': '管理员批', 'mode': 'role', 'roles': ['admin'], 'user_ids': []}],
                }
            },
            status=400,
        )
        self.save_flows(
            {
                'purchase': {
                    'strict_order': True,
                    'steps': [
                        {'label': '指定管理员', 'mode': 'user', 'roles': [], 'user_ids': [self.users['admin'].pk]}
                    ],
                }
            },
            status=400,
        )
        # 拒绝全部节点都带金额门槛（无基础全量必审节点）。
        self.save_flows(
            {
                'purchase': {
                    'strict_order': True,
                    'steps': [
                        {
                            'label': '仅超额批',
                            'mode': 'role',
                            'roles': ['purchase_manager'],
                            'user_ids': [],
                            'min_amount': '1000.00',
                        }
                    ],
                }
            },
            status=400,
        )
        # 非管理员/总经理禁止修改。
        self.save_flows({'purchase': {'strict_order': True, 'steps': []}}, role='purchaser', status=403)

    def test_purchase_strict_multistep_blocks_skipping_and_isolates_inflight_snapshots(self):
        three_steps = {
            'strict_order': True,
            'steps': [
                {
                    'label': '采购经理审批',
                    'mode': 'role',
                    'roles': ['purchase_manager'],
                    'user_ids': [],
                    'min_amount': None,
                },
                {'label': '项目经理复核', 'mode': 'role', 'roles': ['manager'], 'user_ids': [], 'min_amount': None},
                {
                    'label': '总经理终审',
                    'mode': 'role',
                    'roles': ['general_manager'],
                    'user_ids': [],
                    'min_amount': '1000.00',
                },
            ],
        }
        self.save_flows({'purchase': three_steps})

        # 2500 元采购单：命中全部 3 级节点。
        big = self.purchase(self.project, qty='5.000', price='500.00', approve=False)
        res_key = f'purchaseorder:{big.pk}'

        # 严格逐级流转：总经理和项目经理均不能越过采购经理直接批准。
        denied_gm = self.post('general_manager', f'purchases/{big.pk}/approve/', status=403)
        self.assertIn('不可越级批准', str(denied_gm))
        denied_mgr = self.post('manager', f'purchases/{big.pk}/approve/', status=403)
        self.assertIn('不可越级批准', str(denied_mgr))

        # 单据审批流实时展示当前停在「采购经理审批」。
        flow1 = self.get('purchaser', 'approval-progress/', {'resource': res_key})
        self.assertEqual(flow1['current_step'], '采购经理审批')
        self.assertEqual(
            [s['label'] for s in flow1['steps']], ['提交', '采购经理审批', '项目经理复核', '总经理终审', '下单']
        )
        self.assertEqual(flow1['current_actors'][0]['username'], 'purchase_manager')

        # 中途在设置里把采购流改成只有 1 级，验证在途单据仍按原 3 级快照走完！
        self.save_flows(
            {
                'purchase': {
                    'strict_order': True,
                    'steps': [
                        {
                            'label': '采购经理直批',
                            'mode': 'role',
                            'roles': ['purchase_manager'],
                            'user_ids': [],
                            'min_amount': None,
                        }
                    ],
                }
            }
        )

        # 在途大单第 1 步（采购经理）批完仍留在 submitted，进入第 2 步「项目经理复核」。
        self.post('purchase_manager', f'purchases/{big.pk}/approve/')
        big.refresh_from_db()
        self.assertEqual(big.status, PurchaseOrder.Status.SUBMITTED)
        self.assertEqual(big.first_approved_by_id, self.users['purchase_manager'].pk)
        self.post('general_manager', f'purchases/{big.pk}/approve/', status=403)

        # 第 2 步（项目经理）批完仍留在 submitted，进入第 3 步「总经理终审」。
        self.post('manager', f'purchases/{big.pk}/approve/')
        big.refresh_from_db()
        self.assertEqual(big.status, PurchaseOrder.Status.SUBMITTED)

        # 第 3 步（总经理）批完正式转为 approved 并生成唯一应付。
        self.post('general_manager', f'purchases/{big.pk}/approve/')
        big.refresh_from_db()
        self.assertEqual(big.status, PurchaseOrder.Status.APPROVED)
        done_flow = self.get('purchaser', 'approval-progress/', {'resource': res_key})
        self.assertEqual(done_flow['current_step'], '已完成')
        self.assertEqual(done_flow['steps'][1]['actors'][0]['username'], 'purchase_manager')
        self.assertEqual(done_flow['steps'][2]['actors'][0]['username'], 'manager')
        self.assertEqual(done_flow['steps'][3]['actors'][0]['username'], 'general_manager')

        # 新提交的采购单按新保存的 1 级流程一步通过。
        new_po = self.purchase(self.project, qty='2.000', price='100.00', approve=False)
        self.post('purchase_manager', f'purchases/{new_po.pk}/approve/')
        new_po.refresh_from_db()
        self.assertEqual(new_po.status, PurchaseOrder.Status.APPROVED)

    def test_purchase_deadlock_guard_when_sole_role_holder_submits_own_order(self):
        self.save_flows(
            {
                'purchase': {
                    'strict_order': True,
                    'steps': [
                        {
                            'label': '采购经理审批',
                            'mode': 'role',
                            'roles': ['purchase_manager'],
                            'user_ids': [],
                            'min_amount': None,
                        },
                        {
                            'label': '总经理终审',
                            'mode': 'role',
                            'roles': ['general_manager'],
                            'user_ids': [],
                            'min_amount': None,
                        },
                    ],
                }
            }
        )
        created = self.post(
            'purchase_manager',
            'purchases/',
            {
                'project': self.project.pk,
                'supplier': self.supplier.pk,
                'due_date': TODAY,
                'lines': [{'item': self.item.pk, 'quantity': '2.000', 'unit_price': '100.00'}],
            },
            status=201,
        )
        po_id = created['id']
        self.post('purchase_manager', f'purchases/{po_id}/submit/')
        # 采购经理本人不能自批，首节点自动顺延至总经理终审。
        self.post('purchase_manager', f'purchases/{po_id}/approve/', status=403)
        inst = ApprovalInstance.objects.get(resource=f'purchaseorder:{po_id}', active=True)
        self.assertEqual(inst.steps[0]['status'], 'skipped')
        self.assertEqual(inst.current_index, 1)
        self.post('general_manager', f'purchases/{po_id}/approve/')
        self.assertEqual(PurchaseOrder.objects.get(pk=po_id).status, PurchaseOrder.Status.APPROVED)

    def test_logistics_pinned_user_and_expense_claim_multistep_and_reconciliation(self):
        self.save_flows(
            {
                'logistics_expense': {
                    'strict_order': True,
                    'auto_skip_creator': True,
                    'steps': [
                        {
                            'label': '采购经理复核',
                            'mode': 'role',
                            'roles': ['purchase_manager'],
                            'user_ids': [],
                            'min_amount': None,
                        },
                        {
                            'label': '指定总经理加签',
                            'mode': 'user',
                            'roles': [],
                            'user_ids': [self.users['general_manager'].pk],
                            'min_amount': '100.00',
                        },
                    ],
                },
                'expense_claim_project': {
                    'strict_order': True,
                    'steps': [
                        {
                            'label': '项目经理初审',
                            'mode': 'role',
                            'roles': ['manager'],
                            'user_ids': [],
                            'min_amount': None,
                        },
                        {'label': '财务复核', 'mode': 'role', 'roles': ['finance'], 'user_ids': [], 'min_amount': None},
                    ],
                },
                'supplier_reconciliation': {
                    'strict_order': True,
                    'auto_skip_creator': True,
                    'steps': [
                        {
                            'label': '采购经理复核',
                            'mode': 'role',
                            'roles': ['purchase_manager'],
                            'user_ids': [],
                            'min_amount': None,
                        },
                        {
                            'label': '总经理大额复核',
                            'mode': 'role',
                            'roles': ['general_manager'],
                            'user_ids': [],
                            'min_amount': '1000.00',
                        },
                        {'label': '财务终确', 'mode': 'role', 'roles': ['finance'], 'user_ids': [], 'min_amount': None},
                    ],
                },
            }
        )

        # 1) 快递物流费（200元 > 100元）：采购经理复核 -> 指定总经理加签 -> 进入待财务付款。
        log_row = self.post(
            'purchaser',
            'logistics-expenses/',
            {
                'kind': 'freight',
                'ship_date': TODAY,
                'carrier': '德邦物流',
                'project': self.project.pk,
                'amount': '200.00',
                'description': '设备运输费',
            },
            status=201,
        )
        self.assertEqual(log_row['status'], LogisticsExpense.Status.PM_REVIEW)
        self.post('general_manager', 'logistics-expenses/review/', {'ids': [log_row['id']]}, status=403)
        self.post('purchase_manager', 'logistics-expenses/review/', {'ids': [log_row['id']]})
        self.assertEqual(LogisticsExpense.objects.get(pk=log_row['id']).status, LogisticsExpense.Status.PM_REVIEW)
        self.post('general_manager', 'logistics-expenses/review/', {'ids': [log_row['id']]})
        self.assertEqual(LogisticsExpense.objects.get(pk=log_row['id']).status, LogisticsExpense.Status.APPROVED)

        # 2) 项目报销两级审核：财务不能跳过项目经理。
        claim = self.post(
            'member',
            'expense-claims/',
            {
                'category': 'travel',
                'project': self.project.pk,
                'title': '现场调试差旅',
                'amount': '320.00',
                'expense_date': TODAY,
                'submit': True,
            },
            status=201,
        )
        self.post('finance', f'expense-claims/{claim["id"]}/approve/', {}, status=403)
        self.post('manager', f'expense-claims/{claim["id"]}/approve/', {'note': '项目经理通过'})
        self.assertEqual(ExpenseClaim.objects.get(pk=claim['id']).status, ExpenseClaim.Status.SUBMITTED)
        self.post('finance', f'expense-claims/{claim["id"]}/approve/', {'note': '财务复核通过'})
        self.assertEqual(ExpenseClaim.objects.get(pk=claim['id']).status, ExpenseClaim.Status.APPROVED)

        # 3) 供应商对账三步（采购经理复核 -> 总经理大额复核 -> 财务终确）。
        po = self.purchase(self.project, qty='5.000', price='400.00', approve=True)
        self.post(
            'warehouse',
            f'purchases/{po.pk}/receive/',
            {'lines': [{'line': po.lines.get().pk, 'quantity': '5.000'}]},
        )
        rec = self.post(
            'purchaser',
            'reconciliations/',
            {
                'entry': po.entry.pk,
                'kind': 'settlement',
                'counterparty_balance': '2000.00',
                'approved_amount': '2000.00',
                'reason': '对账测试',
            },
            status=201,
        )
        self.assertEqual(rec['status'], 'pm_review')
        self.post('general_manager', f'reconciliations/{rec["id"]}/pm-review/', {'reason': '越级'}, status=403)
        self.post('purchase_manager', f'reconciliations/{rec["id"]}/pm-review/', {'reason': '采购经理复核'})
        self.assertEqual(Reconciliation.objects.get(pk=rec['id']).status, 'pm_review')
        self.post('general_manager', f'reconciliations/{rec["id"]}/pm-review/', {'reason': '总经理复核'})
        self.assertEqual(Reconciliation.objects.get(pk=rec['id']).status, 'draft')
        self.post('finance', f'reconciliations/{rec["id"]}/confirm/', {'reason': '财务终确'})
        self.assertEqual(Reconciliation.objects.get(pk=rec['id']).status, 'confirmed')
