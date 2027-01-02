from django.urls import path
from rest_framework.routers import SimpleRouter

from .api.agents import (
    AgentCheckView,
    AgentSettingsView,
    AgentSettingView,
    AgentSuggestionActionView,
    AgentSuggestionView,
)
from .api.ask_data import AskDataView
from .api.assistant import (
    AssistantFillView,
    AssistantOpenView,
    AssistantPressView,
    AssistantSayView,
    AssistantSkillDeleteView,
    AssistantSkillDraftView,
    AssistantSkillView,
    AssistantTermDeleteView,
    AssistantTermView,
    AssistantView,
)
from .api.autopilot import AutoRecordView, AutoRuleView
from .api.auxiliary import AuxiliaryPurchaseView
from .api.batch_approvals import BatchApprovalView
from .api.bills import AcceptanceBillView
from .api.bom import BOMView, RevisionChangeView
from .api.boss_approvals import ApprovalProgressView, BossApprovalView
from .api.chat import ChatBindingView
from .api.data_checks import DataCheckView
from .api.deletions import DeletionView
from .api.delivery_notes import DeliveryNoteListView, DeliveryNoteView
from .api.execution import DeliveryView, TaskView, TimeView
from .api.expenses import (
    CompanyExpenseCancelView,
    CompanyExpenseView,
    ExpenseClaimApproveView,
    ExpenseClaimCancelView,
    ExpenseClaimEditView,
    ExpenseClaimPayView,
    ExpenseClaimRejectView,
    ExpenseClaimSubmitView,
    ExpenseClaimUnpayView,
    ExpenseClaimView,
    ExpenseProjectSuggestionView,
    ExpenseTicketView,
)
from .api.field_notes import FieldNoteView
from .api.finance import EntryView, PaymentView
from .api.hr import HRRequestView
from .api.hr_settlement import (
    HRAnnualQuotaBatchInitView,
    HRAnnualQuotaUpsertView,
    HRAttendanceConfirmView,
    HRAttendanceFetchView,
    HRAttendanceLockView,
    HRAttendancePreviewView,
    HRAttendanceResolveView,
    HRAttendanceTemplateView,
    HRAttendanceUnlockView,
    HRAttendanceView,
    HRCompensationView,
    HRCompOffAdjustView,
    HRMyOverviewView,
    HRPayrollApprovePayView,
    HRPayrollFinanceConfirmView,
    HRPayrollGenerateView,
    HRPayrollImportTaxView,
    HRPayrollItemEditView,
    HRPayrollPreviewTaxView,
    HRPayrollRejectView,
    HRPayrollSubmitView,
    HRPayrollView,
    HRQuotaView,
)
from .api.inbox import (
    InboxClaimView,
    InboxDismissView,
    InboxDownloadView,
    InboxEntryView,
    InboxFileActionView,
    InboxFileView,
    InboxFolderDetailView,
    InboxFolderView,
    InboxSortView,
    InboxStatementView,
    InboxUploadView,
)
from .api.inventory import (
    IssueSlipView,
    MoveView,
    StocktakeApproveView,
    StocktakeCancelView,
    StocktakeDetailView,
    StocktakeListView,
    StocktakeSubmitView,
    StockView,
)
from .api.invoices import (
    InvoiceAIApplyView,
    InvoiceAIMatchView,
    InvoiceAttachView,
    InvoiceImportView,
    InvoiceMatchView,
    InvoicePurchaseOptionsView,
    InvoiceView,
    InvoiceVoidView,
)
from .api.logistics import LogisticsExpenseView
from .api.mailroom import MailActionView, MailAttachmentView, MailFetchView, MailView
from .api.masterdata import ItemView, PartnerBankChangeBatchView, PartnerBankChangeView, PartnerView
from .api.material_tracking import MaterialTrackingExportView, MaterialTrackingView, StockSummaryView
from .api.module_purge import ModulePurgeView
from .api.procurement import (
    InquiryActionView,
    InquiryAICompareView,
    InquiryAIRegisterQuotesView,
    InquiryDetailView,
    InquiryQuoteReadView,
    InquiryView,
    PriceAgreementRemoveView,
    PriceAgreementView,
    ProcurementRuleView,
    SupplierScorecardView,
)
from .api.projects import ProjectView
from .api.purchases import PurchaseView
from .api.reconciliation import (
    BankAccountView,
    BankMatchView,
    BankView,
    ReconciliationView,
    SupplierMonthlyCheckView,
    SupplierMonthlyPaymentView,
    SupplierMonthlyRejectView,
    SupplierMonthlyReviewView,
    SupplierMonthlyUncheckView,
    SupplierMonthlyView,
    SupplierPaymentVoucherView,
    SupplierStatementCompareView,
)
from .api.smart_reconcile import (
    BankTriageAnalyzeView,
    BankTriageApplyView,
    SmartReconcileAIAnalyzeView,
    SmartReconcileAIApplyView,
    SmartReconcileComboApplyView,
    SmartReconcileOverviewView,
)
from .api.task_notices import TaskNoticeView
from .api.unit_templates import (
    QuoteCostRollupView,
    SaleEstimateBOMSaveView,
    UnitTemplateDetailView,
    UnitTemplateListView,
)
from .api.vouchers import VoucherAccountView, VoucherView
from .api.weekly_report import WeeklyReportView
from .attachments import DocumentView
from .reports import ReportsView
from .sales import SalesView
from .workbench import (
    GlobalSearchView,
    WorkbenchExceptionsView,
    WorkbenchPushDailyBriefView,
    WorkbenchPushRemindersView,
    WorkbenchView,
)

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
router.register('auxiliary-purchases', AuxiliaryPurchaseView, basename='auxiliary-purchases')
router.register('logistics-expenses', LogisticsExpenseView, basename='logistics-expenses')
router.register('invoices', InvoiceImportView, basename='invoice-import')
router.register('bank-accounts', BankAccountView)
router.register('bank-records', BankView)
router.register('bank-matches', BankMatchView)
router.register('acceptance-bills', AcceptanceBillView)
router.register('tasks', TaskView)
router.register('task-notices', TaskNoticeView)
router.register('deliveries', DeliveryView)
router.register('time', TimeView)
router.register('hr-requests', HRRequestView, basename='hr-requests')
router.register('documents', DocumentView)
urlpatterns = [
    path('workbench/', WorkbenchView.as_view()),
    path('workbench/exceptions/', WorkbenchExceptionsView.as_view()),
    path('workbench/push-reminders/', WorkbenchPushRemindersView.as_view()),
    path('workbench/push-daily-brief/', WorkbenchPushDailyBriefView.as_view()),
    path('search/', GlobalSearchView.as_view()),
    path('stocks/stocktakes/', StocktakeListView.as_view()),
    path('stocks/stocktakes/<int:batch_id>/', StocktakeDetailView.as_view()),
    path('stocks/stocktakes/<int:batch_id>/submit/', StocktakeSubmitView.as_view()),
    path('stocks/stocktakes/<int:batch_id>/approve/', StocktakeApproveView.as_view()),
    path('stocks/stocktakes/<int:batch_id>/cancel/', StocktakeCancelView.as_view()),
    path('reports/', ReportsView.as_view()),
    path('reports/weekly/', WeeklyReportView.as_view()),
    path('data-checks/', DataCheckView.as_view()),
    path('delivery-notes/', DeliveryNoteListView.as_view()),
    path('delivery-notes/<int:delivery_id>/', DeliveryNoteView.as_view()),
    path('module-purge/', ModulePurgeView.as_view()),
    path('material-tracking/', MaterialTrackingView.as_view()),
    path('material-tracking/export/', MaterialTrackingExportView.as_view()),
    path('stock-summary/', StockSummaryView.as_view()),
    path('vouchers/', VoucherView.as_view()),
    path('vouchers/accounts/', VoucherAccountView.as_view()),
    path('unit-templates/', UnitTemplateListView.as_view()),
    path('unit-templates/<int:pk>/', UnitTemplateDetailView.as_view()),
    path('sales/estimate-rollup/', QuoteCostRollupView.as_view()),
    path('sales/<int:pk>/save-estimate-bom/', SaleEstimateBOMSaveView.as_view()),
    path('procurement-rules/', ProcurementRuleView.as_view()),
    path('supplier-scorecard/', SupplierScorecardView.as_view()),
    path('inquiries/', InquiryView.as_view()),
    path('inquiries/<int:pk>/', InquiryDetailView.as_view()),
    path('inquiries/<int:pk>/read-quote/', InquiryQuoteReadView.as_view()),
    path('inquiries/<int:pk>/ai-compare/', InquiryAICompareView.as_view()),
    path('inquiries/<int:pk>/ai-register-quotes/', InquiryAIRegisterQuotesView.as_view()),
    path('inquiries/<int:pk>/<str:name>/', InquiryActionView.as_view()),
    path('price-agreements/', PriceAgreementView.as_view()),
    path('price-agreements/<int:pk>/remove/', PriceAgreementRemoveView.as_view()),
    path('reconciliations/supplier-monthly/', SupplierMonthlyView.as_view()),
    path('reconciliations/supplier-monthly/check/', SupplierMonthlyCheckView.as_view()),
    path('reconciliations/supplier-monthly/review/', SupplierMonthlyReviewView.as_view()),
    path('reconciliations/supplier-monthly/reject/', SupplierMonthlyRejectView.as_view()),
    path('reconciliations/supplier-monthly/uncheck/', SupplierMonthlyUncheckView.as_view()),
    path('reconciliations/supplier-monthly/payment/', SupplierMonthlyPaymentView.as_view()),
    path('reconciliations/supplier-monthly/payment/read/', SupplierPaymentVoucherView.as_view()),
    path('reconciliations/supplier-monthly/compare/', SupplierStatementCompareView.as_view()),
    path('partner-bank-changes/', PartnerBankChangeView.as_view()),
    path('partner-bank-changes/batch/<str:name>/', PartnerBankChangeBatchView.as_view()),
    path('partner-bank-changes/<int:pk>/<str:name>/', PartnerBankChangeView.as_view()),
    path('approval-progress/', ApprovalProgressView.as_view()),
    path('batch-approvals/', BatchApprovalView.as_view()),
    path('boss-approvals/', BossApprovalView.as_view()),
    path('boss-approvals/<int:pk>/<str:name>/', BossApprovalView.as_view()),
    path('auto-records/', AutoRecordView.as_view()),
    path('auto-records/<int:pk>/apply/', AutoRecordView.as_view()),
    path('auto-rules/', AutoRuleView.as_view()),
    path('chat/bindings/', ChatBindingView.as_view()),
    path('assistant/', AssistantView.as_view()),
    path('assistant/open/', AssistantOpenView.as_view()),
    path('assistant/say/', AssistantSayView.as_view()),
    path('assistant/fill/', AssistantFillView.as_view()),
    path('assistant/terms/', AssistantTermView.as_view()),
    path('assistant/terms/<int:pk>/delete/', AssistantTermDeleteView.as_view()),
    path('assistant/press/', AssistantPressView.as_view()),
    path('assistant/skills/', AssistantSkillView.as_view()),
    path('assistant/skills/draft/', AssistantSkillDraftView.as_view()),
    path('assistant/skills/<int:pk>/', AssistantSkillView.as_view()),
    path('assistant/skills/<int:pk>/delete/', AssistantSkillDeleteView.as_view()),
    path('auto-rules/<str:name>/', AutoRuleView.as_view()),
    path('agents/suggestions/', AgentSuggestionView.as_view()),
    path('agents/suggestions/<int:pk>/<str:name>/', AgentSuggestionActionView.as_view()),
    path('agents/check/', AgentCheckView.as_view()),
    path('agents/settings/', AgentSettingsView.as_view()),
    path('agents/settings/<str:name>/', AgentSettingView.as_view()),
    path('mail/', MailView.as_view()),
    path('mail/fetch/', MailFetchView.as_view()),
    path('mail/<int:pk>/attachments/<int:index>/', MailAttachmentView.as_view()),
    path('mail/<int:pk>/<str:name>/', MailActionView.as_view()),
    path('inbox/sort/', InboxSortView.as_view()),
    path('inbox/folders/', InboxFolderView.as_view()),
    path('inbox/folders/<int:pk>/', InboxFolderDetailView.as_view()),
    path('inbox/folders/<int:pk>/upload/', InboxUploadView.as_view()),
    path('inbox/claims/', InboxClaimView.as_view()),
    path('inbox/files/', InboxFileView.as_view()),
    path('inbox/files/<int:pk>/statement/', InboxStatementView.as_view()),
    path('inbox/files/<int:pk>/download/', InboxDownloadView.as_view()),
    path('inbox/files/<int:pk>/<str:name>/', InboxFileActionView.as_view()),
    path('inbox/entries/', InboxEntryView.as_view()),
    path('inbox/entries/dismiss/', InboxDismissView.as_view()),
    path('invoices/', InvoiceView.as_view()),
    path('invoices/match/', InvoiceMatchView.as_view()),
    path('invoices/ai-match/', InvoiceAIMatchView.as_view()),
    path('invoices/ai-apply/', InvoiceAIApplyView.as_view()),
    path('invoices/<int:invoice_id>/purchases/', InvoicePurchaseOptionsView.as_view()),
    path('invoices/<int:invoice_id>/void/', InvoiceVoidView.as_view()),
    path('invoices/<int:invoice_id>/attach/', InvoiceAttachView.as_view()),
    path('company-expenses/', CompanyExpenseView.as_view()),
    path('company-expenses/<int:expense_id>/cancel/', CompanyExpenseCancelView.as_view()),
    path('smart-reconcile/overview/', SmartReconcileOverviewView.as_view()),
    path('smart-reconcile/apply-combos/', SmartReconcileComboApplyView.as_view()),
    path('smart-reconcile/ai-analyze/', SmartReconcileAIAnalyzeView.as_view()),
    path('smart-reconcile/apply-ai/', SmartReconcileAIApplyView.as_view()),
    path('smart-reconcile/triage/', BankTriageAnalyzeView.as_view()),
    path('smart-reconcile/triage-apply/', BankTriageApplyView.as_view()),
    path('ask/', AskDataView.as_view()),
    path('field-notes/', FieldNoteView.as_view()),
    path('expense-claims/', ExpenseClaimView.as_view()),
    path('expense-claims/read-ticket/', ExpenseTicketView.as_view()),
    path('expense-claims/suggest-project/', ExpenseProjectSuggestionView.as_view()),
    path('expense-claims/<int:claim_id>/edit/', ExpenseClaimEditView.as_view()),
    path('expense-claims/<int:claim_id>/submit/', ExpenseClaimSubmitView.as_view()),
    path('expense-claims/<int:claim_id>/approve/', ExpenseClaimApproveView.as_view()),
    path('expense-claims/<int:claim_id>/reject/', ExpenseClaimRejectView.as_view()),
    path('expense-claims/<int:claim_id>/cancel/', ExpenseClaimCancelView.as_view()),
    path('expense-claims/<int:claim_id>/pay/', ExpenseClaimPayView.as_view()),
    path('expense-claims/<int:claim_id>/unpay/', ExpenseClaimUnpayView.as_view()),
    path('hr/my-overview/', HRMyOverviewView.as_view()),
    path('hr-quotas/', HRQuotaView.as_view()),
    path('hr-quotas/annual/', HRAnnualQuotaUpsertView.as_view()),
    path('hr-quotas/batch-init/', HRAnnualQuotaBatchInitView.as_view()),
    path('hr-quotas/comp-off-adjust/', HRCompOffAdjustView.as_view()),
    path('hr-attendance/', HRAttendanceView.as_view()),
    path('hr-attendance/template/', HRAttendanceTemplateView.as_view()),
    path('hr-attendance/preview/', HRAttendancePreviewView.as_view()),
    path('hr-attendance/fetch/', HRAttendanceFetchView.as_view()),
    path('hr-attendance/confirm/', HRAttendanceConfirmView.as_view()),
    path('hr-attendance/<int:record_id>/resolve/', HRAttendanceResolveView.as_view()),
    path('hr-attendance/lock/', HRAttendanceLockView.as_view()),
    path('hr-attendance/unlock/', HRAttendanceUnlockView.as_view()),
    path('hr-compensation/', HRCompensationView.as_view()),
    path('hr-payroll/', HRPayrollView.as_view()),
    path('hr-payroll/generate/', HRPayrollGenerateView.as_view()),
    path('hr-payroll/items/<int:item_id>/edit/', HRPayrollItemEditView.as_view()),
    path('hr-payroll/import-tax/preview/', HRPayrollPreviewTaxView.as_view()),
    path('hr-payroll/import-tax/', HRPayrollImportTaxView.as_view()),
    path('hr-payroll/submit/', HRPayrollSubmitView.as_view()),
    path('hr-payroll/finance-confirm/', HRPayrollFinanceConfirmView.as_view()),
    path('hr-payroll/approve-pay/', HRPayrollApprovePayView.as_view()),
    path('hr-payroll/reject/', HRPayrollRejectView.as_view()),
    *router.urls,
]
