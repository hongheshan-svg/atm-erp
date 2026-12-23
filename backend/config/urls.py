from apps.accounts.api import (
    DirectoryView,
    LoginView,
    LogoutView,
    MeView,
    PasswordView,
    RefreshView,
    UserView,
    WeComCallbackView,
    WeComConfigView,
)
from apps.core.ai import AIModelsView, AISettingsView, AITestView, AIUsageView
from apps.core.backups import BackupDownloadView, BackupFileView, BackupRestoreView, BackupSettingsView, BackupView
from apps.core.mail import MailSettingsView, MailTestView
from apps.core.ota import AgentView, RestartView, UpgradeView
from apps.core.preferences import CommentRecallView, CommentView, MentionView, PreferenceItemView, PreferenceView
from apps.core.setup import SetupView
from apps.core.timeline import AuditTimelineView
from apps.core.views import (
    AuditView,
    BackupStatusView,
    CodeView,
    CompanyLogoView,
    CompanyView,
    health,
)
from apps.core.wecom import WeComSettingsView, WeComTestView
from apps.core.wecom_bot import WeComBotSettingsView
from django.urls import include, path
from rest_framework.routers import SimpleRouter

accounts = SimpleRouter()
accounts.register('users', UserView)
core = SimpleRouter()
core.register('company', CompanyView)
core.register('codes', CodeView)
core.register('audit', AuditView)

# 未捕获异常返回中文 JSON 与请求编号，而不是 Django 的英文 HTML 错误页。
handler500 = 'apps.core.request_id.server_error'

urlpatterns = [
    path('api/core/setup/', SetupView.as_view()),
    path('api/core/upgrade/', UpgradeView.as_view()),
    path('api/core/upgrade/restart/', RestartView.as_view()),
    path('api/core/upgrade/agent/', AgentView.as_view()),
    path('api/core/ai/settings/', AISettingsView.as_view()),
    path('api/core/ai/usage/', AIUsageView.as_view()),
    path('api/core/ai/models/', AIModelsView.as_view()),
    path('api/core/ai/test/', AITestView.as_view()),
    path('api/core/mail/settings/', MailSettingsView.as_view()),
    path('api/core/mail/test/', MailTestView.as_view()),
    path('api/core/wecom/settings/', WeComSettingsView.as_view()),
    path('api/core/wecom/test/', WeComTestView.as_view()),
    path('api/core/wecom/bot/', WeComBotSettingsView.as_view()),
    path('api/core/company/logo/', CompanyLogoView.as_view()),
    path('api/core/backup-status/', BackupStatusView.as_view()),
    path('api/core/backups/', BackupView.as_view()),
    path('api/core/backups/settings/', BackupSettingsView.as_view()),
    path('api/core/backups/restore/', BackupRestoreView.as_view()),
    path('api/core/backups/download/', BackupDownloadView.as_view()),
    path('api/core/backups/<str:name>/', BackupFileView.as_view()),
    path('api/core/audit/timeline/', AuditTimelineView.as_view()),
    path('api/core/comments/', CommentView.as_view()),
    path('api/core/comments/mentions/', MentionView.as_view()),
    path('api/core/comments/<int:pk>/recall/', CommentRecallView.as_view()),
    path('api/auth/preferences/', PreferenceView.as_view()),
    path('api/auth/preferences/<str:key>/', PreferenceItemView.as_view()),
    path('api/health/', health),
    path('api/auth/login/', LoginView.as_view()),
    path('api/auth/wecom/config/', WeComConfigView.as_view()),
    path('api/auth/wecom/callback/', WeComCallbackView.as_view()),
    path('api/auth/logout/', LogoutView.as_view()),
    path('api/auth/refresh/', RefreshView.as_view()),
    path('api/auth/me/', MeView.as_view()),
    path('api/auth/password/', PasswordView.as_view()),
    path('api/auth/directory/', DirectoryView.as_view()),
    path('api/auth/', include(accounts.urls)),
    path('api/core/', include(core.urls)),
    path('api/business/', include('apps.business.urls')),
]
