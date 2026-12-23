"""AI Connect (MCP) — 서비스(mcp.py) / ci-api 엔드포인트 / 포털 화면 뷰.

평문 토큰·키는 하드코딩하지 않는다 — 서비스가 돌려준 값을 변수로만 사용한다.
"""

from __future__ import annotations

import tempfile
from datetime import timedelta
from pathlib import Path
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.http import HttpResponse
from django.test import Client, TestCase
from django.utils import timezone

from apps.activitylog.models import ActivityLog
from apps.api_v2 import mcp as svc
from apps.api_v2 import scopes as S
from apps.api_v2.models import ApiKey, McpConnection

User = get_user_model()

SH_TMPL = "KEY=@@API_KEY@@\nBASE=@@BASE_URL@@\nSERVER=@@SERVER_URL@@\nUSER=@@USERNAME@@\nROLE=@@ROLE@@\n"


def _h(key):
    return {"HTTP_AUTHORIZATION": f"Bearer {key}"}


class _Base(TestCase):
    def setUp(self):
        cache.clear()  # IP throttle 격리
        self.admin = User.objects.create_user(username="adm", password="pw", role="qpe_admin", email="adm@worxphere.ai")
        self.admin2 = User.objects.create_user(username="adm2", password="pw", role="qpe_admin", email="adm2@worxphere.ai")
        self.ops = User.objects.create_user(username="ops", password="pw", role="qpe_ops", email="ops@worxphere.ai")
        self.viewer = User.objects.create_user(username="vw", password="pw", role="viewer", email="vw@worxphere.ai")
        self.client = Client()
        self._assets = tempfile.TemporaryDirectory()
        self.addCleanup(self._assets.cleanup)
        assets = Path(self._assets.name)
        (assets / "setup.sh.tmpl").write_text(SH_TMPL, encoding="utf-8")
        (assets / "setup.ps1.tmpl").write_text(SH_TMPL, encoding="utf-8")
        (assets / "qg_mcp.py").write_text("# fake server\n", encoding="utf-8")
        p = mock.patch("apps.api_v2.views.mcp.ASSETS_DIR", assets)
        p.start()
        self.addCleanup(p.stop)

    def _token(self, user):
        conn = svc.get_or_create_connection(user)
        svc.enable(conn)
        return conn, svc.create_setup_token(conn)


class ScopesTests(_Base):
    def test_scopes_by_role(self):
        """AI Connect 는 QPE Admin 전용 — 비-admin 은 스코프 없음."""
        self.assertEqual(svc.scopes_for_user(self.viewer), [])
        self.assertEqual(svc.scopes_for_user(self.ops), [])
        adm = svc.scopes_for_user(self.admin)
        self.assertEqual(adm, [S.META_READ, S.RUNS_READ, S.RUNS_TRIGGER, S.RUNS_CONTROL, S.OWNERS_MANAGE])
        self.assertNotIn(S.EXPORT_READ, adm)
        self.assertNotIn(S.WILDCARD, adm)

    def test_superuser_counts_as_admin(self):
        su = User.objects.create_user(username="su", password="pw", role="qpe_ops", is_superuser=True)
        self.assertIn(S.OWNERS_MANAGE, svc.scopes_for_user(su))


class ServiceTests(_Base):
    def test_non_admin_cannot_enable_create_or_consume(self):
        for user in (self.viewer, self.ops):
            conn = svc.get_or_create_connection(user)
            for fn in (svc.enable, svc.create_setup_token):
                with self.assertRaises(svc.McpSetupError) as cm:
                    fn(conn)
                self.assertEqual((cm.exception.code, cm.exception.http_status), ("role_denied", 403))
            conn.refresh_from_db()
            self.assertFalse(conn.enabled)

    def test_demoted_user_token_not_consumed(self):
        conn, token = self._token(self.admin)
        User.objects.filter(pk=self.admin.pk).update(role="qpe_ops")  # 시그널 없이 강등
        with self.assertRaises(svc.McpSetupError) as cm:
            svc.consume_setup_token(token, "unix")
        self.assertEqual((cm.exception.code, cm.exception.http_status), ("role_denied", 403))
        conn.refresh_from_db()
        self.assertIsNone(conn.token_used_at)
        self.assertFalse(ApiKey.objects.filter(user=self.admin).exists())

    def test_create_token_requires_enabled(self):
        conn = svc.get_or_create_connection(self.admin)
        with self.assertRaises(svc.McpSetupError) as cm:
            svc.create_setup_token(conn)
        self.assertEqual((cm.exception.code, cm.exception.http_status), ("mcp_disabled", 403))

    def test_token_stored_as_hash_only(self):
        conn, token = self._token(self.admin)
        conn.refresh_from_db()
        self.assertNotEqual(conn.token_hash, token)
        self.assertEqual(len(conn.token_hash), 64)
        self.assertEqual(
            conn.token_expires_at - conn.token_created_at, timedelta(minutes=svc.SETUP_TOKEN_TTL_MINUTES)
        )
        # DB 어느 컬럼에도 평문 토큰이 없다.
        for field in McpConnection._meta.concrete_fields:
            self.assertNotIn(token, str(getattr(conn, field.attname)))

    def test_new_token_overwrites_previous(self):
        conn, first = self._token(self.admin)
        second = svc.create_setup_token(conn)
        with self.assertRaises(svc.McpSetupError) as cm:
            svc.consume_setup_token(first, "unix")
        self.assertEqual(cm.exception.code, "token_invalid")
        svc.consume_setup_token(second, "unix")

    def test_consume_issues_key_with_admin_scopes(self):
        for user, expected in ((self.admin, 5), (self.admin2, 5)):
            conn, token = self._token(user)
            conn, key_plain = svc.consume_setup_token(token, "windows")
            key = ApiKey.find_by_plaintext(key_plain)
            self.assertIsNotNone(key)
            self.assertEqual(key.pk, conn.api_key_id)
            self.assertEqual(key.name, f"MCP · {user.username}")
            self.assertEqual(len(key.scopes), expected)
            self.assertEqual(conn.client_os, "windows")
            self.assertIsNotNone(conn.token_used_at)
            self.assertTrue(key.expires_at > timezone.now() + timedelta(days=89))

    def test_consume_single_use(self):
        _, token = self._token(self.admin)
        svc.consume_setup_token(token, "unix")
        with self.assertRaises(svc.McpSetupError) as cm:
            svc.consume_setup_token(token, "unix")
        self.assertEqual((cm.exception.code, cm.exception.http_status), ("token_used", 410))

    def test_consume_expired(self):
        conn, token = self._token(self.admin)
        McpConnection.objects.filter(pk=conn.pk).update(token_expires_at=timezone.now() - timedelta(seconds=1))
        with self.assertRaises(svc.McpSetupError) as cm:
            svc.consume_setup_token(token, "unix")
        self.assertEqual((cm.exception.code, cm.exception.http_status), ("token_expired", 410))
        self.assertEqual(ApiKey.objects.filter(user=self.admin).count(), 0)

    def test_consume_invalid(self):
        for bad in ("", "nope", "x" * 43):
            with self.assertRaises(svc.McpSetupError) as cm:
                svc.consume_setup_token(bad, "unix")
            self.assertEqual((cm.exception.code, cm.exception.http_status), ("token_invalid", 404))

    def test_consume_disabled_or_inactive_user(self):
        conn, token = self._token(self.admin)
        McpConnection.objects.filter(pk=conn.pk).update(enabled=False)
        with self.assertRaises(svc.McpSetupError) as cm:
            svc.consume_setup_token(token, "unix")
        self.assertEqual((cm.exception.code, cm.exception.http_status), ("mcp_disabled", 403))
        McpConnection.objects.filter(pk=conn.pk).update(enabled=True)
        User.objects.filter(pk=self.admin.pk).update(is_active=False)
        with self.assertRaises(svc.McpSetupError) as cm:
            svc.consume_setup_token(token, "unix")
        self.assertEqual(cm.exception.code, "mcp_disabled")

    def test_reissue_revokes_previous_mcp_key(self):
        conn, token = self._token(self.admin)
        conn, old_plain = svc.consume_setup_token(token, "unix")
        old = ApiKey.find_by_plaintext(old_plain)
        token2 = svc.create_setup_token(conn)
        conn, new_plain = svc.consume_setup_token(token2, "unix")
        old.refresh_from_db()
        self.assertTrue(old.is_revoked)
        new = ApiKey.find_by_plaintext(new_plain)
        self.assertFalse(new.is_revoked)
        self.assertEqual(conn.api_key_id, new.pk)
        self.assertEqual(ApiKey.objects.filter(user=self.admin, name="MCP · adm", revoked_at=None).count(), 1)

    def test_long_username_reinstall(self):
        """username 이 길어 키 이름이 80자로 잘려도 재설치(이전 키 회수 + 새 키 발급)가 된다."""
        user = User.objects.create_user(username="u" * 140, password="pw", role="qpe_admin")
        names = set()
        for _ in range(3):
            conn, token = self._token(user)
            conn, key_plain = svc.consume_setup_token(token, "unix")
            names.add(conn.api_key.name)
        self.assertEqual(len(names), 1)
        self.assertEqual(next(iter(names)), svc.mcp_key_name(user.username))
        self.assertLessEqual(len(next(iter(names))), 80)
        keys = ApiKey.objects.filter(user=user)
        self.assertEqual(keys.count(), 3)
        self.assertEqual(keys.filter(revoked_at=None).count(), 1)
        self.assertEqual(len({k.name for k in keys}), 3)  # 이름 유일성 유지

    def test_name_collision_rolls_back_token(self):
        conn, token = self._token(self.admin)
        from django.db import IntegrityError

        with mock.patch("apps.api_v2.mcp.ApiKey.issue", side_effect=IntegrityError("dup")):
            with self.assertRaises(svc.McpSetupError) as cm:
                svc.consume_setup_token(token, "unix")
        self.assertEqual((cm.exception.code, cm.exception.http_status), ("setup_conflict", 409))
        conn.refresh_from_db()
        self.assertIsNone(conn.token_used_at)  # 롤백 — 다시 시도 가능

    def test_enable_disable_token_activity_logged_without_plaintext(self):
        conn, token = self._token(self.admin)
        svc.disable(conn)
        details = list(ActivityLog.objects.filter(user=self.admin).values_list("action", "detail"))
        self.assertIn(("update", "mcp=enabled"), details)
        self.assertIn(("create", f"mcp=setup_token_created ttl={svc.SETUP_TOKEN_TTL_MINUTES}m"), details)
        self.assertIn(("update", "mcp=disabled"), details)
        for log in ActivityLog.objects.all():
            self.assertNotIn(token, f"{log.detail}{log.target_name}{log.target_id}")

    def test_manual_keys_untouched(self):
        manual, _ = ApiKey.issue(user=self.admin, name="jenkins", scopes=[S.META_READ])
        _, token = self._token(self.admin)
        svc.consume_setup_token(token, "unix")
        manual.refresh_from_db()
        self.assertFalse(manual.is_revoked)

    def test_disable_revokes_key_and_clears_token(self):
        conn, token = self._token(self.admin)
        conn, _ = svc.consume_setup_token(token, "unix")
        key = conn.api_key
        svc.report_stage(conn, "registered", clients=["cursor"])
        svc.disable(conn)
        conn.refresh_from_db()
        key.refresh_from_db()
        self.assertTrue(key.is_revoked)
        self.assertFalse(conn.enabled)
        self.assertEqual(conn.token_hash, "")
        self.assertIsNone(conn.api_key_id)
        self.assertIsNone(conn.registered_at)
        self.assertEqual(conn.registered_clients, [])
        with self.assertRaises(svc.McpSetupError):
            svc.consume_setup_token(token, "unix")

    def test_activity_log_has_no_plaintext(self):
        _, token = self._token(self.admin)
        _, key_plain = svc.consume_setup_token(token, "unix")
        logs = list(ActivityLog.objects.all())
        self.assertTrue(logs)
        for log in logs:
            for field in (log.detail, log.target_name, log.target_id):
                self.assertNotIn(token, field)
                self.assertNotIn(key_plain, field)
        self.assertIn("prefix=", ActivityLog.objects.get(action=ActivityLog.Action.API_KEY_CREATED).detail)

    def test_no_plaintext_key_in_db(self):
        _, token = self._token(self.admin)
        _, key_plain = svc.consume_setup_token(token, "unix")
        secret = key_plain.split("_", 2)[2]
        key = ApiKey.objects.get(user=self.admin)
        for field in ApiKey._meta.concrete_fields:
            self.assertNotIn(secret, str(getattr(key, field.attname)))


class SetupEndpointTests(_Base):
    def _get(self, path, **kw):
        return self.client.get(path, **kw)

    def test_setup_sh_on_both_prefixes(self):
        for prefix in ("/api/v2", "/ci-api"):
            _, token = self._token(self.admin)
            resp = self._get(f"{prefix}/mcp/setup/{token}.sh")
            self.assertEqual(resp.status_code, 200, resp.content)
            self.assertTrue(resp["Content-Type"].startswith("text/plain"))
            self.assertEqual(resp["Cache-Control"], "no-store")
            body = resp.content.decode()
            self.assertNotIn("@@", body)
            key_plain = body.split("KEY=")[1].splitlines()[0]
            self.assertTrue(ApiKey.find_by_plaintext(key_plain).is_active)
            self.assertIn("USER=adm", body)
            self.assertIn("ROLE=qpe_admin", body)
            self.assertIn("/ci-api/mcp/server.py", body)

    def test_setup_ps1_records_windows(self):
        conn, token = self._token(self.admin)
        resp = self._get(f"/ci-api/mcp/setup/{token}.ps1")
        self.assertEqual(resp.status_code, 200)
        conn.refresh_from_db()
        self.assertEqual(conn.client_os, "windows")

    def test_second_use_410_invalid_404(self):
        _, token = self._token(self.admin)
        self.assertEqual(self._get(f"/ci-api/mcp/setup/{token}.sh").status_code, 200)
        resp = self._get(f"/ci-api/mcp/setup/{token}.sh")
        self.assertEqual(resp.status_code, 410)
        self.assertNotIn(b"qgp_", resp.content)
        self.assertEqual(self._get("/ci-api/mcp/setup/doesnotexist.sh").status_code, 404)

    def test_expired_410_and_disabled_403(self):
        conn, token = self._token(self.admin)
        McpConnection.objects.filter(pk=conn.pk).update(token_expires_at=timezone.now() - timedelta(minutes=1))
        self.assertEqual(self._get(f"/ci-api/mcp/setup/{token}.sh").status_code, 410)
        conn2, token2 = self._token(self.admin2)
        McpConnection.objects.filter(pk=conn2.pk).update(enabled=False)
        self.assertEqual(self._get(f"/ci-api/mcp/setup/{token2}.sh").status_code, 403)

    def test_demoted_users_token_rejected_403_and_not_consumed(self):
        conn, token = self._token(self.admin2)
        User.objects.filter(pk=self.admin2.pk).update(role="viewer")
        for prefix in ("/ci-api", "/api/v2"):
            resp = self._get(f"{prefix}/mcp/setup/{token}.sh")
            self.assertEqual(resp.status_code, 403)
            self.assertTrue(resp["Content-Type"].startswith("text/plain"))
            self.assertIn("role_denied", resp.content.decode())
        conn.refresh_from_db()
        self.assertIsNone(conn.token_used_at)
        self.assertFalse(ApiKey.objects.filter(user=self.admin2).exists())

    def test_missing_template_does_not_consume_token(self):
        conn, token = self._token(self.admin)
        with mock.patch("apps.api_v2.views.mcp.ASSETS_DIR", Path(self._assets.name) / "nope"):
            self.assertEqual(self._get(f"/ci-api/mcp/setup/{token}.sh").status_code, 503)
        conn.refresh_from_db()
        self.assertIsNone(conn.token_used_at)

    def test_unsafe_username_is_sanitized(self):
        user = User.objects.create_user(username="a$(rm)b", password="pw", role="qpe_admin")
        _, token = self._token(user)
        body = self._get(f"/ci-api/mcp/setup/{token}.sh").content.decode()
        self.assertIn("USER=a__rm_b", body)
        self.assertNotIn("$(", body)

    def test_unsafe_base_url_rejected_before_consuming_token(self):
        conn, token = self._token(self.admin)
        with self.settings(CI_API_BASE='https://x.test/ci-api"; rm -rf /'):
            resp = self._get(f"/ci-api/mcp/setup/{token}.sh")
        self.assertEqual(resp.status_code, 503)
        self.assertFalse(ApiKey.objects.filter(user=self.admin).exists())
        conn.refresh_from_db()
        self.assertIsNone(conn.token_used_at)  # 설정 오류로 토큰이 소진되지 않는다
        self.assertEqual(self._get(f"/ci-api/mcp/setup/{token}.sh").status_code, 200)

    def test_head_and_options_do_not_consume_token(self):
        conn, token = self._token(self.admin)
        for prefix in ("/ci-api", "/api/v2"):
            for method in (self.client.head, self.client.options):
                resp = method(f"{prefix}/mcp/setup/{token}.sh")
                self.assertEqual(resp.status_code, 405)
                resp = method(f"{prefix}/mcp/setup/{token}.ps1")
                self.assertEqual(resp.status_code, 405)
        conn.refresh_from_db()
        self.assertIsNone(conn.token_used_at)
        self.assertFalse(ApiKey.objects.filter(user=self.admin).exists())
        self.assertEqual(self._get(f"/ci-api/mcp/setup/{token}.sh").status_code, 200)

    def test_ci_api_ignores_cookie_session(self):
        # 세션 로그인 상태여도 토큰 URL 은 인증 없이 동작 (쿠키는 /ci-api/ 에서 제거됨).
        self.client.force_login(self.viewer)
        _, token = self._token(self.admin)
        self.assertEqual(self._get(f"/ci-api/mcp/setup/{token}.sh").status_code, 200)

    def test_throttle_per_ip(self):
        cache.clear()
        statuses = [self._get("/ci-api/mcp/setup/bad.sh").status_code for _ in range(31)]
        self.assertEqual(statuses[:30], [404] * 30)
        self.assertEqual(statuses[30], 429)

    def test_server_py(self):
        resp = self._get("/ci-api/mcp/server.py")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp["Content-Type"].startswith("text/plain"))
        self.assertIn(b"fake server", resp.content)
        with mock.patch("apps.api_v2.views.mcp.ASSETS_DIR", Path(self._assets.name) / "nope"):
            self.assertEqual(self._get("/ci-api/mcp/server.py").status_code, 404)

    def test_not_in_swagger_schema(self):
        self.client.force_login(self.admin)
        schema = self.client.get("/api/v2/schema/?format=json").content.decode()
        self.assertNotIn("/mcp/", schema)


class ReportEndpointTests(_Base):
    def _installed(self, user):
        conn, token = self._token(user)
        conn, key = svc.consume_setup_token(token, "unix")
        return conn, key

    def _post(self, key, body, prefix="/ci-api"):
        return self.client.post(f"{prefix}/mcp/report/", body, content_type="application/json", **_h(key))

    def test_registered_then_verified(self):
        conn, key = self._installed(self.admin)
        resp = self._post(key, {"stage": "registered", "clients": ["claude-code", "cursor", "evil"], "os": "unix"})
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        self.assertEqual((data["ok"], data["stage"], data["user"], data["role"]), (True, "registered", "adm", "qpe_admin"))
        self.assertEqual(len(data["scopes"]), 5)
        conn.refresh_from_db()
        self.assertIsNotNone(conn.registered_at)
        self.assertEqual(conn.registered_clients, ["claude-code", "cursor"])
        self.assertIsNone(conn.verified_at)
        resp = self._post(key, {"stage": "verified", "mcp_version": "1"}, prefix="/api/v2")
        self.assertEqual(resp.status_code, 200)
        conn.refresh_from_db()
        self.assertIsNotNone(conn.verified_at)

    def test_empty_or_unknown_clients_do_not_register(self):
        conn, key = self._installed(self.admin)
        for clients in ([], ["evil"], ["", "x"]):
            resp = self._post(key, {"stage": "registered", "clients": clients, "os": "unix"})
            self.assertEqual(resp.status_code, 200, resp.content)
            self.assertIs(resp.json()["registered"], False)
        resp = self._post(key, {"stage": "registered", "os": "unix"})  # clients 생략
        self.assertIs(resp.json()["registered"], False)
        conn.refresh_from_db()
        self.assertIsNone(conn.registered_at)
        self.assertEqual(conn.registered_clients, [])
        resp = self._post(key, {"stage": "registered", "clients": ["codex"]})
        self.assertIs(resp.json()["registered"], True)
        conn.refresh_from_db()
        self.assertIsNotNone(conn.registered_at)

    def test_manual_key_rejected(self):
        self._installed(self.admin)
        _, manual = ApiKey.issue(user=self.admin, name="manual", scopes=[S.META_READ])
        resp = self._post(manual, {"stage": "verified"})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["error"]["code"], "not_mcp_key")

    def test_other_users_mcp_key_cannot_report_for_me(self):
        conn_o, _ = self._installed(self.admin)
        _, other_key = self._installed(self.admin2)
        self._post(other_key, {"stage": "verified"})
        conn_o.refresh_from_db()
        self.assertIsNone(conn_o.verified_at)

    def test_old_revoked_key_rejected(self):
        conn, old = self._installed(self.admin)
        token = svc.create_setup_token(conn)
        svc.consume_setup_token(token, "unix")
        self.assertEqual(self._post(old, {"stage": "verified"}).status_code, 401)

    def test_auth_and_validation(self):
        self.assertEqual(self.client.post("/ci-api/mcp/report/", {}, content_type="application/json").status_code, 401)
        _, key = self._installed(self.admin)
        resp = self._post(key, {"stage": "bogus"})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["error"]["code"], "invalid_parameters")

    def test_non_admin_manual_key_report_is_role_denied(self):
        for user in (self.viewer, self.ops):
            _, manual = ApiKey.issue(user=user, name="manual", scopes=[S.META_READ])
            for prefix in ("/ci-api", "/api/v2"):
                resp = self._post(manual, {"stage": "registered", "clients": ["codex"]}, prefix=prefix)
                self.assertEqual(resp.status_code, 403)
                self.assertEqual(resp.json()["error"]["code"], "role_denied")


class DemotedMcpKeyTests(_Base):
    """강등(비-admin)된 소유자의 MCP 키는 회수 전이라도 인증 단계에서 거절 — /ci-api/ 와 /api/v2/ 양쪽."""

    def test_demoted_owner_mcp_key_rejected_everywhere(self):
        conn, token = self._token(self.admin)
        conn, key = svc.consume_setup_token(token, "unix")
        for prefix in ("/ci-api", "/api/v2"):
            self.assertEqual(self.client.get(f"{prefix}/me/", **_h(key)).status_code, 200)
        User.objects.filter(pk=self.admin.pk).update(role="qpe_ops")  # 시그널 없이 강등 — 인증이 막아야 한다
        for role in ("qpe_ops", "viewer"):
            User.objects.filter(pk=self.admin.pk).update(role=role)
            for prefix in ("/ci-api", "/api/v2"):
                for path in ("me/", "gates/", "owners/"):
                    resp = self.client.get(f"{prefix}/{path}", **_h(key))
                    self.assertEqual(resp.status_code, 403, (prefix, path, role))
                    self.assertEqual(resp.json()["error"]["code"], "role_denied")
                resp = self.client.post(f"{prefix}/mcp/report/", {"stage": "verified"},
                                        content_type="application/json", **_h(key))
                self.assertEqual(resp.status_code, 403)
        # 다시 admin 이 되면 (회수 전이라면) 동작
        User.objects.filter(pk=self.admin.pk).update(role="qpe_admin")
        self.assertEqual(self.client.get("/ci-api/me/", **_h(key)).status_code, 200)

    def test_non_mcp_keys_of_non_admin_are_unaffected(self):
        _, manual = ApiKey.issue(user=self.ops, name="jenkins", scopes=[S.META_READ])
        self.assertEqual(self.client.get("/ci-api/me/", **_h(manual)).status_code, 200)
        # 이름만 'MCP · ' 로 시작하고 연결되지 않은 수동 키도 영향 없음
        _, fake = ApiKey.issue(user=self.ops, name="MCP · manual", scopes=[S.META_READ])
        self.assertEqual(self.client.get("/ci-api/me/", **_h(fake)).status_code, 200)

    def test_no_extra_query_for_regular_keys(self):
        _, manual = ApiKey.issue(user=self.admin, name="jenkins", scopes=[S.META_READ])
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        with CaptureQueriesContext(connection) as ctx:
            self.client.get("/ci-api/me/", **_h(manual))
        self.assertFalse([q for q in ctx.captured_queries if "api_v2_mcpconnection" in q["sql"]])


class RevokeNonAdminTests(_Base):
    def _legacy_connection(self, user, name_only=False):
        """비-admin 이 (과거에) 갖고 있던 MCP 연결/키를 직접 만든다 (enable 은 admin 만 가능)."""
        conn = McpConnection.objects.create(user=user, enabled=not name_only)
        key, plain = ApiKey.issue(user=user, name=svc.mcp_key_name(user.username), scopes=[S.META_READ, S.RUNS_READ])
        if not name_only:
            conn.api_key = key
            conn.token_hash = "x" * 64
            conn.token_created_at = timezone.now()
            conn.registered_at = timezone.now()
            conn.registered_clients = ["cursor"]
            conn.verified_at = timezone.now()
            conn.save()
        return conn, key

    def test_revoke_for_non_admins_only_touches_non_admin(self):
        conn_v, key_v = self._legacy_connection(self.viewer)
        conn_o, key_o = self._legacy_connection(self.ops)
        conn_a, token = self._token(self.admin)
        conn_a, _ = svc.consume_setup_token(token, "unix")
        key_a = conn_a.api_key
        su = User.objects.create_user(username="su2", password="pw", role="viewer", is_superuser=True)
        conn_su, token_su = self._token(su)
        conn_su, _ = svc.consume_setup_token(token_su, "unix")
        manual, _ = ApiKey.issue(user=self.viewer, name="jenkins", scopes=[S.META_READ])

        users, keys = svc.revoke_mcp_for_non_admins()
        self.assertEqual((users, keys), (2, 2))
        for conn, key in ((conn_v, key_v), (conn_o, key_o)):
            conn.refresh_from_db()
            key.refresh_from_db()
            self.assertTrue(key.is_revoked)
            self.assertFalse(conn.enabled)
            self.assertIsNone(conn.api_key_id)
            self.assertEqual(conn.token_hash, "")
            self.assertIsNone(conn.registered_at)
            self.assertIsNone(conn.verified_at)
            self.assertEqual(conn.registered_clients, [])
        for conn in (conn_a, conn_su):
            conn.refresh_from_db()
            self.assertTrue(conn.enabled)
            self.assertFalse(conn.api_key.is_revoked)
        key_a.refresh_from_db()
        self.assertFalse(key_a.is_revoked)
        manual.refresh_from_db()
        self.assertFalse(manual.is_revoked)  # 수동 발급 키는 건드리지 않는다
        self.assertEqual(svc.revoke_mcp_for_non_admins(), (0, 0))  # 멱등

    def test_revokes_named_key_without_connection_record(self):
        key, _ = ApiKey.issue(user=self.viewer, name=svc.mcp_key_name("vw"), scopes=[S.META_READ])
        self.assertEqual(svc.revoke_mcp_for_non_admins(), (1, 1))
        key.refresh_from_db()
        self.assertTrue(key.is_revoked)

    def test_management_command(self):
        from django.core.management import call_command
        from io import StringIO

        _, key = self._legacy_connection(self.ops)
        out = StringIO()
        call_command("revoke_mcp_non_admin", stdout=out)
        key.refresh_from_db()
        self.assertTrue(key.is_revoked)
        self.assertIn("사용자 1명", out.getvalue())

    def test_activity_log_has_prefix_only(self):
        _, key = self._legacy_connection(self.viewer)
        svc.revoke_mcp_for_non_admins()
        log = ActivityLog.objects.get(action=ActivityLog.Action.API_KEY_REVOKED, detail__contains="mcp_non_admin")
        self.assertIn(key.key_prefix, log.detail)

    def test_demotion_signal_revokes(self):
        conn, token = self._token(self.admin2)
        conn, key_plain = svc.consume_setup_token(token, "unix")
        key = conn.api_key
        # last_login 같은 부분 저장은 영향 없음
        self.admin2.save(update_fields=["last_login"])
        key.refresh_from_db()
        self.assertFalse(key.is_revoked)
        # admin 유지한 채 일반 저장도 영향 없음
        self.admin2.save()
        key.refresh_from_db()
        self.assertFalse(key.is_revoked)
        # 강등
        self.admin2.role = "qpe_ops"
        self.admin2.save()
        key.refresh_from_db()
        conn.refresh_from_db()
        self.assertTrue(key.is_revoked)
        self.assertFalse(conn.enabled)
        self.assertEqual(conn.token_hash, "")
        self.assertIsNone(conn.api_key_id)
        self.assertEqual(self.client.get("/ci-api/me/", **_h(key_plain)).status_code, 401)

    def test_demotion_signal_noop_without_connection(self):
        before = ActivityLog.objects.count()
        self.ops.role = "viewer"
        self.ops.save()
        self.assertEqual(ActivityLog.objects.count(), before)

    def test_migration_0003_logic(self):
        """마이그레이션 0003 의 함수를 현재 모델(apps 레지스트리)로 실행해 같은 기준으로 회수되는지 확인."""
        import importlib

        from django.apps import apps as django_apps

        mig = importlib.import_module("apps.api_v2.migrations.0003_revoke_mcp_for_non_admin")
        conn_v, key_v = self._legacy_connection(self.viewer)
        conn_n, key_n = self._legacy_connection(self.ops, name_only=True)
        conn_a, token = self._token(self.admin)
        conn_a, _ = svc.consume_setup_token(token, "unix")
        su = User.objects.create_user(username="su3", password="pw", role="viewer", is_superuser=True)
        key_su, _ = ApiKey.issue(user=su, name=svc.mcp_key_name("su3"), scopes=[S.META_READ])

        mig.revoke_for_non_admins(django_apps, None)

        for conn in (conn_v, conn_n):
            conn.refresh_from_db()
            self.assertFalse(conn.enabled)
            self.assertEqual(conn.token_hash, "")
        for key in (key_v, key_n):
            key.refresh_from_db()
            self.assertTrue(key.is_revoked)
        conn_a.refresh_from_db()
        key_su.refresh_from_db()
        self.assertTrue(conn_a.enabled)
        self.assertFalse(conn_a.api_key.is_revoked)
        self.assertFalse(key_su.is_revoked)


class PortalViewTests(_Base):
    """accounts:mcp_* — 템플릿(accounts/mcp_connect.html)은 프론트 담당이라 render 를 가로채 context 를 검증한다."""

    def setUp(self):
        super().setUp()
        self.captured = []

        def fake_render(request, template, context=None, *a, **kw):
            self.captured.append((template, context))
            return HttpResponse("rendered")

        p = mock.patch("apps.accounts.views.render", side_effect=fake_render)
        p.start()
        self.addCleanup(p.stop)

    def _ctx(self):
        return self.captured[-1][1]

    def test_login_required(self):
        for url in ("/accounts/mcp/", "/accounts/mcp/status/"):
            self.assertEqual(self.client.get(url).status_code, 302)
        self.assertEqual(self.client.post("/accounts/mcp/toggle/", {"enabled": "1"}).status_code, 302)
        self.assertFalse(McpConnection.objects.exists())

    def test_page_for_admin(self):
        self.client.force_login(self.admin)
        resp = self.client.get("/accounts/mcp/")
        self.assertEqual(resp.status_code, 200)
        ctx = self._ctx()
        self.assertEqual(self.captured[-1][0], "accounts/mcp_connect.html")
        self.assertFalse(ctx["enabled"])
        self.assertIsNone(ctx["conn"])
        self.assertIsNone(ctx["setup_commands"])
        self.assertEqual(ctx["token_ttl_minutes"], 30)
        self.assertEqual([s["key"] for s in ctx["steps"]], ["created", "fetched", "registered", "verified"])
        self.assertTrue(all(r["granted"] for r in ctx["scope_rows"]))
        self.assertEqual(len(ctx["scope_rows"]), 5)
        self.assertTrue(all(g["available"] for g in ctx["tool_groups"]))

    def test_superuser_with_non_admin_role_is_allowed(self):
        su = User.objects.create_user(username="su9", password="pw", role="qpe_ops", is_superuser=True)
        self.client.force_login(su)
        self.assertEqual(self.client.get("/accounts/mcp/").status_code, 200)

    def test_non_admin_page_redirects_to_dashboard(self):
        for user in (self.ops, self.viewer):
            self.client.force_login(user)
            resp = self.client.get("/accounts/mcp/")
            self.assertEqual(resp.status_code, 302, user.role)
            self.assertEqual(resp["Location"], "/")
        self.assertFalse(self.captured)  # 템플릿 렌더 없음

    def test_non_admin_status_403_role_denied(self):
        # viewer 는 미들웨어(GET 허용 목록 밖)가 먼저 302 로 막는다 — 어느 쪽이든 정보는 노출되지 않는다.
        self.client.force_login(self.viewer)
        self.assertEqual(self.client.get("/accounts/mcp/status/").status_code, 302)
        self.client.force_login(self.ops)
        resp = self.client.get("/accounts/mcp/status/")
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.json()["error"]["code"], "role_denied")

    def test_non_admin_posts_blocked_end_to_end(self):
        for user in (self.ops, self.viewer):
            self.client.force_login(user)
            for url, data in (("/accounts/mcp/toggle/", {"enabled": "1"}), ("/accounts/mcp/setup/", {})):
                resp = self.client.post(url, data)
                self.assertIn(resp.status_code, (302, 403), (user.role, url))  # 미들웨어 차단(302) 또는 뷰 403
        self.assertFalse(McpConnection.objects.exists())
        self.assertFalse(self.captured)

    def test_view_guard_raises_403_for_non_admin_posts(self):
        """미들웨어를 우회해 뷰를 직접 호출해도 비-admin POST 는 PermissionDenied(403)."""
        from django.core.exceptions import PermissionDenied
        from django.test import RequestFactory

        from apps.accounts import views as acc_views

        for fn in (acc_views.mcp_toggle, acc_views.mcp_setup_create):
            for user in (self.ops, self.viewer):
                req = RequestFactory().post("/accounts/mcp/x/", {"enabled": "1"})
                req.user = user
                with self.assertRaises(PermissionDenied):
                    fn(req)
        self.assertFalse(McpConnection.objects.exists())

    def test_admin_toggle_and_setup(self):
        self.client.force_login(self.admin)
        resp = self.client.post("/accounts/mcp/toggle/", {"enabled": "1"})
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(McpConnection.objects.get(user=self.admin).enabled)
        resp = self.client.post("/accounts/mcp/setup/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Cache-Control"], "no-store")
        cmds = self._ctx()["setup_commands"]
        self.assertTrue(cmds["unix"].startswith('curl -fsSL "') and cmds["unix"].endswith('.sh" | bash'))
        self.assertTrue(cmds["windows"].startswith('irm "') and cmds["windows"].endswith('.ps1" | iex'))
        self.assertIn("/mcp/setup/", cmds["unix"])

    def test_setup_requires_enabled(self):
        self.client.force_login(self.admin)
        resp = self.client.post("/accounts/mcp/setup/")
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(self.captured)

    def test_setup_command_token_is_valid_and_not_persisted(self):
        self.client.force_login(self.admin)
        self.client.post("/accounts/mcp/toggle/", {"enabled": "1"})
        self.client.post("/accounts/mcp/setup/")
        cmd = self._ctx()["setup_commands"]["unix"]
        token = cmd.split("/mcp/setup/")[1].split(".sh")[0]
        conn = McpConnection.objects.get(user=self.admin)
        self.assertNotEqual(conn.token_hash, token)
        # 세션에도 평문 없음
        self.assertNotIn(token, str(dict(self.client.session)))
        # GET 재조회에는 setup_commands 가 없다 (1회 노출)
        self.client.get("/accounts/mcp/")
        self.assertIsNone(self._ctx()["setup_commands"])
        # 명령이 실제로 동작
        self.client.logout()
        resp = self.client.get(f"/ci-api/mcp/setup/{token}.sh")
        self.assertEqual(resp.status_code, 200)

    def test_toggle_off_revokes_key(self):
        self.client.force_login(self.admin)
        self.client.post("/accounts/mcp/toggle/", {"enabled": "1"})
        self.client.post("/accounts/mcp/setup/")
        token = self._ctx()["setup_commands"]["unix"].split("/mcp/setup/")[1].split(".sh")[0]
        conn, _ = svc.consume_setup_token(token, "unix")
        key = conn.api_key
        self.client.post("/accounts/mcp/toggle/", {"enabled": "0"})
        key.refresh_from_db()
        conn.refresh_from_db()
        self.assertTrue(key.is_revoked)
        self.assertFalse(conn.enabled)

    def test_status_json(self):
        self.client.force_login(self.admin)
        data = self.client.get("/accounts/mcp/status/").json()
        self.assertEqual(data["enabled"], False)
        self.assertEqual([s["done"] for s in data["steps"]], [False] * 4)
        self.assertIsNone(data["last_used_at"])
        conn, token = self._token(self.admin)
        conn, _ = svc.consume_setup_token(token, "unix")
        svc.report_stage(conn, "registered", clients=["claude-code", "codex"])
        data = self.client.get("/accounts/mcp/status/").json()
        self.assertTrue(data["enabled"])
        by_key = {s["key"]: s for s in data["steps"]}
        self.assertTrue(by_key["created"]["done"] and by_key["fetched"]["done"] and by_key["registered"]["done"])
        self.assertFalse(by_key["verified"]["done"])
        self.assertTrue(by_key["registered"]["at"])
        self.assertEqual(by_key["registered"]["detail"], "claude-code, codex")

    def test_isolation_between_users(self):
        conn_o, token_o = self._token(self.admin)
        svc.consume_setup_token(token_o, "unix")
        self.client.force_login(self.admin2)
        data = self.client.get("/accounts/mcp/status/").json()
        self.assertFalse(data["enabled"])
        self.assertFalse(any(s["done"] for s in data["steps"]))
        self.client.get("/accounts/mcp/")
        self.assertIsNone(self._ctx()["conn"])
        # 다른 admin 의 toggle 이 내 연결을 건드리지 않는다
        self.client.post("/accounts/mcp/toggle/", {"enabled": "0"})
        conn_o.refresh_from_db()
        self.assertTrue(conn_o.enabled)
        self.assertIsNotNone(conn_o.api_key_id)

    def test_key_state_and_scope_drift_context(self):
        self.client.force_login(self.admin)
        self.client.get("/accounts/mcp/")
        ctx = self._ctx()
        self.assertEqual((ctx["key_state"], ctx["scope_drift"]), ("none", False))
        conn, token = self._token(self.admin)
        conn, _ = svc.consume_setup_token(token, "unix")
        self.client.get("/accounts/mcp/")
        ctx = self._ctx()
        self.assertEqual((ctx["key_state"], ctx["scope_drift"]), ("active", False))
        # 키 스코프가 현재 admin 권한과 달라진 경우 (예: 구버전 키)
        ApiKey.objects.filter(pk=conn.api_key_id).update(scopes=[S.META_READ, S.RUNS_READ])
        self.client.get("/accounts/mcp/")
        self.assertTrue(self._ctx()["scope_drift"])
        ApiKey.objects.filter(pk=conn.api_key_id).update(scopes=svc.scopes_for_user(self.admin))
        # 만료
        ApiKey.objects.filter(pk=conn.api_key_id).update(expires_at=timezone.now() - timedelta(days=1))
        self.client.get("/accounts/mcp/")
        self.assertEqual(self._ctx()["key_state"], "expired")
        # 회수
        ApiKey.objects.filter(pk=conn.api_key_id).update(expires_at=None, revoked_at=timezone.now())
        self.client.get("/accounts/mcp/")
        self.assertEqual(self._ctx()["key_state"], "revoked")
        self.assertEqual(self.client.get("/accounts/mcp/status/").json()["key_state"], "revoked")

    def test_verified_not_done_when_key_dead(self):
        self.client.force_login(self.admin)
        conn, token = self._token(self.admin)
        conn, _ = svc.consume_setup_token(token, "unix")
        svc.report_stage(conn, "registered", clients=["cursor"])
        svc.report_stage(conn, "verified")
        by_key = {s["key"]: s for s in self.client.get("/accounts/mcp/status/").json()["steps"]}
        self.assertTrue(by_key["verified"]["done"])
        ApiKey.objects.filter(pk=conn.api_key_id).update(revoked_at=timezone.now())
        by_key = {s["key"]: s for s in self.client.get("/accounts/mcp/status/").json()["steps"]}
        self.assertFalse(by_key["verified"]["done"])
        self.assertTrue(by_key["registered"]["done"])

    def test_sidebar_item_only_for_admin(self):
        from django.template.loader import get_template
        from django.template import TemplateDoesNotExist

        self.client.force_login(self.admin)
        self.assertIn("AI Connect (MCP)", self.client.get("/").content.decode())
        for user in (self.ops, self.viewer):
            self.client.force_login(user)
            self.assertNotIn("AI Connect (MCP)", self.client.get("/").content.decode(), user.role)

    def test_inactive_user_redirected(self):
        self.client.force_login(self.admin)
        User.objects.filter(pk=self.admin.pk).update(is_active=False)
        self.assertEqual(self.client.get("/accounts/mcp/").status_code, 302)


class PortalTemplateRenderTests(_Base):
    """실제 템플릿이 있으면 렌더 확인 (없으면 skip)."""

    def test_real_render(self):
        from django.template.loader import get_template
        from django.template import TemplateDoesNotExist

        try:
            get_template("accounts/mcp_connect.html")
        except TemplateDoesNotExist:
            self.skipTest("mcp_connect.html not yet created")
        self.client.force_login(self.admin)
        html = self.client.get("/accounts/mcp/").content.decode()
        self.assertIn("QPE Admin", html)
        self.assertNotIn("일반 계정 이상", html)
        self.client.post("/accounts/mcp/toggle/", {"enabled": "1"})
        resp = self.client.post("/accounts/mcp/setup/")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("/mcp/setup/", resp.content.decode())
        # 키 회수/권한 불일치 경고 배너
        conn = svc.get_or_create_connection(self.admin)
        token = svc.create_setup_token(conn)
        conn, _ = svc.consume_setup_token(token, "unix")
        html = self.client.get("/accounts/mcp/").content.decode()
        self.assertNotIn("mcp-key-dead-banner", html)
        self.assertNotIn("mcp-scope-drift-banner", html)
        ApiKey.objects.filter(pk=conn.api_key_id).update(scopes=[S.META_READ])
        self.assertIn("mcp-scope-drift-banner", self.client.get("/accounts/mcp/").content.decode())
        ApiKey.objects.filter(pk=conn.api_key_id).update(revoked_at=timezone.now())
        self.assertIn("mcp-key-dead-banner", self.client.get("/accounts/mcp/").content.decode())
