from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import projects_for, require_reports

from .api.common import ExportThrottle
from .services.reports import company_overview, summary
from .services.tabular import export_rows


class ReportsView(APIView):
    def get_throttles(self):
        # 导出要汇总全部项目，与其他导出共用导出限流。
        throttles = super().get_throttles()
        return [*throttles, ExportThrottle()] if self.request.query_params.get('file_format') else throttles

    def get(self, request):
        require_reports(request.user)
        if request.query_params.get('view'):
            from .services.attention import projection

            if request.query_params.get('file_format'):
                return projection(request.query_params, export=True)
            return Response(projection(request.query_params))
        if request.query_params.get('file_format'):
            data = summary(request.query_params, export=True)
            rows = [{'record_type': '项目', **row} for row in data['results']]
            rows.append(
                {
                    'record_type': '合计',
                    'name': '当前筛选全部项目',
                    **{
                        key: value
                        for key, value in data['summary'].items()
                        if key
                        in {
                            'contract_amount',
                            'actual_cost',
                            'committed_cost',
                            'receivable',
                            'payable',
                            'overdue_receivable',
                            'overdue_payable',
                            'refund_out',
                            'refund_in',
                        }
                    },
                }
            )
            return export_rows(
                'reports',
                rows,
                request.query_params['file_format'],
                ['code', 'name', 'contract_amount', 'actual_cost'],
            )
        from .models import Project

        data = summary(request.query_params)
        data['company'] = company_overview()
        shown = [*data['results'], *data['charts']['top_projects']]
        permitted = set(
            projects_for(request.user, Project.objects.filter(pk__in=[row['id'] for row in shown])).values_list(
                'pk', flat=True
            )
        )
        for row in shown:
            row['can_open'] = row['id'] in permitted
        return Response(data)
