"""岗位助手用例的公共数据，均为虚构。"""

from datetime import timedelta
from decimal import Decimal

from django.utils import timezone

from apps.business.models import (
    AgentSetting,
    AgentSuggestion,
    BOMLine,
    PriceAgreement,
    PurchaseLine,
    PurchaseOrder,
)

from .test_commercial_chain import BusinessFixtures


class AgentFixtures(BusinessFixtures):
    def today(self, days=0):
        return timezone.localdate() + timedelta(days=days)

    def enable(self, name='purchasing', role='purchaser', *, enabled=True, auto=False, status=200):
        result = self.post('admin', f'agents/settings/{name}/', {'enabled': enabled, 'auto': auto}, status=status)
        # 用例要指定由谁兜底；系统按岗位选人另有用例。
        AgentSetting.objects.filter(name=name).update(owner=self.users[role])
        return result

    def check(self, role='purchaser', *, status=200):
        return self.post(role, 'agents/check/', status=status)

    def mine(self, role='purchaser'):
        return self.get(role, 'agents/suggestions/')

    def shortage(self, project=None, *, quantity='5', days=0, item=None):
        project = project or self.active_project()
        line = BOMLine.objects.create(
            project=project, item=item or self.item, quantity=Decimal(quantity), required_date=self.today(days)
        )
        return project, line

    def agreement(self, price='88.0000', supplier=None, item=None):
        return PriceAgreement.objects.create(
            supplier=supplier or self.supplier,
            item=item or self.item,
            unit_price=Decimal(price),
            valid_from=self.today(-30),
        )

    def order(self, project, *, code='PO-T1', due=0, status='approved', price='987.6500', item=None, **extra):
        purchase = PurchaseOrder.objects.create(
            code=code,
            project=project,
            supplier=extra.pop('supplier', self.supplier),
            status=status,
            due_date=self.today(due),
            created_by=self.users['purchaser'],
        )
        PurchaseLine.objects.create(
            purchase=purchase,
            item=item or self.item,
            quantity=Decimal('5'),
            unit_price=Decimal(price),
            due_date=self.today(due),
            **extra,
        )
        return purchase

    def suggestion(self, kind, **extra):
        return AgentSuggestion.objects.get(kind=kind, status='open', **extra)

    def act(self, row, name, role='purchaser', data=None, *, key=None, status=200):
        if name == 'confirm' and data is None:
            data = {'digest': row.digest}
        return self.post(role, f'agents/suggestions/{row.pk}/{name}/', data or {}, key=key, status=status)
