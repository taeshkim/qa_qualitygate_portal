"""AI Connect (MCP) 라우팅 (`/api/v2/mcp/` — `/ci-api/mcp/` 와 공유). 명세는 views/mcp.py·mcp.py 참조."""

from __future__ import annotations

from django.urls import path

from .views import mcp

app_name = "api_v2_mcp"

urlpatterns = [
    path("mcp/setup/<str:token>.sh", mcp.McpSetupShView.as_view(), name="mcp_setup_sh"),
    path("mcp/setup/<str:token>.ps1", mcp.McpSetupPs1View.as_view(), name="mcp_setup_ps1"),
    path("mcp/server.py", mcp.McpServerPyView.as_view(), name="mcp_server_py"),
    path("mcp/report/", mcp.McpReportView.as_view(), name="mcp_report"),
]
