import json

from rest_framework.exceptions import ValidationError
from rest_framework.parsers import JSONParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core import ai
from apps.core.permissions import PURCHASERS, PermissionMixin

from ..services import inquiries, procurement_rules, quote_compare, quote_reading, supplier_score
from .common import ImportThrottle, key


class ProcurementRuleView(APIView):
    """采购管控规则：采购与能看金额的岗位可查看，管理员可修改。"""

    def get(self, request):
        return Response(procurement_rules.settings_view(request.user))

    def post(self, request):
        return Response(procurement_rules.save_settings(request.user, request.data))


class SupplierScorecardView(APIView):
    def get(self, request):
        return Response(supplier_score.scorecard(request.user, request.query_params))


class InquiryView(APIView):
    def get(self, request):
        return Response(inquiries.listing(request.user, request.query_params))

    def post(self, request):
        return Response(inquiries.create(request.user, key(request), request.data), status=201)


class InquiryDetailView(APIView):
    def get(self, request, pk):
        return Response(inquiries.detail(request.user, pk))


class InquiryActionView(APIView):
    actions = {'quote': inquiries.quote, 'award': inquiries.award, 'cancel': inquiries.cancel}

    def post(self, request, pk, name):
        handler = self.actions.get(name)
        if handler is None:
            return Response({'detail': '不支持的操作。'}, status=404)
        return Response(handler(request.user, key(request), pk, request.data))


class InquiryQuoteReadView(PermissionMixin, APIView):
    """识别供应商报价单，返回可以预填进报价表的内容；不写入，仍由人在报价表里保存。"""

    read_roles = write_roles = PURCHASERS
    parser_classes = [MultiPartParser]
    throttle_classes = [ImportThrottle]

    def get(self, request, pk):
        return Response(ai.status())

    def post(self, request, pk):
        return Response(quote_reading.read_quote(request.user, pk, request.data, request.FILES.get('file')))


def _json_list(raw, field_name):
    if raw in (None, ''):
        return []
    if isinstance(raw, list):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except ValueError as exc:
            raise ValidationError({field_name: 'JSON 格式错误。'}) from exc
        if isinstance(parsed, list):
            return parsed
    raise ValidationError({field_name: '请提交数组格式。'})


class InquiryAICompareView(PermissionMixin, APIView):
    """多份供应商报价单（PDF/Excel/图片）与微信文字报价 AI 横向比价矩阵。"""

    read_roles = write_roles = PURCHASERS
    parser_classes = [MultiPartParser, JSONParser]
    throttle_classes = [ImportThrottle]

    def post(self, request, pk):
        uploads = request.FILES.getlist('files')
        if not uploads and request.FILES.get('file'):
            uploads = [request.FILES['file']]
        text_quotes = _json_list(request.data.get('text_quotes'), 'text_quotes')
        supplier_ids = _json_list(request.data.get('supplier_ids'), 'supplier_ids')
        return Response(
            quote_compare.compare_sources(
                request.user,
                pk,
                uploads=uploads,
                text_quotes=text_quotes,
                supplier_ids=supplier_ids,
            )
        )


class InquiryAIRegisterQuotesView(PermissionMixin, APIView):
    """确认横向比价结果并一次性批量登记到询价单。"""

    read_roles = write_roles = PURCHASERS

    def post(self, request, pk):
        return Response(quote_compare.register_compared_quotes(request.user, key(request), pk, request.data))


class PriceAgreementView(APIView):
    def get(self, request):
        return Response(inquiries.agreements(request.user, request.query_params))

    def post(self, request):
        return Response(inquiries.save_agreement(request.user, key(request), request.data), status=201)


class PriceAgreementRemoveView(APIView):
    def post(self, request, pk):
        return Response(inquiries.remove_agreement(request.user, key(request), pk, request.data))
