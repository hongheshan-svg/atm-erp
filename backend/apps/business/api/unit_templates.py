from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from ..services import unit_templates
from .common import key


class UnitTemplateListView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response(unit_templates.list_templates(request.user, request.query_params))

    def post(self, request):
        return Response(unit_templates.create_template(request.user, key(request), request.data), status=201)


class UnitTemplateDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        return Response(unit_templates.detail_template(request.user, pk))

    def patch(self, request, pk):
        return Response(unit_templates.update_template(request.user, key(request), pk, request.data))


class QuoteCostRollupView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        return Response(unit_templates.rollup_cost(request.user, request.data))


class SaleEstimateBOMSaveView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        return Response(unit_templates.save_estimate_bom(request.user, key(request), pk, request.data))
