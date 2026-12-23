"""`/ci-api/` URL 라우팅 — 게이트웨이 로그인 예외 경로 전용 (config/urls_ci.py 에서 마운트).

`/api/v2/` 의 키 인증 업무 엔드포인트(meta/runs/controls/suites + health/me)와 동일한 뷰·이름을 쓴다.
문서(schema/docs/redoc)와 DB 내보내기(export)는 로그인 없이 열리는 경로에 둘 수 없어 제외한다.
"""

from __future__ import annotations

from django.urls import path

from .urls import ci_api_patterns
from .views import qs_access

app_name = "api_v2"

urlpatterns = [
    *ci_api_patterns,
    # QS(통합 스킬) 전용 서버 간 권한 조회 — 키 인증 API 가 아니라 별도 자격·출발지 제한을 쓰므로 /api/v2/ 와 공유하지 않는다.
    # 끝 슬래시 없는 경로 그대로만 받는다(QS 는 3xx 를 따라가지 않는다). 스위치가 꺼져 있으면 404.
    path("integration/mcp-access", qs_access.mcp_access, name="qs_mcp_access"),
]
