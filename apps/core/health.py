"""Health endpoints cho Kubernetes probe và ELB health check.

Xử lý ở middleware (đứng đầu MIDDLEWARE) để không đi qua kiểm tra
ALLOWED_HOSTS: kubelet gọi probe bằng IP của pod làm Host header.

- /healthz: liveness - process còn phục vụ được request.
- /readyz:  readiness - kết nối được PostgreSQL. Không kiểm tra Redis vì
  Redis chỉ phục vụ chat realtime; Redis lỗi không được kéo cả site ra khỏi ELB.
"""
import logging

from django.db import connection
from django.http import JsonResponse

logger = logging.getLogger(__name__)


class HealthCheckMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.path == '/healthz':
            return JsonResponse({'status': 'ok'})
        if request.path == '/readyz':
            return self._readiness()
        return self.get_response(request)

    @staticmethod
    def _readiness():
        try:
            with connection.cursor() as cursor:
                cursor.execute('SELECT 1')
        except Exception:
            logger.exception('Readiness check failed: database unavailable')
            return JsonResponse({'status': 'unavailable', 'database': 'down'}, status=503)
        return JsonResponse({'status': 'ok', 'database': 'up'})
