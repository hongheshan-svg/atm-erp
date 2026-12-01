from django.urls import path
from rest_framework.routers import SimpleRouter

from .api.bom import BOMView, RevisionChangeView
from .api.data_checks import DataCheckView
from .api.deletions import DeletionView
from .api.execution import DeliveryView, TaskView, TimeView
from .api.finance import EntryView, PaymentView
from .api.hr import HRRequestView
from .api.inventory import IssueSlipView, MoveView, StockView
from .api.masterdata import ItemView, PartnerView
from .api.material_tracking import MaterialTrackingExportView, MaterialTrackingView
from .api.module_purge import ModulePurgeView
from .api.projects import ProjectView
from .api.purchases import PurchaseView
from .api.reconciliation import BankMatchView, BankView, ReconciliationView, SupplierMonthlyView
from .api.task_notices import TaskNoticeView
from .attachments import DocumentView
from .reports import ReportsView
from .sales import SalesView
from .workbench import WorkbenchView

router = SimpleRouter()
router.register('record-deletions', DeletionView, basename='record-deletions')
router.register('items', ItemView)
router.register('partners', PartnerView)
router.register('projects', ProjectView)
router.register('sales', SalesView)
router.register('bom', BOMView)
router.register('revision-changes', RevisionChangeView, basename='revision-changes')
router.register('purchases', PurchaseView)
router.register('stocks', StockView)
router.register('moves', MoveView)
router.register('issue-slips', IssueSlipView)
router.register('entries', EntryView)
router.register('payments', PaymentView)
router.register('reconciliations', ReconciliationView)
router.register('bank-records', BankView)
router.register('bank-matches', BankMatchView)
router.register('tasks', TaskView)
router.register('task-notices', TaskNoticeView)
router.register('deliveries', DeliveryView)
router.register('time', TimeView)
router.register('hr-requests', HRRequestView, basename='hr-requests')
router.register('documents', DocumentView)
urlpatterns = [
    path('workbench/', WorkbenchView.as_view()),
    path('reports/', ReportsView.as_view()),
    path('data-checks/', DataCheckView.as_view()),
    path('module-purge/', ModulePurgeView.as_view()),
    path('material-tracking/', MaterialTrackingView.as_view()),
    path('material-tracking/export/', MaterialTrackingExportView.as_view()),
    path('reconciliations/supplier-monthly/', SupplierMonthlyView.as_view()),
    *router.urls,
]
