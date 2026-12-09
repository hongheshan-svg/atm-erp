import hashlib
import time
from ipaddress import ip_address

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.db.models import Q
from rest_framework import mixins, serializers, viewsets
from rest_framework.exceptions import APIException, AuthenticationFailed, Throttled, ValidationError
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import SimpleRateThrottle, UserRateThrottle
from rest_framework.views import APIView
from rest_framework_simplejwt.exceptions import TokenError
from rest_framework_simplejwt.serializers import TokenObtainPairSerializer, TokenRefreshSerializer
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken
from rest_framework_simplejwt.views import TokenObtainPairView, TokenRefreshView

from apps.core.actions import perform, receipt_data
from apps.core.api import Conflict
from apps.core.models import AuditLog, Company
from apps.core.permissions import (
    ADMIN,
    ALL_ROLES,
    OPERATION_ROLES,
    PermissionMixin,
    has_role,
    require_role,
    role,
    roles,
)

from .authentication import RevocableJWTAuthentication, is_revoked, revoke_token
from .models import User
from .passwords import validate_password


class LoginThrottle(SimpleRateThrottle):
    scope = 'login'

    def allow_request(self, request, view):
        if settings.APP_ENVIRONMENT == 'development':
            return True
        return super().allow_request(request, view)

    def get_cache_key(self, request, view):
        return self.cache_format % {'scope': self.scope, 'ident': self.get_ident(request)}

    def get_ident(self, request):
        peer = request.META.get('REMOTE_ADDR', '')
        # Both supported Daphne launchers bind loopback. Their Nginx ingress
        # overwrites XFF with its socket peer; never trust a direct remote caller.
        if peer in {'127.0.0.1', '::1'}:
            forwarded = request.META.get('HTTP_X_FORWARDED_FOR', '').strip()
            try:
                return str(ip_address(forwarded))
            except ValueError:
                pass
        return peer


class LoginSerializer(TokenObtainPairSerializer):
    remember = serializers.BooleanField(required=False, default=False)

    def validate(self, attrs):
        remember = attrs.pop('remember', False)
        data = super().validate(attrs)
        if remember:
            refresh = self.get_token(self.user)
            refresh.set_exp(lifetime=settings.REMEMBER_REFRESH_TOKEN_LIFETIME)
            data['refresh'] = str(refresh)
            data['access'] = str(refresh.access_token)
        return data


class AccountLocked(Throttled):
    """账号级登录暂停：沿用 429 与 Retry-After，但给出具体原因（通用限流提示会让人误以为是网络或系统繁忙）。"""

    default_code = 'account_locked'

    def __init__(self, wait):
        minutes = max(1, -(-int(wait) // 60))
        APIException.__init__(
            self,
            f'该账号连续登录失败次数过多，已暂停密码登录，请约 {minutes} 分钟后再试；忘记密码请联系管理员重置。',
            self.default_code,
        )
        self.wait = max(1, int(wait))


def login_username(value):
    """与登录序列化器的用户名字段同一规范化（DRF CharField：数字转字符串、去掉首尾空白），换写法不能另起计数。"""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return ''
    return str(value).strip()


class AccountLoginGuard:
    """按账号累计密码登录失败：来源 IP 限流挡不住换 IP 轮番猜同一账号的密码。

    同一用户名 15 分钟内失败 10 次即暂停该账号的密码登录 15 分钟（期间密码正确也拒绝），登录成功清零；
    不存在的用户名同样计数，响应与真实账号一致，不暴露账号是否存在。企业微信登录不受影响；
    开发环境与来源 IP 限流一样不启用。
    """

    LIMIT = 10
    WINDOW = 15 * 60
    LOCK = 15 * 60

    def __init__(self, username):
        username = login_username(username)
        self.enabled = settings.APP_ENVIRONMENT != 'development' and bool(username)
        digest = hashlib.sha256(username.encode()).hexdigest() if self.enabled else ''
        self.count_key = f'login-failures:{digest}'
        self.lock_key = f'login-locked:{digest}'

    def check(self):
        if not self.enabled:
            return
        until = cache.get(self.lock_key)
        if until:
            raise AccountLocked(until - time.time())

    def failed(self):
        if not self.enabled:
            return
        if cache.add(self.count_key, 1, self.WINDOW):
            count = 1
        else:
            try:
                count = cache.incr(self.count_key)
            except ValueError:  # 计数恰好过期
                cache.add(self.count_key, 1, self.WINDOW)
                count = 1
        if count >= self.LIMIT:
            cache.set(self.lock_key, time.time() + self.LOCK, self.LOCK)
            cache.delete(self.count_key)

    def succeeded(self):
        if self.enabled:
            cache.delete(self.count_key)


class LoginView(TokenObtainPairView):
    throttle_classes = [LoginThrottle]
    serializer_class = LoginSerializer

    def post(self, request, *args, **kwargs):
        guard = AccountLoginGuard(request.data.get('username') if isinstance(request.data, dict) else None)
        guard.check()
        try:
            response = super().post(request, *args, **kwargs)
        except AuthenticationFailed:
            guard.failed()
            raise
        guard.succeeded()
        return response


class WeComConfigView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request):
        from apps.core import wecom

        redirect_uri = request.query_params.get('redirect_uri', '')
        return Response(wecom.config_public(redirect_uri=redirect_uri))


class WeComCallbackView(APIView):
    """企业微信扫码/OAuth 回调登录：校验授权码并按 wecom_userid 签发标准 JWT。"""

    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [LoginThrottle]

    def post(self, request):
        from apps.core import wecom

        if not isinstance(request.data, dict):
            raise ValidationError('请提交 JSON 对象。')
        wecom_userid = wecom.exchange_code(request.data.get('code'))
        user = User.objects.filter(wecom_userid=wecom_userid).first()
        if user is None:
            raise AuthenticationFailed(f'企微账号 {wecom_userid} 尚未绑定 ERP 用户，请联系管理员在「用户管理」中绑定。')
        if not user.is_active:
            raise AuthenticationFailed('该 ERP 账号已停用，无法登录。')
        refresh = RefreshToken.for_user(user)
        AuditLog.objects.create(
            actor=user,
            operation='user.wecom_login',
            resource=f'user:{user.pk}',
            detail={'wecom_userid': wecom_userid},
        )
        return Response({'access': str(refresh.access_token), 'refresh': str(refresh), 'user': profile(user)})


class RefreshSerializer(TokenRefreshSerializer):
    def validate(self, attrs):
        token = self.token_class(attrs['refresh'])
        if is_revoked(token):
            raise AuthenticationFailed('登录状态已退出，请重新登录。')
        RevocableJWTAuthentication().get_user(token)
        return super().validate(attrs)


class RefreshThrottle(LoginThrottle):
    scope = 'refresh_invalid'

    def allow_request(self, request, view):
        if settings.APP_ENVIRONMENT == 'development':
            return True
        self.scope = 'refresh_invalid'
        self.ident = self.get_ident(request)
        raw = request.data.get('refresh') if isinstance(request.data, dict) else None
        if isinstance(raw, str):
            try:
                token = RefreshSerializer.token_class(raw)
                if is_revoked(token):
                    raise AuthenticationFailed('登录状态已退出，请重新登录。')
                user = RevocableJWTAuthentication().get_user(token)
            except (TokenError, AuthenticationFailed):
                pass
            else:
                # 只信任已验签且仍有效的账号；不同 token/IP 仍共用该账号的刷新桶。
                self.scope = 'refresh'
                self.ident = str(user.pk)
        self.rate = self.get_rate()
        self.num_requests, self.duration = self.parse_rate(self.rate)
        return super().allow_request(request, view)

    def get_cache_key(self, request, view):
        return self.cache_format % {'scope': self.scope, 'ident': self.ident}


class RefreshView(TokenRefreshView):
    throttle_classes = [RefreshThrottle]
    serializer_class = RefreshSerializer


class LogoutView(APIView):
    """主动退出登录：在服务端吊销请求带来的 access token 和 refresh token。

    不要求登录态有效：闲置超过 access 有效期后点退出，仍要能吊销 refresh token，否则它在剩余有效期内还能续期。
    access 仍有效时只吊销同一账号的 refresh，不能借退出接口吊销他人的令牌；access 已失效时，
    持有 refresh 本身就等于能用它续期，吊销它不会扩大权限。
    """

    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request):
        if request.data and not isinstance(request.data, dict):
            raise ValidationError('请提交 JSON 对象。')
        owner = None
        header = request.headers.get('Authorization', '')
        if header.startswith('Bearer '):
            try:
                access = AccessToken(header[len('Bearer ') :].strip())
            except TokenError:
                access = None
            if access is not None:
                revoke_token(access)
                owner = str(access.get('user_id'))
        raw_refresh = request.data.get('refresh') if isinstance(request.data, dict) else None
        if isinstance(raw_refresh, str) and raw_refresh.strip():
            try:
                refresh = RefreshSerializer.token_class(raw_refresh.strip())
            except TokenError:
                refresh = None
            if refresh is not None and (owner is None or str(refresh.get('user_id')) == owner):
                revoke_token(refresh)
        return Response({'detail': '已退出登录。'})


def profile(user):
    return {
        'id': user.pk,
        'username': user.username,
        'display_name': user.display_name,
        'role': role(user),
        'roles': sorted(roles(user)),
        'management_reports': user.management_reports,
        'setup_required': has_role(user, ADMIN) and Company.objects.filter(pk=1, setup_required=True).exists(),
        # 侧栏品牌随登录资料一起返回，不为显示公司名称单独请求公司资料接口。
        'company': brand(),
    }


def brand():
    company = Company.objects.filter(pk=1).only('name', 'logo').first()
    return {'name': company.name if company else '', 'has_logo': bool(company and company.logo)}


class MeView(APIView):
    def get(self, request):
        return Response(profile(request.user))


class PasswordThrottle(UserRateThrottle):
    """改密码要先校验原密码；不限流等于给已登录会话一个无限次的口令猜测入口。"""

    scope = 'password'


class PasswordView(APIView):
    throttle_classes = [PasswordThrottle]

    def post(self, request):
        if not isinstance(request.data, dict):
            raise ValidationError('请提交 JSON 对象。')
        with transaction.atomic():
            user = User.objects.select_for_update().get(pk=request.user.pk)
            if not user.check_password(str(request.data.get('old_password', ''))):
                raise ValidationError({'old_password': '原密码不正确。'})
            password = request.data.get('new_password')
            if not isinstance(password, str):
                raise ValidationError({'new_password': '请填写新密码。'})
            validate_password(password, user)
            user.set_password(password)
            user.save(update_fields=['password'])
            AuditLog.objects.create(actor=user, operation='user.password', resource=f'user:{user.pk}')
        return Response({'detail': '密码已修改，请重新登录。'})


class DirectoryView(PermissionMixin, APIView):
    read_roles = ALL_ROLES
    write_roles = set()

    def get(self, request):
        return Response(
            [
                {
                    'id': u.pk,
                    'display_name': u.display_name or u.username,
                    'username': u.username,
                    'role': role(u),
                    'roles': sorted(roles(u)),
                }
                for u in User.objects.filter(is_active=True)
            ]
        )


class UserSerializer(serializers.ModelSerializer):
    password = serializers.CharField(
        write_only=True,
        required=False,
        trim_whitespace=False,
        error_messages={'blank': '请填写密码。', 'null': '请填写密码。', 'invalid': '密码必须是文本。'},
    )
    roles = serializers.ListField(
        child=serializers.ChoiceField(choices=User.Role.choices),
        required=False,
        allow_empty=False,
        max_length=len(User.Role),
        write_only=True,
    )

    def to_internal_value(self, data):
        if hasattr(data, 'get') and any(
            data.get(f) == '' for f in ('hire_date', 'probation_end_date', 'contract_end_date')
        ):
            cleaned = data.copy()
            for date_field in ('hire_date', 'probation_end_date', 'contract_end_date'):
                if cleaned.get(date_field) == '':
                    cleaned[date_field] = None
            data = cleaned
        return super().to_internal_value(data)

    def to_representation(self, instance):
        result = super().to_representation(instance)
        result['roles'] = sorted(roles(instance))
        return result

    class Meta:
        model = User
        fields = [
            'id',
            'username',
            'display_name',
            'role',
            'roles',
            'hourly_cost',
            'is_active',
            'password',
            'management_reports',
            'wecom_userid',
            'department',
            'hire_date',
            'probation_end_date',
            'contract_end_date',
        ]
        read_only_fields = ['id']
        extra_kwargs = {'hourly_cost': {'min_value': 0}}

    def validate_wecom_userid(self, value):
        cleaned = (value or '').strip()
        if cleaned:
            dup = User.objects.filter(wecom_userid=cleaned)
            if self.instance:
                dup = dup.exclude(pk=self.instance.pk)
            if dup.exists():
                raise ValidationError('该企业微信 UserId 已绑定到其他账号。')
        return cleaned

    def validate(self, attrs):
        selected = attrs.pop('roles', None)
        if selected is not None:
            if len(selected) != len(set(selected)):
                raise ValidationError({'roles': '角色不能重复。'})
            if 'role' in attrs and attrs['role'] not in selected:
                raise ValidationError({'roles': '角色字段与角色列表不一致。'})
            attrs['role'] = selected[0]
            attrs['additional_roles'] = selected[1:]
        elif 'role' in attrs:
            attrs['additional_roles'] = []
        report_access = attrs.get('management_reports', self.instance.management_reports if self.instance else False)
        target_roles = {
            attrs.get('role', self.instance.role if self.instance else 'member'),
            *attrs.get('additional_roles', self.instance.additional_roles if self.instance else []),
        }
        if report_access and 'manager' not in target_roles:
            raise ValidationError({'management_reports': '总经理报表授权仅用于经理角色账号；管理员默认可查看。'})
        if not self.instance and 'password' not in attrs:
            raise ValidationError({'password': '新增用户必须设置密码。'})
        # Admin-assigned initial/reset passwords have no strength restrictions.
        # Self-service changes and the installer's own administrator stay validated.
        return attrs

    def create(self, validated_data):
        password = validated_data.pop('password')
        user = User(**validated_data)
        user.set_password(password)
        user.save()
        return user

    def update(self, instance, validated_data):
        password = validated_data.pop('password', None)
        for key, value in validated_data.items():
            setattr(instance, key, value)
        if 'role' in validated_data:
            instance.is_superuser = False
        if password is not None:
            instance.set_password(password)
        instance.save()
        return instance


class UserView(
    PermissionMixin,
    mixins.ListModelMixin,
    mixins.CreateModelMixin,
    mixins.RetrieveModelMixin,
    mixins.UpdateModelMixin,
    viewsets.GenericViewSet,
):
    read_roles = ADMIN
    queryset = User.objects.all()
    serializer_class = UserSerializer
    http_method_names = ['get', 'post', 'patch', 'head', 'options']
    search_fields = ['username', 'display_name', 'wecom_userid', 'department']
    filterset_fields = ['is_active']

    def get_queryset(self):
        queryset = super().get_queryset()
        if self.action in {'list', 'partial_update', 'update'}:
            from apps.business.services.deletions import visible_rows

            queryset = visible_rows(queryset)
        selected_role = self.request.query_params.get('role')
        if selected_role:
            if selected_role not in User.Role.values:
                raise ValidationError({'role': '请选择有效岗位。'})
            predicate = Q(role=selected_role) | Q(additional_roles__contains=[selected_role])
            if selected_role == User.Role.ADMIN:
                predicate |= Q(is_superuser=True)
            queryset = queryset.filter(predicate)
        return queryset

    def _write(self, request, operation, payload, execute):
        """用户新增和修改沿用业务写入的幂等链路：同一操作标识的重试回放首次结果（含 201），不再报重名。"""

        def authorize(actor):
            # 与管理员删除用户共用公司行锁：等并发的角色变更提交后再按最新角色授权，保留最后管理员保护。
            Company.objects.select_for_update().get(pk=1)
            actor.refresh_from_db()
            require_role(actor, ADMIN)

        return perform(
            actor=request.user,
            key=request.headers.get('Idempotency-Key'),
            operation=operation,
            payload={**payload, 'data': receipt_data(request.data)},
            authorize=authorize,
            execute=execute,
        )

    def create(self, request, *args, **kwargs):
        def execute(actor):
            serializer = self.get_serializer(data=request.data)
            serializer.is_valid(raise_exception=True)
            user = serializer.save()
            AuditLog.objects.create(
                actor=actor,
                operation='user.create',
                resource=f'user:{user.pk}',
                detail={'management_reports': user.management_reports, 'roles': sorted(roles(user))},
            )
            return serializer.data

        return Response(self._write(request, 'user.create', {}, execute), status=201)

    def update(self, request, *args, **kwargs):
        def execute(actor):
            user = User.objects.select_for_update().get(pk=self.get_object().pk)
            serializer = self.get_serializer(user, data=request.data, partial=True)
            serializer.is_valid(raise_exception=True)
            data = serializer.validated_data
            target_roles = {data.get('role', role(user)), *data.get('additional_roles', user.additional_roles)}
            removing_admin = (not data.get('is_active', user.is_active)) or 'admin' not in target_roles
            if user.is_active and has_role(user, ADMIN) and removing_admin:
                other_admin = (
                    User.objects.filter(is_active=True)
                    .filter(Q(role='admin') | Q(additional_roles__contains=['admin']) | Q(is_superuser=True))
                    .exclude(pk=user.pk)
                    .exists()
                )
                if not other_admin:
                    raise ValidationError('至少保留一位启用的管理员。')
            if (
                has_role(user, OPERATION_ROLES)
                and data.get('is_active', user.is_active)
                and not (target_roles & OPERATION_ROLES)
            ):
                from apps.business.models import Project

                supervising = [
                    project.code
                    for project in Project.objects.filter(status__in=['active', 'delivering', 'warranty'])
                    .exclude(task_supervisors={})
                    .only('code', 'task_supervisors')
                    .order_by('code')
                    if user.pk in project.task_supervisors.values()
                ]
                if supervising:
                    codes = '、'.join(supervising[:5]) + (' 等' if len(supervising) > 5 else '')
                    raise Conflict(
                        f'该人员仍是项目 {codes} 的专业主管，请先在项目中调整专业主管设置，再移除其业务岗位。'
                    )
            previous_reports = user.management_reports
            previous_roles = sorted(roles(user))
            serializer.save()
            AuditLog.objects.create(
                actor=actor,
                operation='user.update',
                resource=f'user:{user.pk}',
                detail={
                    'fields': sorted(k for k in data if k != 'password'),
                    'management_reports': {'before': previous_reports, 'after': user.management_reports},
                    'roles': {'before': previous_roles, 'after': sorted(roles(user))},
                },
            )
            return serializer.data

        return Response(self._write(request, 'user.update', {'user': self.kwargs.get('pk')}, execute))
