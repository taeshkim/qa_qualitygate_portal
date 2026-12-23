"""QS 전용 `GET /ci-api/integration/mcp-access` — 키 기반 스위치·출발지·자격(스코프 qs:mcp-access)·조회 결과·감사·무변경."""

from __future__ import annotations

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.urls import Resolver404, resolve
from django.utils import timezone

from apps.activitylog.models import ActivityLog
from apps.api_v2 import scopes as S
from apps.api_v2.mcp import mcp_key_name
from apps.api_v2.models import ApiKey

URL = "/ci-api/integration/mcp-access"


def qs_on(**extra):
    return override_settings(QS_MCP_ACCESS_CIDRS=["127.0.0.1/32", "::1/128"], **extra)


def _bearer(plain):
    return {"HTTP_AUTHORIZATION": f"Bearer {plain}"}


class _Base(TestCase):
    def setUp(self):
        User = get_user_model()
        self.admin = User.objects.create_user(
            username="adm", password="pw", role="qpe_admin", email="Admin@worxphere.ai")
        self.ops = User.objects.create_user(
            username="ops", password="pw", role="qpe_ops", email="ops@worxphere.ai")
        self.viewer = User.objects.create_user(
            username="vw", password="pw", role="viewer", email="vw@worxphere.ai")
        self.gone = User.objects.create_user(
            username="gone", password="pw", role="viewer", email="gone@worxphere.ai", is_active=False)
        self.client = Client(REMOTE_ADDR="127.0.0.1")
        self.qs_key, self.token = ApiKey.issue(user=self.admin, name="QS · mcp-access", scopes=[S.QS_MCP_ACCESS])
        self.auth = _bearer(self.token)

    def get(self, email="ops@worxphere.ai", realm="world", headers=None, **extra):
        headers = self.auth if headers is None else headers
        qs = {"email": email, "realm": realm}
        return self.client.get(URL, {k: v for k, v in qs.items() if v is not None}, **headers, **extra)


@qs_on()
class QsAccessResultTests(_Base):
    def test_non_admin_role_not_allowed_with_screen_url(self):
        for email in ("ops@worxphere.ai", "vw@worxphere.ai"):
            with self.subTest(email=email):
                resp = self.get(email)
                self.assertEqual(resp.status_code, 200)
                body = resp.json()
                self.assertIs(body["allowed"], False)
                self.assertEqual(body["reason_code"], "role_not_allowed")
                self.assertEqual(
                    body["reason_message"],
                    "QG MCP는 QPE Admin만 쓸 수 있습니다. 역할 변경은 QG 관리자에게 요청하세요")
                self.assertEqual(body["screen_url"], "https://qw.jkintra.net/qg/accounts/mcp/")
                self.assertNotIn("installed", body)
                self.assertEqual(resp["Cache-Control"], "no-store")

    def test_admin_message_and_installed_empty(self):
        body = self.get("admin@worxphere.ai").json()  # 대소문자 무시
        self.assertIs(body["allowed"], False)
        self.assertEqual(body["reason_code"], "role_not_allowed")
        self.assertEqual(body["reason_message"], "QPE Admin은 AI Connect 화면에서 직접 설치하세요")
        self.assertEqual(body["installed"], {"active_keys": 0, "last_used_at": None, "nearest_expiry": None})

    def test_admin_installed_counts_only_active_mcp_keys(self):
        now = timezone.now()
        k1, _ = ApiKey.issue(user=self.admin, name=mcp_key_name("adm"), scopes=[S.META_READ])
        k1.expires_at = now + timedelta(days=30)
        k1.last_used_at = now - timedelta(hours=1)
        k1.save()
        k2, _ = ApiKey.issue(user=self.admin, name=mcp_key_name("adm") + "2", scopes=[S.META_READ])
        k2.expires_at = now + timedelta(days=10)
        k2.last_used_at = now - timedelta(days=2)
        k2.save()
        revoked, _ = ApiKey.issue(user=self.admin, name=mcp_key_name("adm") + "3", scopes=[S.META_READ])
        revoked.revoked_at = now
        revoked.save()
        expired, _ = ApiKey.issue(user=self.admin, name=mcp_key_name("adm") + "4", scopes=[S.META_READ])
        expired.expires_at = now - timedelta(days=1)
        expired.save()
        ApiKey.issue(user=self.admin, name="Jenkins-CI", scopes=[S.META_READ])  # MCP 키 아님
        inst = self.get("admin@worxphere.ai").json()["installed"]
        self.assertEqual(inst["active_keys"], 2)
        self.assertEqual(inst["last_used_at"], k1.last_used_at.isoformat())
        self.assertEqual(inst["nearest_expiry"], k2.expires_at.isoformat())

    def test_no_account_and_inactive(self):
        body = self.get("nobody@worxphere.ai").json()
        self.assertEqual((body["allowed"], body["reason_code"]), (False, "no_account"))
        body = self.get("gone@worxphere.ai").json()
        self.assertEqual((body["allowed"], body["reason_code"]), (False, "inactive"))

    def test_ambiguous_email(self):
        User = get_user_model()
        User.objects.create_user(username="dup1", password="pw", email="dup@worxphere.ai")
        User.objects.create_user(username="dup2", password="pw", email="DUP@worxphere.ai")
        self.assertEqual(self.get("dup@worxphere.ai").json()["reason_code"], "ambiguous_account")

    def test_ext_realm_never_mixes_with_world_accounts(self):
        # 같은 이메일이 world 계정으로 있어도 ext 로 물으면 계정 정보(역할·설치 현황)를 섞지 않는다.
        for email in ("admin@worxphere.ai", "nobody@worxphere.ai"):
            body = self.get(email, realm="ext").json()
            self.assertEqual((body["allowed"], body["reason_code"]), (False, "realm_not_allowed"))
            self.assertNotIn("installed", body)
            self.assertNotIn("screen_url", body)

    def test_lookup_changes_no_account_or_key(self):
        # QS 키 자신의 last_used_at(사용 기록)만 갱신되고, 사용자 계정·다른 키는 그대로여야 한다.
        User = get_user_model()
        key, plain = ApiKey.issue(user=self.admin, name=mcp_key_name("adm"), scopes=[S.META_READ])
        before = (User.objects.count(), list(User.objects.values_list("pk", "role", "is_active", "last_login")),
                  list(ApiKey.objects.exclude(pk=self.qs_key.pk).values_list("pk", "last_used_at", "revoked_at", "updated_at")))
        for email in ("admin@worxphere.ai", "ops@worxphere.ai", "nobody@worxphere.ai", "gone@worxphere.ai"):
            self.get(email)
        after = (User.objects.count(), list(User.objects.values_list("pk", "role", "is_active", "last_login")),
                 list(ApiKey.objects.exclude(pk=self.qs_key.pk).values_list("pk", "last_used_at", "revoked_at", "updated_at")))
        self.assertEqual(before, after)


@qs_on()
class QsAccessGateTests(_Base):
    def test_missing_or_wrong_credential_is_401_json(self):
        for headers in ({}, {"HTTP_AUTHORIZATION": "Bearer wrong"}, {"HTTP_AUTHORIZATION": f"Basic {self.token}"},
                        {"HTTP_AUTHORIZATION": "Bearer"}, {"HTTP_AUTHORIZATION": "Bearer qgp_abcdefgh_nope"}):
            with self.subTest(headers=headers):
                resp = self.get(headers=headers)
                self.assertEqual(resp.status_code, 401)
                self.assertEqual(resp.json()["error"], "unauthorized")
                self.assertEqual(resp["WWW-Authenticate"], "Bearer")

    def test_user_api_key_and_mcp_key_cannot_use_this_path(self):
        # 다른 스코프 키(일반 사용자 키·MCP 키·`*` 키)는 QS 키가 따로 있어도 통하지 않는다.
        for name, scopes in (("Jenkins-CI", [S.META_READ]), (mcp_key_name("adm"), [S.META_READ, S.OWNERS_MANAGE]),
                             ("wild", [S.WILDCARD])):
            _key, plain = ApiKey.issue(user=self.admin, name=name, scopes=scopes)
            self.assertEqual(self.get(headers=_bearer(plain)).status_code, 401, name)

    def test_qs_scope_mixed_with_other_scopes_is_rejected(self):
        _key, plain = ApiKey.issue(user=self.admin, name="mixed", scopes=[S.QS_MCP_ACCESS, S.META_READ])
        self.assertEqual(self.get(headers=_bearer(plain)).status_code, 401)

    def test_wildcard_does_not_cover_qs_scope(self):
        self.assertFalse(S.has_scope([S.WILDCARD], S.QS_MCP_ACCESS))
        self.assertTrue(S.has_scope([S.QS_MCP_ACCESS], S.QS_MCP_ACCESS))

    def test_session_cookie_does_not_authenticate(self):
        self.client.force_login(self.admin)
        self.assertEqual(self.get(headers={}).status_code, 401)

    def test_qs_key_cannot_call_other_apis(self):
        for path in ("/ci-api/gates/", "/ci-api/suites/", "/ci-api/owners/"):
            with self.subTest(path=path):
                self.assertIn(self.client.get(path, **self.auth).status_code, (401, 403, 404))

    def test_revoked_expired_and_inactive_owner_keys_are_rejected(self):
        self.qs_key.expires_at = timezone.now() - timedelta(minutes=1)
        self.qs_key.save()
        # 쓸 수 있는 QS 키가 없으면 «꺼짐»(404) — 자격이 맞아도 통과하지 못한다.
        self.assertEqual(self.get().status_code, 404)
        self.qs_key.expires_at = None
        self.qs_key.save()
        self.assertEqual(self.get().status_code, 200)
        self.admin.is_active = False
        self.admin.save()
        self.assertEqual(self.get().status_code, 404)
        self.admin.is_active = True
        self.admin.role = "qpe_ops"  # 소유자가 강등되면 키도 무효
        self.admin.save()
        self.assertEqual(self.get().status_code, 404)

    def test_source_outside_cidr_is_403_even_with_valid_credential(self):
        resp = self.get(REMOTE_ADDR="10.1.2.3")
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.json()["error"], "forbidden_source")

    def test_x_forwarded_for_is_ignored(self):
        resp = self.get(REMOTE_ADDR="10.1.2.3", HTTP_X_FORWARDED_FOR="127.0.0.1")
        self.assertEqual(resp.status_code, 403)
        resp = self.get(HTTP_X_FORWARDED_FOR="10.1.2.3")  # 실제 상대가 루프백이면 XFF 와 무관하게 통과
        self.assertEqual(resp.status_code, 200)

    def test_configurable_cidr_and_ipv6_loopback(self):
        with override_settings(QS_MCP_ACCESS_CIDRS=["10.1.2.0/24"]):
            self.assertEqual(self.get(REMOTE_ADDR="10.1.2.3").status_code, 200)
            self.assertEqual(self.get(REMOTE_ADDR="127.0.0.1").status_code, 403)
        self.assertEqual(self.get(REMOTE_ADDR="::1").status_code, 200)
        self.assertEqual(self.get(REMOTE_ADDR="::ffff:127.0.0.1").status_code, 200)
        with override_settings(QS_MCP_ACCESS_CIDRS=[]):
            self.assertEqual(self.get().status_code, 403)

    def test_source_is_checked_before_credential(self):
        self.assertEqual(self.get(headers={}, REMOTE_ADDR="10.1.2.3").status_code, 403)

    def test_bad_parameters_are_400_json(self):
        for kwargs in ({"email": None}, {"email": ""}, {"email": "no-at-sign"}, {"realm": None},
                       {"realm": "other"}, {"email": "a" * 250 + "@x.io"}):
            with self.subTest(kwargs=kwargs):
                resp = self.get(**kwargs)
                self.assertEqual(resp.status_code, 400)
                self.assertEqual(resp.json()["error"], "bad_request")

    def test_post_is_405_and_trailing_slash_is_not_redirected(self):
        self.assertEqual(self.client.post(URL, **self.auth).status_code, 405)
        resp = self.client.get(URL + "/", {"email": "ops@worxphere.ai", "realm": "world"}, **self.auth)
        self.assertEqual(resp.status_code, 404)  # 3xx 리디렉트 금지

    def test_not_exposed_on_browser_api_prefix(self):
        with self.assertRaises(Resolver404):
            resolve("/api/v2/integration/mcp-access")
        self.assertEqual(
            resolve(URL, urlconf="config.urls_ci").url_name, "qs_mcp_access")

    def test_successful_call_touches_last_used(self):
        self.assertIsNone(ApiKey.objects.get(pk=self.qs_key.pk).last_used_at)
        self.get()
        self.assertIsNotNone(ApiKey.objects.get(pk=self.qs_key.pk).last_used_at)


class QsAccessSwitchTests(TestCase):
    """스위치 = 쓸 수 있는 QS 키의 존재. 키가 없으면(또는 회수하면) 404, .env 설정은 필요 없다."""

    def setUp(self):
        self.admin = get_user_model().objects.create_user(
            username="adm", password="pw", role="qpe_admin", email="adm@worxphere.ai")
        self.client = Client(REMOTE_ADDR="127.0.0.1")

    def _call(self, plain=None):
        headers = _bearer(plain) if plain else {}
        return self.client.get(URL, {"email": "adm@worxphere.ai", "realm": "world"}, **headers)

    def test_no_qs_key_means_404_for_everyone(self):
        _k, other = ApiKey.issue(user=self.admin, name="Jenkins-CI", scopes=[S.META_READ])
        self.assertEqual(self._call().status_code, 404)
        self.assertEqual(self._call(other).status_code, 404)

    def test_issue_turns_on_and_revoke_turns_off_without_restart(self):
        key, plain = ApiKey.issue(user=self.admin, name="QS", scopes=[S.QS_MCP_ACCESS])
        self.assertEqual(self._call().status_code, 401)  # 켜짐 — 자격 없음
        self.assertEqual(self._call(plain).status_code, 200)
        key.revoked_at = timezone.now()
        key.save()
        self.assertEqual(self._call(plain).status_code, 404)  # 회수 = 꺼짐

    def test_no_env_switch_or_token_setting_remains(self):
        from django.conf import settings
        self.assertFalse(hasattr(settings, "QS_MCP_ACCESS_ENABLED"))
        self.assertFalse(hasattr(settings, "QS_MCP_ACCESS_TOKEN_SHA256"))
        self.assertEqual(settings.QS_MCP_ACCESS_CIDRS, ["127.0.0.1/32", "::1/128"])

    def test_scope_is_offered_to_admin_only_in_issue_form(self):
        from apps.accounts.views import _scope_options_for
        opts = {v: admin_only for v, _l, admin_only in _scope_options_for(self.admin)}
        self.assertIs(opts[S.QS_MCP_ACCESS], True)


@qs_on()
class QsAccessAuditTests(_Base):
    def _last(self):
        return ActivityLog.objects.filter(action=ActivityLog.Action.MCP_ACCESS_QUERIED).order_by("-created_at").first()

    def test_audit_has_target_user_via_qs_and_request_id(self):
        self.get("ops@worxphere.ai", HTTP_X_REQUEST_ID="req-abc_123")
        log = self._last()
        self.assertEqual(log.user_id, self.ops.pk)
        self.assertEqual(log.target_id, str(self.ops.pk))
        self.assertEqual(log.target_name, "ops@worxphere.ai")
        self.assertIn("via=qs", log.detail)
        self.assertIn(f"key={self.qs_key.key_prefix}", log.detail)
        self.assertIn("request_id=req-abc_123", log.detail)
        self.assertIn("result=role_not_allowed", log.detail)

    def test_audit_for_unknown_account_has_no_user(self):
        self.get("nobody@worxphere.ai")
        log = self._last()
        self.assertIsNone(log.user_id)
        self.assertEqual(log.target_name, "nobody@worxphere.ai")
        self.assertIn("result=no_account", log.detail)

    def test_bad_request_id_is_not_logged_verbatim(self):
        self.get(HTTP_X_REQUEST_ID="x" * 200)
        self.assertIn("request_id=-", self._last().detail)
        self.get(HTTP_X_REQUEST_ID="a b\nforged=1")
        self.assertIn("request_id=-", self._last().detail)

    def test_rejected_requests_leave_no_audit_and_no_secret_in_log(self):
        self.get(headers={})
        self.get(REMOTE_ADDR="10.1.2.3")
        self.get(email="bad")
        self.assertIsNone(self._last())
        self.assertFalse(ActivityLog.objects.filter(detail__contains=self.token).exists())
