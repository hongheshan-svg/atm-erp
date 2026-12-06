import uuid
from datetime import timedelta
from unittest import mock

from django.test import TestCase
from django.utils import timezone

from apps.business.models import PurchaseOrder
from apps.core.models import Comment, UserPreference

from .test_commercial_chain import TODAY, BusinessFixtures


class WorkspaceFixtures(BusinessFixtures):
    def setUp(self):
        self.setup_business()

    def put(self, role, key, value, status=200):
        response = self.clients[role].put(f'/api/auth/preferences/{key}/', {'value': value}, format='json')
        self.assertEqual(response.status_code, status, getattr(response, 'data', response))
        return response.data

    def comment(self, role, data, status=201):
        response = self.clients[role].post(
            '/api/core/comments/', data, format='json', HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4())
        )
        self.assertEqual(response.status_code, status, getattr(response, 'data', response))
        return response.data

    def purchase(self):
        project = self.active_project()
        data = self.post(
            'purchaser',
            'purchases/',
            {
                'project': project.pk,
                'supplier': self.supplier.pk,
                'due_date': TODAY,
                'lines': [{'item': self.item.pk, 'quantity': '1', 'unit_price': '10'}],
            },
            status=201,
        )
        return PurchaseOrder.objects.get(pk=data['id'])


class PreferenceTests(WorkspaceFixtures, TestCase):
    def test_preferences_are_private_and_validated(self):
        views = {'views': [{'name': '待收货', 'search': '', 'filters': {'status': 'approved'}, 'ordering': '-code'}]}
        self.put('purchaser', 'list:purchases', views)
        self.put('purchaser', 'theme', {'mode': 'dark'})
        self.assertEqual(
            self.get('purchaser', '/api/auth/preferences/'), {'list:purchases': views, 'theme': {'mode': 'dark'}}
        )
        # 别人读不到，也改不到。
        self.assertEqual(self.get('warehouse', '/api/auth/preferences/'), {})
        self.put('purchaser', 'theme', {'mode': 'light'})
        self.assertEqual(UserPreference.objects.get(user=self.users['purchaser'], key='theme').value, {'mode': 'light'})
        self.put('purchaser', 'Bad Key', {}, status=400)
        self.put('purchaser', 'big', {'x': 'a' * 30_000}, status=400)
        response = self.clients['purchaser'].delete('/api/auth/preferences/theme/')
        self.assertEqual(response.status_code, 204)
        self.assertEqual(set(self.get('purchaser', '/api/auth/preferences/')), {'list:purchases'})


class SortingTests(WorkspaceFixtures, TestCase):
    def test_every_sortable_column_orders_the_list(self):
        self.purchase()
        cases = {
            'purchases': 'purchaser',
            'sales': 'manager',
            'entries': 'finance',
            'stocks': 'warehouse',
            'items': 'purchaser',
            'partners': 'purchaser',
            'tasks': 'manager',
            'issue-slips': 'warehouse',
        }
        from apps.business import urls

        views = {prefix: viewset for prefix, viewset, _ in urls.router.registry}
        for resource, role in cases.items():
            for column in views[resource].sortable:
                for ordering in (column, f'-{column}'):
                    self.get(role, f'{resource}/', {'ordering': ordering})
        self.get('purchaser', 'purchases/', {'ordering': 'supplier__secret'}, status=400)

    def test_sorting_by_code_descends(self):
        first, second = self.purchase(), self.purchase()
        codes = [row['code'] for row in self.get('purchaser', 'purchases/', {'ordering': '-code'})['results']]
        self.assertLess(codes.index(second.code), codes.index(first.code))
        codes = [row['code'] for row in self.get('purchaser', 'purchases/', {'ordering': 'code'})['results']]
        self.assertLess(codes.index(first.code), codes.index(second.code))


class CommentTests(WorkspaceFixtures, TestCase):
    def test_comment_mentions_and_recall(self):
        purchase = self.purchase()
        resource = f'purchaseorder:{purchase.pk}'
        with mock.patch('apps.core.wecom.notify_on_commit') as notify:
            row = self.comment(
                'purchaser', {'resource': resource, 'body': '供应商说下周发货', 'mentions': [self.users['manager'].pk]}
            )
        self.assertEqual(row['mentions'][0]['id'], self.users['manager'].pk)
        self.assertTrue(row['can_recall'])
        notify.assert_called_once()
        self.assertEqual(notify.call_args.args[3], f'/purchases/{purchase.pk}')
        listed = self.get('manager', '/api/core/comments/', {'resource': resource})['results']
        self.assertEqual([r['body'] for r in listed], ['供应商说下周发货'])
        self.assertFalse(listed[0]['can_recall'])
        mentions = self.get('manager', '/api/core/comments/mentions/')['results']
        self.assertEqual(mentions[0]['code'], purchase.code)
        self.assertEqual(mentions[0]['path'], f'/purchases/{purchase.pk}')
        # 看不到采购单的岗位不能读评论，也不能被 @。
        self.get('hr_admin', '/api/core/comments/', {'resource': resource}, status=403)
        self.comment(
            'purchaser', {'resource': resource, 'body': '请看', 'mentions': [self.users['hr_admin'].pk]}, status=400
        )
        self.comment('purchaser', {'resource': resource, 'body': '  '}, status=400)
        # 只有作者能在 15 分钟内撤回。
        other = self.clients['manager'].post(
            f'/api/core/comments/{row["id"]}/recall/', {}, format='json', HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4())
        )
        self.assertEqual(other.status_code, 403)
        Comment.objects.filter(pk=row['id']).update(created_at=timezone.now() - timedelta(minutes=20))
        late = self.clients['purchaser'].post(
            f'/api/core/comments/{row["id"]}/recall/', {}, format='json', HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4())
        )
        self.assertEqual(late.status_code, 400)
        fresh = self.comment('purchaser', {'resource': resource, 'body': '发错了'})
        recalled = self.clients['purchaser'].post(
            f'/api/core/comments/{fresh["id"]}/recall/', {}, format='json', HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4())
        )
        self.assertEqual(recalled.status_code, 200)
        self.assertEqual(len(self.get('purchaser', '/api/core/comments/', {'resource': resource})['results']), 1)

    def test_comment_retry_is_idempotent(self):
        purchase = self.purchase()
        key = str(uuid.uuid4())
        for _ in range(2):
            response = self.clients['purchaser'].post(
                '/api/core/comments/',
                {'resource': f'purchaseorder:{purchase.pk}', 'body': '一次'},
                format='json',
                HTTP_IDEMPOTENCY_KEY=key,
            )
            self.assertEqual(response.status_code, 201)
        self.assertEqual(Comment.objects.count(), 1)
