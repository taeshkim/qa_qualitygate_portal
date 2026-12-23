"""contact 앱 테스트 — 개선·의견 접수(Contact): 권한 · 접수 검증 · 첨부 · 목록 · 수정/삭제 · 관리자 처리 · Slack · 화면.

명세: 접수는 로그인한 누구나(Viewer 포함), 처리는 QPE Admin 만. 남의 글은 작성자·관리자만 열람(그 외 404).
Slack 은 `apps.contact.slack._slack_api` 를 mock 으로 막아 실제 호출이 절대 나가지 않게 한다(베이스 클래스가 항상 patch).
첨부는 `CONTACT_UPLOAD_DIR` 를 임시 디렉터리로 바꿔 격리하고 테스트 종료 시 지운다.
"""
import io
import json
import logging
import os
import re
import shutil
import tempfile
import threading
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.error import HTTPError, URLError

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.activitylog.models import ActivityLog

from . import slack as contact_slack
from .models import ContactAttachment, ContactComment, ContactHistory, ContactItem

# patch 되기 전의 진짜 HTTP 계층 — ContactSlackApiTests 만 사용한다(urlopen 을 mock).
_REAL_SLACK_API = contact_slack._slack_api

User = get_user_model()

ALL_STATUSES = ("received", "in_progress", "done", "declined")
CATEGORY_LABELS = {
    "dashboard": "Dashboard",
    "api_test": "API Test Automation",
    "ui_test": "UI Test Automation",
    "reliability": "Reliability Test",
    "quality_gate": "Quality Gate",
    "notify": "담당자·Slack 알림",
    "account": "계정 관련 이슈",
    "other": "그 외",
}
STATUS_LABELS = {
    "received": "접수",
    "in_progress": "처리 중",
    "done": "처리 완료",
    "declined": "반려",
}
MB10 = 10 * 1024 * 1024

# Slack 환경변수 — 베이스 클래스가 매 테스트마다 비워 두고(꺼진 상태), Slack 테스트만 켠다.
_SLACK_ENV_KEYS = (
    "CONTACT_SLACK_NOTIFY", "SLACK_BOT_TOKEN", "CONTACT_LINK_BASE",
)
# 테스트용 가짜 토큰 — 실제 토큰이 아니다. 로그/예외 메시지에 새지 않는지 검사하는 용도.
FAKE_BOT_TOKEN = "xoxb-test-FAKE-0000-contacttests"


def make_user(username, role="tribe_dev", **extra):
    extra.setdefault("email", f"{username}@example.com")
    extra.setdefault("first_name", username.capitalize())
    return User.objects.create_user(username=username, password="x", role=role, is_active=True, **extra)


def make_item(author, **extra):
    data = {"category": "other", "title": "기본 제목", "body": "기본 내용", "status": "received"}
    data.update(extra)
    return ContactItem.objects.create(author=author, **data)


def make_items(author, n, prefix="QT"):
    """n 건을 만들고 created_at 을 1분 간격으로 벌려 정렬이 결정적이게 한다(첫 건이 가장 오래됨)."""
    base = timezone.now() - timedelta(days=1)
    items = []
    for i in range(n):
        it = make_item(author, title=f"{prefix}-{i:04d}-END")
        ContactItem.objects.filter(pk=it.pk).update(created_at=base + timedelta(minutes=i))
        items.append(it)
    return items


def upload(name="a.txt", content=b"hello", content_type="text/plain"):
    return SimpleUploadedFile(name, content, content_type=content_type)


def read_body(resp):
    if getattr(resp, "streaming", False):
        return b"".join(resp.streaming_content)
    return resp.content


def u(name, **kwargs):
    return reverse(f"contact:{name}", kwargs=kwargs or None)


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])  # 사용자 생성 속도
class ContactTestBase(TestCase):
    """공통 셋업 — 첨부 저장소 격리 + Slack 완전 차단 + 사용자 몇 명."""

    def setUp(self):
        tmp = tempfile.mkdtemp(prefix="contact-test-")
        self.upload_dir = Path(tmp)
        ov = override_settings(CONTACT_UPLOAD_DIR=self.upload_dir)
        ov.enable()
        self.addCleanup(ov.disable)
        self.addCleanup(shutil.rmtree, tmp, True)

        # Slack: 환경변수는 비우고(=꺼짐), _slack_api 는 항상 mock — 실제 네트워크 호출 불가.
        env = mock.patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        for key in _SLACK_ENV_KEYS:
            os.environ.pop(key, None)
        p = mock.patch("apps.contact.slack._slack_api", return_value={"ok": True})
        self.slack = p.start()
        self.addCleanup(p.stop)

        self.admin = make_user("admin1", "qpe_admin")
        self.admin2 = make_user("admin2", "qpe_admin")
        self.dev = make_user("dev1", "tribe_dev")
        self.other = make_user("other1", "tribe_dev")
        self.viewer = make_user("viewer1", "viewer")
        self.ops = make_user("ops1", "qpe_ops")

    # ---- 헬퍼 ----
    def login(self, user):
        self.client.force_login(user)

    def new_data(self, **over):
        data = {"category": "other", "title": "개선 제안", "body": "이렇게 해 주세요."}
        data.update(over)
        return data

    def create(self, user=None, files=None, **over):
        if user is not None:
            self.login(user)
        data = self.new_data(**over)
        if files is not None:
            data["files"] = files
        return self.client.post(u("create"), data)

    def uploaded_paths(self):
        return [p for p in self.upload_dir.rglob("*") if p.is_file()]

    def add_attachment(self, item, name="a.txt", content=b"hello", content_type="text/plain"):
        """첨부를 ORM 으로 직접 만든다(파일 실존)."""
        att = ContactAttachment(
            item=item, original_name=name, size=len(content),
            content_type=content_type, uploaded_by=item.author,
        )
        att.file.save(name, io.BytesIO(content), save=False)
        att.save()
        return att


# ----------------------------------------------------------------------------------------------
# 1. 권한
# ----------------------------------------------------------------------------------------------
class ContactAccessTests(ContactTestBase):

    def test_anonymous_redirected_to_login(self):
        item = make_item(self.dev)
        for url in (
            u("index"), u("board"), u("detail", pk=item.pk), u("admin_list"), u("admin_detail", pk=item.pk),
        ):
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 302, url)
            self.assertIn("login", resp["Location"], url)
        resp = self.client.post(u("create"), self.new_data())
        self.assertEqual(resp.status_code, 302)
        self.assertIn("login", resp["Location"])
        self.assertEqual(ContactItem.objects.count(), 1, "비로그인 POST 는 새 글을 만들지 않는다(setUp 의 1건뿐)")

    def test_every_role_can_open_index_board(self):
        for user in (self.viewer, self.dev, self.ops, self.admin,
                     make_user("lead1", "tribe_lead"), make_user("appr1", "approver")):
            self.login(user)
            for name in ("index", "board"):
                resp = self.client.get(u(name))
                self.assertEqual(resp.status_code, 200, f"{user.role} {name}")

    def test_every_role_can_submit_and_comment(self):
        for role in ("viewer", "tribe_dev", "tribe_lead", "approver", "qpe_ops", "qpe_admin"):
            user = make_user(f"sub_{role}", role)
            resp = self.create(user, title=f"제목-{role}")
            self.assertEqual(resp.status_code, 302, role)
            item = ContactItem.objects.get(title=f"제목-{role}")
            self.assertEqual(item.author, user)
            resp = self.client.post(u("comment", pk=item.pk), {"body": "추가 의견"})
            self.assertEqual(resp.status_code, 302, role)
            self.assertEqual(item.comments.filter(author=user, kind="author").count(), 1, role)

    def test_admin_pages_forbidden_for_non_admin(self):
        item = make_item(self.dev)
        for user in (self.viewer, self.dev, self.ops):
            self.login(user)
            for name, kwargs in (("admin_list", {}), ("admin_detail", {"pk": item.pk})):
                resp = self.client.get(u(name, **kwargs))
                self.assertEqual(resp.status_code, 403, f"{user.role} GET {name}")
            for name, data in (
                ("admin_process", {"status": "done", "comment": "x"}),
                ("admin_comment", {"body": "x"}),
                ("admin_delete", {}),
            ):
                resp = self.client.post(u(name, pk=item.pk), data)
                self.assertEqual(resp.status_code, 403, f"{user.role} POST {name}")
        item.refresh_from_db()
        self.assertEqual(item.status, "received")
        self.assertEqual(item.comments.count(), 0)
        self.assertTrue(ContactItem.objects.filter(pk=item.pk).exists())

    def test_admin_can_open_admin_pages(self):
        item = make_item(self.dev)
        self.login(self.admin)
        self.assertEqual(self.client.get(u("admin_list")).status_code, 200)
        self.assertEqual(self.client.get(u("admin_detail", pk=item.pk)).status_code, 200)

    def test_others_item_is_404_for_non_owner(self):
        item = make_item(self.dev)
        att = self.add_attachment(item)
        self.login(self.other)
        self.assertEqual(self.client.get(u("detail", pk=item.pk)).status_code, 404)
        self.assertEqual(self.client.get(u("attachment", pk=item.pk, aid=att.pk)).status_code, 404)
        resp = self.client.post(u("edit", pk=item.pk), self.new_data(title="탈취"))
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(self.client.post(u("delete", pk=item.pk)).status_code, 404)
        self.assertEqual(self.client.post(u("comment", pk=item.pk), {"body": "침입"}).status_code, 404)
        item.refresh_from_db()
        self.assertEqual(item.title, "기본 제목")
        self.assertEqual(item.comments.count(), 0)
        self.assertTrue(ContactItem.objects.filter(pk=item.pk).exists())

    def test_viewer_cannot_see_others_item(self):
        item = make_item(self.dev)
        self.login(self.viewer)
        self.assertEqual(self.client.get(u("detail", pk=item.pk)).status_code, 404)

    def test_nonexistent_item_404(self):
        self.login(self.dev)
        self.assertEqual(self.client.get(u("detail", pk=999999)).status_code, 404)
        self.login(self.admin)
        self.assertEqual(self.client.get(u("admin_detail", pk=999999)).status_code, 404)

    def test_admin_can_view_and_comment_on_others_item(self):
        item = make_item(self.dev)
        att = self.add_attachment(item)
        self.login(self.admin)
        # 구현은 관리자의 남의 글 detail 을 admin_detail 로 리다이렉트한다(명세는 "가능" — 열람은 된다)
        resp = self.client.get(u("detail", pk=item.pk), follow=True)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, item.title)
        self.assertEqual(self.client.get(u("attachment", pk=item.pk, aid=att.pk)).status_code, 200)
        resp = self.client.post(u("comment", pk=item.pk), {"body": "관리자 코멘트"})
        self.assertEqual(resp.status_code, 302)
        c = item.comments.get()
        self.assertEqual(c.author, self.admin)
        self.assertEqual(c.kind, "handler")

    def test_admin_cannot_edit_others_item(self):
        """edit 은 작성자 전용 — 관리자라도 남의 글 내용은 못 고친다(403/404, 내용 불변)."""
        item = make_item(self.dev)
        self.login(self.admin)
        resp = self.client.post(u("edit", pk=item.pk), self.new_data(title="관리자가 수정"))
        self.assertIn(resp.status_code, (403, 404))
        item.refresh_from_db()
        self.assertEqual(item.title, "기본 제목")
        self.assertIsNone(item.edited_at)

    def test_author_field_in_request_is_ignored(self):
        self.login(self.dev)
        resp = self.client.post(u("create"), self.new_data(
            author=str(self.admin.pk), author_id=str(self.admin.pk), author_name="가짜", author_email="x@y.z",
            status="done", handled_by=str(self.admin.pk), kind="handler",
        ))
        self.assertEqual(resp.status_code, 302)
        item = ContactItem.objects.get()
        self.assertEqual(item.author, self.dev)
        self.assertEqual(item.status, "received")
        self.assertIsNone(item.handled_by)
        self.assertIsNone(item.handled_at)

    def test_comment_kind_in_request_is_ignored(self):
        item = make_item(self.dev)
        self.login(self.dev)
        self.client.post(u("comment", pk=item.pk), {"body": "내 코멘트", "kind": "handler", "author": str(self.admin.pk)})
        c = item.comments.get()
        self.assertEqual(c.kind, "author")
        self.assertEqual(c.author, self.dev)

    def test_get_on_post_only_endpoints_not_allowed(self):
        item = make_item(self.dev)
        self.login(self.dev)
        for url in (u("create"), u("edit", pk=item.pk), u("delete", pk=item.pk), u("comment", pk=item.pk)):
            self.assertEqual(self.client.get(url).status_code, 405, url)
        self.assertTrue(ContactItem.objects.filter(pk=item.pk).exists())

    def test_post_requires_csrf(self):
        from django.test import Client
        c = Client(enforce_csrf_checks=True)
        c.force_login(self.dev)
        resp = c.post(u("create"), self.new_data())
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(ContactItem.objects.count(), 0)


# ----------------------------------------------------------------------------------------------
# 2. 접수 검증
# ----------------------------------------------------------------------------------------------
class ContactCreateTests(ContactTestBase):

    def assertRejected(self, resp, user=None):
        """접수 실패 — 글/첨부/이력이 하나도 생기지 않고, 리다이렉트가 아닌 양식 재렌더(입력값 보존)."""
        self.assertEqual(ContactItem.objects.count(), 0)
        self.assertEqual(ContactAttachment.objects.count(), 0)
        self.assertEqual(ContactHistory.objects.count(), 0)
        self.assertEqual(self.uploaded_paths(), [])
        self.assertNotEqual(resp.status_code, 302, "실패는 PRG 가 아니라 양식 재렌더여야 입력값이 보존된다")
        self.assertIn(resp.status_code, (200, 400, 413))

    def test_success_creates_item_history_activity(self):
        self.login(self.dev)
        resp = self.client.post(u("create"), self.new_data(
            category="dashboard", title="SECRETTITLE-홍길동", body="SECRETBODY-내용"))
        self.assertEqual(resp.status_code, 302)
        item = ContactItem.objects.get()
        self.assertEqual(item.status, "received")
        self.assertEqual(item.category, "dashboard")
        self.assertEqual(item.author, self.dev)
        self.assertIsNone(item.edited_at)
        self.assertFalse(item.is_edited)
        h = item.history.get()
        self.assertEqual((h.from_status, h.to_status, h.actor), ("", "received", self.dev))
        log = ActivityLog.objects.get(action="contact_created")
        self.assertEqual(log.user, self.dev)
        blob = " ".join([log.target_id, log.target_name, log.detail])
        self.assertNotIn("SECRETTITLE", blob)
        self.assertNotIn("SECRETBODY", blob)

    def test_success_redirects_to_my_list_or_detail(self):
        resp = self.create(self.dev)
        item = ContactItem.objects.get()
        self.assertIn(resp["Location"], (u("index"), u("detail", pk=item.pk)))

    def test_all_category_codes_accepted(self):
        self.login(self.dev)
        for code in CATEGORY_LABELS:
            resp = self.client.post(u("create"), self.new_data(category=code, title=f"c-{code}"))
            self.assertEqual(resp.status_code, 302, code)
            self.assertEqual(ContactItem.objects.get(title=f"c-{code}").category, code)

    def test_category_required(self):
        for bad in ("", "no_such_code", "OTHER"):
            resp = self.create(self.dev, category=bad)
            self.assertRejected(resp)
        data = self.new_data()
        del data["category"]
        resp = self.client.post(u("create"), data)
        self.assertRejected(resp)

    def test_title_validation(self):
        for bad in ("", "   ", "\t \n"):
            self.assertRejected(self.create(self.dev, title=bad))
        self.assertRejected(self.create(self.dev, title="가" * 201))
        data = self.new_data()
        del data["title"]
        self.assertRejected(self.client.post(u("create"), data))

    def test_title_boundaries_and_strip(self):
        self.assertEqual(self.create(self.dev, title="가").status_code, 302)
        self.assertEqual(self.create(self.dev, title="가" * 200).status_code, 302)
        self.assertEqual(self.create(self.dev, title="   앞뒤 공백 제목   ").status_code, 302)
        titles = set(ContactItem.objects.values_list("title", flat=True))
        self.assertIn("가", titles)
        self.assertIn("가" * 200, titles)
        self.assertIn("앞뒤 공백 제목", titles)
        # 공백 제거 후 200자이면 통과(공백 포함해 201자 이상이어도)
        self.assertEqual(self.create(self.dev, title=" " + "나" * 200 + " ").status_code, 302)

    def test_body_validation(self):
        for bad in ("", "   ", "\r\n\r\n"):
            self.assertRejected(self.create(self.dev, body=bad))
        self.assertRejected(self.create(self.dev, body="a" * 100_001))
        data = self.new_data()
        del data["body"]
        self.assertRejected(self.client.post(u("create"), data))

    def test_body_max_boundary_accepted(self):
        self.assertEqual(self.create(self.dev, body="a" * 100_000).status_code, 302)
        self.assertEqual(len(ContactItem.objects.get().body), 100_000)

    def test_body_crlf_normalized(self):
        self.create(self.dev, body="첫 줄\r\n둘째 줄\r\n\r\n넷째 줄")
        body = ContactItem.objects.get().body
        self.assertNotIn("\r", body)
        self.assertEqual(body, "첫 줄\n둘째 줄\n\n넷째 줄")

    def test_failure_preserves_input_values(self):
        # 내용이 비어 있어 실패 → 제목/분류는 그대로 되돌려 채워져야 한다
        resp = self.create(self.dev, category="notify", title="보존될 제목-XYZ", body="")
        self.assertRejected(resp)
        self.assertContains(resp, "보존될 제목-XYZ", status_code=resp.status_code)
        self.assertRegex(resp.content.decode(), r'value="notify"[^>]*selected|selected[^>]*value="notify"')
        # 제목이 비어 있어 실패 → 내용 보존
        resp = self.create(self.dev, category="notify", title="", body="보존될 내용-ABC")
        self.assertRejected(resp)
        self.assertContains(resp, "보존될 내용-ABC", status_code=resp.status_code)

    def test_failure_does_not_create_attachments_or_files(self):
        resp = self.create(self.dev, title="", files=[upload("keep.txt", b"data")])
        self.assertRejected(resp)

    def test_failure_message_shown(self):
        resp = self.create(self.dev, title="")
        self.assertIn("제목", resp.content.decode())

    def test_user_input_escaped_in_rerender(self):
        resp = self.create(self.dev, title="<script>alert(1)</script>", body="")
        body = resp.content.decode()
        self.assertNotIn("<script>alert(1)</script>", body)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", body)


# ----------------------------------------------------------------------------------------------
# 3. 첨부
# ----------------------------------------------------------------------------------------------
class ContactAttachmentTests(ContactTestBase):

    def test_attachment_saved_with_file_on_disk(self):
        resp = self.create(self.dev, files=[upload("notes.txt", b"abc"), upload("pic.png", b"\x89PNG....", "image/png")])
        self.assertEqual(resp.status_code, 302)
        item = ContactItem.objects.get()
        self.assertEqual(item.attachments.count(), 2)
        att = item.attachments.get(original_name="notes.txt")
        self.assertEqual(att.size, 3)
        self.assertEqual(att.uploaded_by, self.dev)
        self.assertTrue(os.path.isfile(att.file.path))
        self.assertTrue(Path(att.file.path).resolve().is_relative_to(self.upload_dir.resolve()))
        with open(att.file.path, "rb") as f:
            self.assertEqual(f.read(), b"abc")
        self.assertEqual(len(self.uploaded_paths()), 2)

    def test_stored_name_is_not_original_name(self):
        self.create(self.dev, files=[upload("my-secret-name.txt", b"x")])
        att = ContactAttachment.objects.get()
        self.assertNotIn("my-secret-name", att.file.name)

    def test_original_name_path_stripped(self):
        self.login(self.dev)
        f = upload("x.txt", b"x")
        f.name = "../../etc/evil.txt"  # SimpleUploadedFile 이 basename 으로 바꾸므로 멀티파트로 직접 전송
        raw = (
            b"--B\r\nContent-Disposition: form-data; name=\"category\"\r\n\r\nother\r\n"
            b"--B\r\nContent-Disposition: form-data; name=\"title\"\r\n\r\nT\r\n"
            b"--B\r\nContent-Disposition: form-data; name=\"body\"\r\n\r\nB\r\n"
            b"--B\r\nContent-Disposition: form-data; name=\"files\"; filename=\"..\\..\\win\\evil.txt\"\r\n"
            b"Content-Type: text/plain\r\n\r\nzzz\r\n--B--\r\n"
        )
        resp = self.client.post(u("create"), data=raw, content_type="multipart/form-data; boundary=B")
        self.assertEqual(resp.status_code, 302)
        att = ContactAttachment.objects.get()
        self.assertNotIn("/", att.original_name)
        self.assertNotIn("\\", att.original_name)
        self.assertNotIn("..", att.original_name)
        self.assertTrue(Path(att.file.path).resolve().is_relative_to(self.upload_dir.resolve()))

    def test_oversize_file_rejected_with_filename_and_no_item(self):
        big = upload("huge-file.png", b"x" * (MB10 + 1), "image/png")
        resp = self.create(self.dev, files=[upload("ok.txt", b"ok"), big])
        self.assertIn(resp.status_code, (200, 400, 413))
        self.assertContains(resp, "huge-file.png", status_code=resp.status_code)
        self.assertEqual(ContactItem.objects.count(), 0)
        self.assertEqual(ContactAttachment.objects.count(), 0)
        self.assertEqual(ContactHistory.objects.count(), 0)
        self.assertEqual(self.uploaded_paths(), [])

    def test_exactly_10mb_file_accepted(self):
        resp = self.create(self.dev, files=[upload("edge.bin.txt", b"x" * MB10)])
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(ContactAttachment.objects.get().size, MB10)

    def test_sixth_file_rejected_all_or_nothing(self):
        files = [upload(f"f{i}.txt", b"x") for i in range(6)]
        resp = self.create(self.dev, files=files)
        self.assertIn(resp.status_code, (200, 400, 413))
        self.assertEqual(ContactItem.objects.count(), 0)
        self.assertEqual(ContactAttachment.objects.count(), 0)
        self.assertEqual(self.uploaded_paths(), [])

    def test_five_files_accepted(self):
        files = [upload(f"f{i}.txt", b"x") for i in range(5)]
        self.assertEqual(self.create(self.dev, files=files).status_code, 302)
        self.assertEqual(ContactAttachment.objects.count(), 5)
        self.assertEqual(len(self.uploaded_paths()), 5)

    def test_forbidden_extensions_rejected(self):
        for name in ("run.exe", "a.bat", "x.sh", "evil.JS", "doc.txt.exe", "tool.ps1", "setup.msi", "p.jar", "l.lnk"):
            resp = self.create(self.dev, files=[upload(name, b"x")])
            self.assertIn(resp.status_code, (200, 400, 413), name)
            self.assertContains(resp, name, status_code=resp.status_code)
            self.assertEqual(ContactItem.objects.count(), 0, name)
            self.assertEqual(ContactAttachment.objects.count(), 0, name)
        self.assertEqual(self.uploaded_paths(), [])

    def test_forbidden_extension_blocks_whole_submission(self):
        resp = self.create(self.dev, files=[upload("fine.txt", b"x"), upload("bad.exe", b"x")])
        self.assertIn(resp.status_code, (200, 400, 413))
        self.assertEqual(ContactItem.objects.count(), 0)
        self.assertEqual(self.uploaded_paths(), [])

    def test_allowed_types_accepted(self):
        files = [upload("a.png", b"x", "image/png"), upload("b.pdf", b"x", "application/pdf"),
                 upload("c.log", b"x"), upload("d.zip", b"x", "application/zip"), upload("e.csv", b"x")]
        self.assertEqual(self.create(self.dev, files=files).status_code, 302)
        self.assertEqual(ContactAttachment.objects.count(), 5)

    # ---- 다운로드 ----
    def test_download_headers_for_author(self):
        item = make_item(self.dev)
        att = self.add_attachment(item, "report.txt", b"contents-here", "text/plain")
        self.login(self.dev)
        resp = self.client.get(u("attachment", pk=item.pk, aid=att.pk))
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp["Content-Disposition"].startswith("attachment"))
        self.assertIn("report.txt", resp["Content-Disposition"])
        self.assertEqual(resp["X-Content-Type-Options"], "nosniff")
        self.assertEqual(resp["Content-Type"], "application/octet-stream")
        self.assertEqual(read_body(resp), b"contents-here")

    def test_download_forbidden_headers_for_html_upload(self):
        """HTML/SVG 를 올려도 브라우저가 렌더하지 않도록 항상 attachment + octet-stream."""
        item = make_item(self.dev)
        att = self.add_attachment(item, "page.html", b"<script>alert(1)</script>", "text/html")
        self.login(self.dev)
        resp = self.client.get(u("attachment", pk=item.pk, aid=att.pk))
        self.assertEqual(resp["Content-Type"], "application/octet-stream")
        self.assertTrue(resp["Content-Disposition"].startswith("attachment"))
        resp = self.client.get(u("attachment", pk=item.pk, aid=att.pk) + "?inline=1")
        self.assertTrue(resp["Content-Disposition"].startswith("attachment"))
        self.assertEqual(resp["Content-Type"], "application/octet-stream")

    def test_download_admin_ok_others_404_anonymous_redirect(self):
        item = make_item(self.dev)
        att = self.add_attachment(item)
        url = u("attachment", pk=item.pk, aid=att.pk)
        self.assertEqual(self.client.get(url).status_code, 302)
        for user, code in ((self.admin, 200), (self.dev, 200), (self.other, 404), (self.viewer, 404), (self.ops, 404)):
            self.login(user)
            self.assertEqual(self.client.get(url).status_code, code, user.role)

    def test_download_attachment_of_other_item_404(self):
        mine = make_item(self.dev)
        theirs = make_item(self.other)
        att = self.add_attachment(theirs)
        self.login(self.dev)
        self.assertEqual(self.client.get(u("attachment", pk=mine.pk, aid=att.pk)).status_code, 404)
        self.assertEqual(self.client.get(u("attachment", pk=mine.pk, aid=999999)).status_code, 404)

    def test_inline_image_allowed_with_sandbox(self):
        item = make_item(self.dev)
        att = self.add_attachment(item, "shot.png", b"\x89PNG\r\n\x1a\nxxxx", "image/png")
        self.login(self.dev)
        resp = self.client.get(u("attachment", pk=item.pk, aid=att.pk) + "?inline=1")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Content-Type"], "image/png")
        self.assertEqual(resp["X-Content-Type-Options"], "nosniff")
        self.assertIn("sandbox", resp["Content-Security-Policy"])
        self.assertFalse(resp.get("Content-Disposition", "").startswith("attachment"))
        # inline 이 아니면 이미지도 다운로드(attachment)
        resp = self.client.get(u("attachment", pk=item.pk, aid=att.pk))
        self.assertTrue(resp["Content-Disposition"].startswith("attachment"))
        self.assertEqual(resp["Content-Type"], "application/octet-stream")

    def test_inline_image_mime_by_extension(self):
        item = make_item(self.dev)
        self.login(self.dev)
        for ext, mime in (("jpg", "image/jpeg"), ("jpeg", "image/jpeg"), ("gif", "image/gif"),
                          ("webp", "image/webp"), ("bmp", "image/bmp")):
            att = self.add_attachment(item, f"p.{ext}", b"xx", "application/x-bogus")
            resp = self.client.get(u("attachment", pk=item.pk, aid=att.pk) + "?inline=1")
            self.assertEqual(resp["Content-Type"], mime, ext)

    def test_download_missing_file_404(self):
        item = make_item(self.dev)
        att = self.add_attachment(item)
        os.remove(att.file.path)
        self.login(self.dev)
        self.assertEqual(self.client.get(u("attachment", pk=item.pk, aid=att.pk)).status_code, 404)

    # ---- 수정 시 첨부 ----
    def test_edit_remove_and_add_attachments(self):
        item = make_item(self.dev)
        a1 = self.add_attachment(item, "one.txt")
        a2 = self.add_attachment(item, "two.txt")
        p1 = a1.file.path
        self.login(self.dev)
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.client.post(u("edit", pk=item.pk), self.new_data(
                remove_attachment=[str(a1.pk)], files=[upload("three.txt", b"333")]))
        self.assertEqual(resp.status_code, 302)
        names = sorted(item.attachments.values_list("original_name", flat=True))
        self.assertEqual(names, ["three.txt", "two.txt"])
        self.assertFalse(os.path.exists(p1), "빼기한 첨부의 파일은 디스크에서도 지워진다")
        self.assertTrue(os.path.exists(a2.file.path))

    def test_edit_attachment_total_limit_five(self):
        item = make_item(self.dev)
        for i in range(3):
            self.add_attachment(item, f"old{i}.txt")
        self.login(self.dev)
        # 3 + 3 = 6 → 거부, 기존 그대로
        resp = self.client.post(u("edit", pk=item.pk), self.new_data(
            title="바뀐 제목", files=[upload(f"n{i}.txt") for i in range(3)]))
        self.assertNotEqual(resp.status_code, 500)
        self.assertEqual(item.attachments.count(), 3)
        item.refresh_from_db()
        self.assertEqual(item.title, "기본 제목", "첨부 초과로 거부되면 글 수정도 반영되지 않는다")
        # 1개 빼고 3개 추가 = 5 → 통과
        old = item.attachments.first()
        resp = self.client.post(u("edit", pk=item.pk), self.new_data(
            remove_attachment=[str(old.pk)], files=[upload(f"m{i}.txt") for i in range(3)]))
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(item.attachments.count(), 5)
        # 이미 5개 → 1개 더 추가 거부
        resp = self.client.post(u("edit", pk=item.pk), self.new_data(files=[upload("extra.txt")]))
        self.assertEqual(item.attachments.count(), 5)

    def test_edit_cannot_remove_other_items_attachment(self):
        mine = make_item(self.dev)
        theirs = make_item(self.other)
        att = self.add_attachment(theirs, "theirs.txt")
        self.login(self.dev)
        self.client.post(u("edit", pk=mine.pk), self.new_data(remove_attachment=[str(att.pk)]))
        self.assertTrue(ContactAttachment.objects.filter(pk=att.pk).exists())
        self.assertTrue(os.path.exists(att.file.path))

    def test_edit_rejects_forbidden_or_oversize_new_file(self):
        item = make_item(self.dev)
        self.login(self.dev)
        self.client.post(u("edit", pk=item.pk), self.new_data(title="새 제목", files=[upload("x.exe")]))
        self.client.post(u("edit", pk=item.pk), self.new_data(title="새 제목", files=[upload("big.txt", b"x" * (MB10 + 1))]))
        item.refresh_from_db()
        self.assertEqual(item.title, "기본 제목")
        self.assertEqual(item.attachments.count(), 0)
        self.assertEqual(self.uploaded_paths(), [])

    # ---- 삭제 시 파일 ----
    def test_author_delete_removes_files(self):
        item = make_item(self.dev)
        att = self.add_attachment(item)
        path = att.file.path
        self.login(self.dev)
        with self.captureOnCommitCallbacks(execute=True):   # 파일은 커밋 뒤에 지워진다
            resp = self.client.post(u("delete", pk=item.pk))
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(ContactItem.objects.filter(pk=item.pk).exists())
        self.assertFalse(ContactAttachment.objects.filter(pk=att.pk).exists())
        self.assertFalse(os.path.exists(path))

    def test_admin_delete_removes_files(self):
        item = make_item(self.dev, status="done")
        paths = [self.add_attachment(item, f"a{i}.txt").file.path for i in range(2)]
        self.login(self.admin)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(u("admin_delete", pk=item.pk))
        self.assertFalse(ContactItem.objects.filter(pk=item.pk).exists())
        for p in paths:
            self.assertFalse(os.path.exists(p))

    def test_attachment_delete_removes_file(self):
        item = make_item(self.dev)
        att = self.add_attachment(item)
        path = att.file.path
        with self.captureOnCommitCallbacks(execute=True):
            att.delete()
        self.assertFalse(os.path.exists(path))


# ----------------------------------------------------------------------------------------------
# 4. 목록(내 목록 / 전체 보기)
# ----------------------------------------------------------------------------------------------
class ContactListTests(ContactTestBase):

    def test_my_list_only_own_items(self):
        make_item(self.dev, title="DEV-OWN-ITEM")
        make_item(self.other, title="OTHER-PRIVATE-ITEM")
        self.login(self.dev)
        resp = self.client.get(u("index"))
        self.assertContains(resp, "DEV-OWN-ITEM")
        self.assertNotContains(resp, "OTHER-PRIVATE-ITEM")

    def test_admin_my_list_only_own_items(self):
        make_item(self.admin, title="ADMIN-OWN-ITEM")
        make_item(self.dev, title="DEV-ITEM-HIDDEN")
        self.login(self.admin)
        resp = self.client.get(u("index"))
        self.assertContains(resp, "ADMIN-OWN-ITEM")
        self.assertNotContains(resp, "DEV-ITEM-HIDDEN")

    def test_my_list_newest_first(self):
        make_items(self.dev, 3, prefix="ORD")
        self.login(self.dev)
        html = self.client.get(u("index")).content.decode()
        pos = [html.index(f"ORD-{i:04d}-END") for i in range(3)]
        self.assertGreater(pos[0], pos[1])
        self.assertGreater(pos[1], pos[2])

    def test_my_list_empty_message(self):
        self.login(self.dev)
        self.assertContains(self.client.get(u("index")), "아직 올리신 개선·의견이 없습니다")

    def test_my_list_pagination_50_per_page(self):
        make_items(self.dev, 51)
        self.login(self.dev)
        p1 = self.client.get(u("index")).content.decode()
        self.assertIn("QT-0050-END", p1)      # 최신
        self.assertIn("QT-0001-END", p1)      # 50번째
        self.assertNotIn("QT-0000-END", p1)   # 가장 오래된 1건은 2페이지
        p2 = self.client.get(u("index") + "?page=2").content.decode()
        self.assertIn("QT-0000-END", p2)
        self.assertNotIn("QT-0001-END", p2)
        self.assertNotIn("QT-0050-END", p2)

    def test_my_list_page_out_of_range_clamped(self):
        make_items(self.dev, 51)
        self.login(self.dev)
        for q in ("?page=999", "?page=abc", "?page=0", "?page=-1"):
            resp = self.client.get(u("index") + q)
            self.assertEqual(resp.status_code, 200, q)
        last = self.client.get(u("index") + "?page=999").content.decode()
        self.assertIn("QT-0000-END", last)
        first = self.client.get(u("index") + "?page=abc").content.decode()
        self.assertIn("QT-0050-END", first)

    def test_my_list_shows_status_and_category_labels(self):
        make_item(self.dev, title="A1", status="received", category="dashboard")
        make_item(self.dev, title="A2", status="in_progress", category="api_test")
        make_item(self.dev, title="A3", status="done", category="notify")
        make_item(self.dev, title="A4", status="declined", category="account")
        self.login(self.dev)
        html = self.client.get(u("index")).content.decode()
        for label in ("처리 중", "처리 완료", "반려"):
            self.assertIn(label, html)
        for label in ("Dashboard", "API Test Automation", "담당자·Slack 알림", "계정 관련 이슈"):
            self.assertIn(label, html)

    # ---- 전체 보기 ----
    def test_board_shows_others_without_email_and_attachments(self):
        item = make_item(self.other, title="BOARD-OTHER-ITEM", body="게시판 본문 내용", status="done")
        self.add_attachment(item, "secret-attachment-name.txt")
        make_item(self.dev, title="BOARD-DEV-ITEM")
        self.login(self.dev)
        resp = self.client.get(u("board"))
        self.assertContains(resp, "BOARD-OTHER-ITEM")
        self.assertContains(resp, "BOARD-DEV-ITEM")
        html = resp.content.decode()
        self.assertIn("other1", html.lower())            # 작성자 이름만
        self.assertNotIn("other1@example.com", html)      # 이메일 미노출
        self.assertNotIn("secret-attachment-name", html)  # 첨부 미노출
        self.assertNotIn("/attachments/", html)

    def test_board_shows_handler_comment(self):
        item = make_item(self.other, title="BOARD-C", status="done")
        ContactComment.objects.create(item=item, author=self.admin, kind="handler", body="처리 답변 BOARD-HANDLER-NOTE")
        self.login(self.dev)
        self.assertContains(self.client.get(u("board")), "BOARD-HANDLER-NOTE")

    def test_board_read_only_no_mutation_links(self):
        item = make_item(self.other, title="BOARD-RO")
        self.login(self.other)
        html = self.client.get(u("board")).content.decode()
        for name in ("edit", "delete", "comment"):
            self.assertNotIn(u(name, pk=item.pk), html, name)

    def test_board_status_filter(self):
        make_item(self.other, title="BF-RECEIVED", status="received")
        make_item(self.other, title="BF-DONE", status="done")
        self.login(self.dev)
        resp = self.client.get(u("board") + "?status=done")
        self.assertContains(resp, "BF-DONE")
        self.assertNotContains(resp, "BF-RECEIVED")

    def test_board_pagination(self):
        make_items(self.other, 51, prefix="BP")
        self.login(self.dev)
        p1 = self.client.get(u("board")).content.decode()
        self.assertIn("BP-0050-END", p1)
        self.assertNotIn("BP-0000-END", p1)
        p2 = self.client.get(u("board") + "?page=2").content.decode()
        self.assertIn("BP-0000-END", p2)
        self.assertEqual(self.client.get(u("board") + "?page=999").status_code, 200)

    def test_board_escapes_user_input(self):
        make_item(self.other, title="<script>alert(9)</script>", body="<img src=x onerror=alert(1)>")
        self.login(self.dev)
        html = self.client.get(u("board")).content.decode()
        self.assertNotIn("<script>alert(9)</script>", html)
        self.assertNotIn("<img src=x onerror=alert(1)>", html)


# ----------------------------------------------------------------------------------------------
# 5. 작성자 수정 / 삭제
# ----------------------------------------------------------------------------------------------
class ContactEditDeleteTests(ContactTestBase):

    def test_edit_in_every_status(self):
        for status in ALL_STATUSES:
            item = make_item(self.dev, status=status, title=f"orig-{status}")
            self.login(self.dev)
            resp = self.client.post(u("edit", pk=item.pk), self.new_data(title=f"edited-{status}", category="dashboard"))
            self.assertEqual(resp.status_code, 302, status)
            item.refresh_from_db()
            self.assertEqual(item.title, f"edited-{status}")
            self.assertEqual(item.category, "dashboard")
            self.assertEqual(item.status, status, "수정은 상태를 바꾸지 않는다")
            self.assertIsNotNone(item.edited_at)
            self.assertTrue(item.is_edited)

    def test_edited_at_only_when_content_changed(self):
        item = make_item(self.dev, title="T", body="B", category="other")
        self.login(self.dev)
        same = {"category": "other", "title": "T", "body": "B"}
        self.assertEqual(self.client.post(u("edit", pk=item.pk), same).status_code, 302)
        item.refresh_from_db()
        self.assertIsNone(item.edited_at)
        self.assertFalse(item.is_edited)
        # 앞뒤 공백/CRLF 만 다른 경우도 실제 변화가 아니다
        self.client.post(u("edit", pk=item.pk), {"category": "other", "title": "  T  ", "body": "B"})
        item.refresh_from_db()
        self.assertIsNone(item.edited_at)
        # 실제 변경
        self.client.post(u("edit", pk=item.pk), {"category": "other", "title": "T2", "body": "B"})
        item.refresh_from_db()
        first = item.edited_at
        self.assertIsNotNone(first)
        # 같은 내용 다시 저장 → 갱신 안 함
        self.client.post(u("edit", pk=item.pk), {"category": "other", "title": "T2", "body": "B"})
        item.refresh_from_db()
        self.assertEqual(item.edited_at, first)
        # 분류만 바꿔도 변경
        self.client.post(u("edit", pk=item.pk), {"category": "notify", "title": "T2", "body": "B"})
        item.refresh_from_db()
        self.assertGreater(item.edited_at, first)
        self.assertEqual(item.category, "notify")

    def test_edit_with_attachment_change_counts_as_edit(self):
        item = make_item(self.dev)
        att = self.add_attachment(item)
        self.login(self.dev)
        self.client.post(u("edit", pk=item.pk), self.new_data(
            title=item.title, body=item.body, category=item.category, remove_attachment=[str(att.pk)]))
        item.refresh_from_db()
        self.assertEqual(item.attachments.count(), 0)

    def test_edit_validation_failures_leave_item_untouched(self):
        item = make_item(self.dev, title="원래", body="원래 내용")
        self.login(self.dev)
        for bad in (
            {"title": ""}, {"title": "가" * 201}, {"body": ""}, {"body": "a" * 100_001}, {"category": ""}, {"category": "zzz"},
        ):
            resp = self.client.post(u("edit", pk=item.pk), self.new_data(**{"title": "원래", "body": "원래 내용", **bad}))
            self.assertNotEqual(resp.status_code, 500)
            item.refresh_from_db()
            self.assertEqual((item.title, item.body, item.category), ("원래", "원래 내용", "other"), bad)
            self.assertIsNone(item.edited_at, bad)

    def test_edit_does_not_touch_status_history_or_handler(self):
        item = make_item(self.dev, status="done", handled_by=self.admin, handled_at=timezone.now())
        self.login(self.dev)
        self.client.post(u("edit", pk=item.pk), self.new_data(title="바꿈"))
        item.refresh_from_db()
        self.assertEqual(item.status, "done")
        self.assertEqual(item.handled_by, self.admin)
        self.assertIsNotNone(item.handled_at)
        self.assertEqual(item.history.count(), 0)

    def test_edit_ignores_author_and_status_fields(self):
        item = make_item(self.dev)
        self.login(self.dev)
        self.client.post(u("edit", pk=item.pk), self.new_data(
            title="바뀜", author=str(self.other.pk), status="done", handled_by=str(self.admin.pk)))
        item.refresh_from_db()
        self.assertEqual(item.author, self.dev)
        self.assertEqual(item.status, "received")

    def test_author_delete_only_when_received(self):
        item = make_item(self.dev, status="received")
        self.login(self.dev)
        resp = self.client.post(u("delete", pk=item.pk))
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(ContactItem.objects.filter(pk=item.pk).exists())

    def test_author_delete_refused_after_handling_started(self):
        for status in ("in_progress", "done", "declined"):
            item = make_item(self.dev, status=status, title=f"del-{status}")
            self.login(self.dev)
            resp = self.client.post(u("delete", pk=item.pk), follow=True)
            self.assertEqual(resp.status_code, 200, status)
            self.assertTrue(ContactItem.objects.filter(pk=item.pk).exists(), status)
            msgs = [str(m) for m in resp.context["messages"]]
            self.assertTrue(msgs, f"{status}: 거절 안내 메시지가 있어야 한다")

    def test_author_delete_is_not_logged_with_content_and_no_slack(self):
        item = make_item(self.dev, title="DEL-SECRET-TITLE")
        self.login(self.dev)
        self.client.post(u("delete", pk=item.pk))
        self.slack.assert_not_called()
        for log in ActivityLog.objects.all():
            self.assertNotIn("DEL-SECRET-TITLE", f"{log.target_name} {log.detail}")

    def test_admin_delete_any_status_redirects_to_admin_list(self):
        for status in ALL_STATUSES:
            item = make_item(self.dev, status=status, title=f"admdel-{status}")
            self.login(self.admin)
            resp = self.client.post(u("admin_delete", pk=item.pk))
            self.assertEqual(resp.status_code, 302, status)
            self.assertIn(u("admin_list"), resp["Location"])
            self.assertFalse(ContactItem.objects.filter(pk=item.pk).exists(), status)

    def test_admin_delete_via_user_route_any_status(self):
        item = make_item(self.dev, status="done")
        self.login(self.admin)
        resp = self.client.post(u("delete", pk=item.pk))
        self.assertEqual(resp.status_code, 302)
        self.assertIn(u("admin_list"), resp["Location"])
        self.assertFalse(ContactItem.objects.filter(pk=item.pk).exists())

    def test_admin_delete_activity_log_has_no_title_or_body(self):
        item = make_item(self.dev, title="ADMDEL-SECRET-TITLE", body="ADMDEL-SECRET-BODY", status="in_progress")
        ContactComment.objects.create(item=item, author=self.admin, kind="handler", body="ADMDEL-SECRET-COMMENT")
        pk = item.pk
        self.login(self.admin)
        self.client.post(u("admin_delete", pk=pk))
        log = ActivityLog.objects.get(action="contact_deleted")
        self.assertEqual(log.user, self.admin)
        blob = " ".join([log.target_id, log.target_name, log.detail])
        for secret in ("ADMDEL-SECRET-TITLE", "ADMDEL-SECRET-BODY", "ADMDEL-SECRET-COMMENT"):
            self.assertNotIn(secret, blob)
        self.assertIn(str(pk), blob)

    def test_admin_delete_cascades_comments_and_history(self):
        item = make_item(self.dev)
        ContactComment.objects.create(item=item, author=self.dev, kind="author", body="c")
        ContactHistory.objects.create(item=item, actor=self.dev, from_status="", to_status="received")
        self.login(self.admin)
        self.client.post(u("admin_delete", pk=item.pk))
        self.assertEqual(ContactComment.objects.count(), 0)
        self.assertEqual(ContactHistory.objects.count(), 0)


# ----------------------------------------------------------------------------------------------
# 6. 관리자 처리 / 코멘트 / 관리자 목록
# ----------------------------------------------------------------------------------------------
class ContactProcessTests(ContactTestBase):

    def process(self, item, status, comment="", user=None):
        self.login(user or self.admin)
        return self.client.post(u("admin_process", pk=item.pk), {"status": status, "comment": comment})

    def test_all_status_transitions_allowed(self):
        for src in ALL_STATUSES:
            for dst in ALL_STATUSES:
                with self.subTest(src=src, dst=dst):
                    item = make_item(self.dev, status=src, title=f"{src}->{dst}")
                    if src in ("done", "declined"):
                        ContactItem.objects.filter(pk=item.pk).update(handled_by=self.admin2, handled_at=timezone.now())
                    resp = self.process(item, dst, comment="사유/답변")
                    self.assertEqual(resp.status_code, 302)
                    item.refresh_from_db()
                    self.assertEqual(item.status, dst)
                    # 이력: 상태가 바뀐 때만 1줄
                    self.assertEqual(item.history.count(), 0 if src == dst else 1)
                    if src != dst:
                        h = item.history.get()
                        self.assertEqual((h.from_status, h.to_status, h.actor), (src, dst, self.admin))
                    # 코멘트와 함께 저장 → 1건(kind=handler)
                    c = item.comments.get()
                    self.assertEqual((c.kind, c.author, c.body), ("handler", self.admin, "사유/답변"))
                    # 처리자/처리일
                    if dst in ("done", "declined"):
                        self.assertIsNotNone(item.handled_at)
                        self.assertIsNotNone(item.handled_by)
                    else:
                        self.assertIsNone(item.handled_at)

    def test_entering_done_records_handler_and_time(self):
        item = make_item(self.dev, status="in_progress")
        before = timezone.now()
        self.process(item, "done", user=self.admin2)
        item.refresh_from_db()
        self.assertEqual(item.handled_by, self.admin2)
        self.assertGreaterEqual(item.handled_at, before)

    def test_leaving_done_clears_handled_at(self):
        item = make_item(self.dev, status="in_progress")
        self.process(item, "done")
        self.process(item, "in_progress")
        item.refresh_from_db()
        self.assertEqual(item.status, "in_progress")
        self.assertIsNone(item.handled_at)
        self.process(item, "done")
        self.process(item, "received")
        item.refresh_from_db()
        self.assertIsNone(item.handled_at)
        self.assertEqual(item.history.count(), 4)

    def test_declined_requires_comment(self):
        for blank in ("", "   ", "\n\t"):
            item = make_item(self.dev, status="in_progress", title=f"dec-{len(blank)}")
            resp = self.process(item, "declined", blank)
            self.assertNotEqual(resp.status_code, 500)
            item.refresh_from_db()
            self.assertEqual(item.status, "in_progress")
            self.assertEqual(item.history.count(), 0)
            self.assertEqual(item.comments.count(), 0)
            self.assertIsNone(item.handled_at)
        self.slack.assert_not_called()

    def test_declined_with_comment_ok(self):
        item = make_item(self.dev)
        self.process(item, "declined", "지금은 지원하지 않습니다")
        item.refresh_from_db()
        self.assertEqual(item.status, "declined")
        self.assertEqual(item.comments.get().body, "지금은 지원하지 않습니다")

    def test_other_statuses_do_not_require_comment(self):
        for st in ("in_progress", "done"):
            item = make_item(self.dev, title=f"nc-{st}")
            self.process(item, st)
            item.refresh_from_db()
            self.assertEqual(item.status, st)
            self.assertEqual(item.comments.count(), 0)

    def test_same_status_no_comment_makes_nothing(self):
        item = make_item(self.dev, status="in_progress")
        self.process(item, "in_progress")
        self.assertEqual(item.history.count(), 0)
        self.assertEqual(item.comments.count(), 0)

    def test_invalid_status_rejected(self):
        item = make_item(self.dev)
        for bad in ("", "bogus", "DONE"):
            resp = self.process(item, bad)
            self.assertNotEqual(resp.status_code, 500)
            item.refresh_from_db()
            self.assertEqual(item.status, "received")
            self.assertEqual(item.history.count(), 0)

    def test_process_comment_too_long_rejected(self):
        item = make_item(self.dev)
        resp = self.process(item, "in_progress", "c" * 100_001)
        self.assertNotEqual(resp.status_code, 500)
        item.refresh_from_db()
        self.assertEqual(item.status, "received")
        self.assertEqual(item.comments.count(), 0)

    def test_process_activity_log_no_comment_body(self):
        item = make_item(self.dev, title="PROC-SECRET-TITLE")
        self.process(item, "done", "PROC-SECRET-COMMENT")
        log = ActivityLog.objects.get(action="contact_processed")
        self.assertEqual(log.user, self.admin)
        blob = " ".join([log.target_id, log.target_name, log.detail])
        self.assertNotIn("PROC-SECRET-COMMENT", blob)
        self.assertNotIn("PROC-SECRET-TITLE", blob)

    def test_process_on_own_item_comment_is_author_kind(self):
        item = make_item(self.admin)
        self.process(item, "in_progress", "내가 쓴 글 처리")
        self.assertEqual(item.comments.get().kind, "author")

    def test_comment_only_keeps_status(self):
        item = make_item(self.dev, status="in_progress")
        self.login(self.admin)
        resp = self.client.post(u("admin_comment", pk=item.pk), {"body": "진행 상황 공유"})
        self.assertEqual(resp.status_code, 302)
        item.refresh_from_db()
        self.assertEqual(item.status, "in_progress")
        self.assertEqual(item.history.count(), 0)
        c = item.comments.get()
        self.assertEqual((c.kind, c.author, c.body), ("handler", self.admin, "진행 상황 공유"))

    def test_comment_empty_rejected(self):
        item = make_item(self.dev)
        self.login(self.admin)
        for bad in ("", "  \n "):
            self.client.post(u("admin_comment", pk=item.pk), {"body": bad})
            self.client.post(u("comment", pk=item.pk), {"body": bad})
        self.assertEqual(item.comments.count(), 0)
        self.login(self.dev)
        self.client.post(u("comment", pk=item.pk), {"body": " "})
        self.assertEqual(item.comments.count(), 0)

    def test_comment_too_long_rejected(self):
        item = make_item(self.dev)
        self.login(self.dev)
        self.client.post(u("comment", pk=item.pk), {"body": "a" * 100_001})
        self.assertEqual(item.comments.count(), 0)
        self.client.post(u("comment", pk=item.pk), {"body": "a" * 100_000})
        self.assertEqual(item.comments.count(), 1)

    def test_author_comment_in_any_status(self):
        for status in ALL_STATUSES:
            item = make_item(self.dev, status=status, title=f"ac-{status}")
            self.login(self.dev)
            self.client.post(u("comment", pk=item.pk), {"body": "추가 문의"})
            c = item.comments.get()
            self.assertEqual(c.kind, "author", status)
            item.refresh_from_db()
            self.assertEqual(item.status, status)

    def test_admin_comment_on_own_item_is_author_kind(self):
        item = make_item(self.admin)
        self.login(self.admin)
        self.client.post(u("comment", pk=item.pk), {"body": "내 글에 내가"})
        self.client.post(u("admin_comment", pk=item.pk), {"body": "내 글에 내가 2"})
        self.assertEqual(list(item.comments.values_list("kind", flat=True)), ["author", "author"])

    def test_author_comment_limit_100(self):
        item = make_item(self.dev)
        ContactComment.objects.bulk_create(
            [ContactComment(item=item, author=self.dev, kind="author", body=f"c{i}") for i in range(100)])
        self.login(self.dev)
        resp = self.client.post(u("comment", pk=item.pk), {"body": "101번째"})
        self.assertNotEqual(resp.status_code, 500)
        self.assertEqual(item.comments.filter(kind="author").count(), 100)
        # 작성자 상한이 처리 담당 코멘트를 막지는 않는다
        self.login(self.admin)
        self.client.post(u("admin_comment", pk=item.pk), {"body": "처리 코멘트"})
        self.assertEqual(item.comments.filter(kind="handler").count(), 1)

    def test_author_comment_99_still_allowed(self):
        item = make_item(self.dev)
        ContactComment.objects.bulk_create(
            [ContactComment(item=item, author=self.dev, kind="author", body=f"c{i}") for i in range(99)])
        self.login(self.dev)
        self.client.post(u("comment", pk=item.pk), {"body": "100번째"})
        self.assertEqual(item.comments.filter(kind="author").count(), 100)

    def test_handler_comment_limit_200(self):
        item = make_item(self.dev)
        ContactComment.objects.bulk_create(
            [ContactComment(item=item, author=self.admin, kind="handler", body=f"c{i}") for i in range(200)])
        self.login(self.admin)
        resp = self.client.post(u("admin_comment", pk=item.pk), {"body": "201번째"})
        self.assertNotEqual(resp.status_code, 500)
        self.assertEqual(item.comments.filter(kind="handler").count(), 200)
        # 처리 저장에 딸린 코멘트도 상한 적용 → 거부되면 상태도 안 바뀐다
        resp = self.client.post(u("admin_process", pk=item.pk), {"status": "done", "comment": "또 코멘트"})
        item.refresh_from_db()
        self.assertEqual(item.comments.filter(kind="handler").count(), 200)
        self.assertEqual(item.status, "received")

    def test_process_post_on_missing_item_404(self):
        self.login(self.admin)
        self.assertEqual(self.client.post(u("admin_process", pk=999999), {"status": "done"}).status_code, 404)
        self.assertEqual(self.client.post(u("admin_comment", pk=999999), {"body": "x"}).status_code, 404)
        self.assertEqual(self.client.post(u("admin_delete", pk=999999)).status_code, 404)


class ContactAdminListTests(ContactTestBase):

    def setUp(self):
        super().setUp()
        self.alice = make_user("alice", "tribe_dev", email="Alice.Park@Corp.example", first_name="Alice")
        self.bob = make_user("bob", "tribe_dev", email="bob@corp.example", first_name="Bob")
        self.i_recv = make_item(self.alice, title="LIST-RECV", status="received", category="dashboard", body="alpha body")
        self.i_prog = make_item(self.bob, title="LIST-PROG", status="in_progress", category="notify", body="beta body")
        self.i_done = make_item(self.alice, title="LIST-DONE", status="done", category="dashboard", body="gamma body")
        self.i_decl = make_item(self.bob, title="LIST-DECL", status="declined", category="notify", body="delta UNIQUEWORD")
        self.login(self.admin)

    def titles_in(self, resp):
        html = resp.content.decode()
        return {t for t in ("LIST-RECV", "LIST-PROG", "LIST-DONE", "LIST-DECL") if t in html}

    def test_default_filter_is_unhandled(self):
        resp = self.client.get(u("admin_list"))
        self.assertEqual(self.titles_in(resp), {"LIST-RECV", "LIST-PROG"})

    def test_status_filters(self):
        expected = {
            "all": {"LIST-RECV", "LIST-PROG", "LIST-DONE", "LIST-DECL"},
            "unhandled": {"LIST-RECV", "LIST-PROG"},
            "received": {"LIST-RECV"},
            "in_progress": {"LIST-PROG"},
            "done": {"LIST-DONE"},
            "declined": {"LIST-DECL"},
        }
        for status, want in expected.items():
            resp = self.client.get(u("admin_list") + f"?status={status}")
            self.assertEqual(self.titles_in(resp), want, status)

    def test_category_filter_combined_with_status(self):
        resp = self.client.get(u("admin_list") + "?status=all&category=notify")
        self.assertEqual(self.titles_in(resp), {"LIST-PROG", "LIST-DECL"})
        resp = self.client.get(u("admin_list") + "?status=done&category=notify")
        self.assertEqual(self.titles_in(resp), set())
        resp = self.client.get(u("admin_list") + "?category=dashboard")  # 기본 미처리 + 분류
        self.assertEqual(self.titles_in(resp), {"LIST-RECV"})

    def test_search_title_body_author_name_email_case_insensitive(self):
        base = u("admin_list") + "?status=all&q="
        cases = {
            "list-done": {"LIST-DONE"},                 # 제목, 대소문자 무시
            "UNIQUEword": {"LIST-DECL"},                # 내용
            "ALICE": {"LIST-RECV", "LIST-DONE"},        # 작성자 이름/아이디
            "bob": {"LIST-PROG", "LIST-DECL"},
            "alice.park@corp": {"LIST-RECV", "LIST-DONE"},   # 이메일 부분일치·대소문자 무시
            "CORP.EXAMPLE": {"LIST-RECV", "LIST-PROG", "LIST-DONE", "LIST-DECL"},
            "nomatch-zzz": set(),
        }
        for q, want in cases.items():
            self.assertEqual(self.titles_in(self.client.get(base + q)), want, q)

    def test_search_combined_with_status_and_category(self):
        resp = self.client.get(u("admin_list") + "?status=all&category=dashboard&q=alice")
        self.assertEqual(self.titles_in(resp), {"LIST-RECV", "LIST-DONE"})
        resp = self.client.get(u("admin_list") + "?status=done&category=dashboard&q=alice")
        self.assertEqual(self.titles_in(resp), {"LIST-DONE"})
        resp = self.client.get(u("admin_list") + "?status=received&q=bob")
        self.assertEqual(self.titles_in(resp), set())

    def test_invalid_filter_values_do_not_break(self):
        for q in ("?status=bogus", "?category=bogus", "?page=zzz", "?q=%25", "?status=all&q=%27%22"):
            self.assertEqual(self.client.get(u("admin_list") + q).status_code, 200, q)

    def test_counts_in_context(self):
        resp = self.client.get(u("admin_list"))
        counts = resp.context["counts"]
        # 구조가 dict(status→건수) 이거나 객체여도 값은 아래 4종 건수가 들어 있어야 한다.
        flat = dict(counts) if not isinstance(counts, dict) else counts
        for status in ALL_STATUSES:
            self.assertEqual(flat.get(status), 1, status)

    def test_pagination_50(self):
        ContactItem.objects.all().delete()
        make_items(self.alice, 51, prefix="AP")
        p1 = self.client.get(u("admin_list")).content.decode()
        self.assertIn("AP-0050-END", p1)
        self.assertIn("AP-0001-END", p1)
        self.assertNotIn("AP-0000-END", p1)
        p2 = self.client.get(u("admin_list") + "?page=2").content.decode()
        self.assertIn("AP-0000-END", p2)
        self.assertNotIn("AP-0001-END", p2)
        self.assertEqual(self.client.get(u("admin_list") + "?page=999").status_code, 200)

    def test_pagination_keeps_filters_in_links(self):
        ContactItem.objects.all().delete()
        make_items(self.alice, 51, prefix="AF")
        html = self.client.get(u("admin_list") + "?status=all&q=AF").content.decode()
        self.assertRegex(html, r"page=2[^\"']*")
        m = re.search(r'href="([^"]*page=2[^"]*)"', html)
        self.assertIsNotNone(m)
        self.assertIn("status=all", m.group(1))

    def test_list_shows_author_name_and_email(self):
        html = self.client.get(u("admin_list") + "?status=all").content.decode()
        self.assertIn("Alice.Park@corp.example", html)

    def test_admin_detail_shows_content_history_and_comments(self):
        ContactHistory.objects.create(item=self.i_recv, actor=self.alice, from_status="", to_status="received")
        ContactComment.objects.create(item=self.i_recv, author=self.alice, kind="author", body="작성자 추가 코멘트-AAA")
        ContactComment.objects.create(item=self.i_recv, author=self.admin, kind="handler", body="처리 코멘트-BBB")
        self.add_attachment(self.i_recv, "adm-visible.txt")
        resp = self.client.get(u("admin_detail", pk=self.i_recv.pk))
        for needle in ("LIST-RECV", "alpha body", "작성자 추가 코멘트-AAA", "처리 코멘트-BBB",
                       "adm-visible.txt", "Alice.Park@corp.example"):
            self.assertContains(resp, needle)
        html = resp.content.decode()
        self.assertIn("[처리 담당]", html)
        self.assertIn("[작성자]", html)

    def test_admin_detail_escapes_user_input(self):
        it = make_item(self.alice, title="<script>alert(7)</script>", body="<b onmouseover=x>b</b>")
        ContactComment.objects.create(item=it, author=self.alice, kind="author", body="<script>c()</script>")
        html = self.client.get(u("admin_detail", pk=it.pk)).content.decode()
        self.assertNotIn("<script>alert(7)</script>", html)
        self.assertNotIn("<script>c()</script>", html)
        self.assertNotIn("<b onmouseover=x>", html)


class ContactUnhandledCountTests(ContactTestBase):

    def setUp(self):
        super().setUp()
        make_item(self.dev, status="received")
        make_item(self.dev, status="in_progress")
        make_item(self.dev, status="done")
        make_item(self.dev, status="declined")

    def _ctx(self, user):
        from .context_processors import contact_counts
        req = RequestFactory().get("/")
        req.user = user
        return contact_counts(req)

    def test_admin_sees_received_plus_in_progress(self):
        self.assertEqual(self._ctx(self.admin)["contact_unhandled_count"], 2)

    def test_non_admin_sees_zero(self):
        for user in (self.dev, self.viewer, self.ops, self.other):
            self.assertEqual(self._ctx(user)["contact_unhandled_count"], 0, user.role)

    def test_anonymous_zero(self):
        from django.contrib.auth.models import AnonymousUser
        self.assertEqual(self._ctx(AnonymousUser())["contact_unhandled_count"], 0)

    def test_db_error_falls_back_to_zero(self):
        with mock.patch("apps.contact.models.ContactItem.objects") as objs:
            objs.filter.side_effect = RuntimeError("boom")
            objs.exclude.side_effect = RuntimeError("boom")
            objs.all.side_effect = RuntimeError("boom")
            objs.count.side_effect = RuntimeError("boom")
            self.assertEqual(self._ctx(self.admin)["contact_unhandled_count"], 0)

    def test_count_updates_after_processing(self):
        item = make_item(self.dev, status="received")
        self.assertEqual(self._ctx(self.admin)["contact_unhandled_count"], 3)
        self.login(self.admin)
        self.client.post(u("admin_process", pk=item.pk), {"status": "done", "comment": ""})
        self.assertEqual(self._ctx(self.admin)["contact_unhandled_count"], 2)

    def test_available_in_template_context(self):
        self.login(self.admin)
        resp = self.client.get(u("index"))
        self.assertEqual(resp.context["contact_unhandled_count"], 2)
        self.login(self.dev)
        resp = self.client.get(u("index"))
        self.assertEqual(resp.context["contact_unhandled_count"], 0)


# ----------------------------------------------------------------------------------------------
# 7. Slack 알림 (모든 Slack 호출은 mock — 실제 네트워크 호출 없음)
# ----------------------------------------------------------------------------------------------
class _SyncThread:
    """daemon thread 대신 호출 즉시 target 을 현재 스레드에서 돌리는 대역 — Slack 전송 경로를 동기로 검증한다."""

    def __init__(self, target=None, name=None, daemon=None, **kwargs):
        self._target = target

    def start(self):
        self._target()

    def join(self, timeout=None):
        return None


class ContactSlackBase(ContactTestBase):
    """Slack 켠 상태 + 가짜 사용자 디렉터리. 요청은 반드시 self.post() 로 보낸다(on_commit 콜백을 실행해야 알림이 나간다)."""

    # 처리 담당 = 활성 QPE Admin(self.admin → U_ADMIN1, self.admin2 → U_ADMIN2) + superuser. 채널 게시는 없다(전부 DM).

    def setUp(self):
        super().setUp()
        os.environ.update({
            "CONTACT_SLACK_NOTIFY": "true",
            "SLACK_BOT_TOKEN": FAKE_BOT_TOKEN,
        })
        self.directory = {
            "dev1@example.com": "U_DEV",
            "other1@example.com": "U_OTHER",
            "admin1@example.com": "U_ADMIN1",
            "admin2@example.com": "U_ADMIN2",
        }
        self.slack.side_effect = self._fake_api
        fake_threading = SimpleNamespace(
            Thread=_SyncThread, Lock=threading.Lock, current_thread=threading.current_thread)
        p = mock.patch.object(contact_slack, "threading", fake_threading)
        p.start()
        self.addCleanup(p.stop)

    def _fake_api(self, method, payload):
        if method == "users.lookupByEmail":
            uid = self.directory.get((payload.get("email") or "").lower())
            if uid:
                return {"ok": True, "user": {"id": uid}}
            return {"ok": False, "error": "users_not_found"}
        return {"ok": True}

    # ---- 요청 / 조회 헬퍼 ----
    def post(self, url, data=None, user=None, **kwargs):
        if user is not None:
            self.login(user)
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(url, data or {}, **kwargs)

    def submit(self, user=None, **over):
        return self.post(u("create"), self.new_data(**over), user=user)

    def process(self, item, status, comment="", user=None):
        return self.post(u("admin_process", pk=item.pk), {"status": status, "comment": comment}, user=user or self.admin)

    def posts(self):
        """chat.postMessage 호출들의 payload."""
        return [c.args[1] for c in self.slack.call_args_list if c.args[0] == "chat.postMessage"]

    def lookups(self):
        return [c.args[1]["email"] for c in self.slack.call_args_list if c.args[0] == "users.lookupByEmail"]

    def texts_to(self, channel):
        return [p["text"] for p in self.posts() if p["channel"] == channel]

    def one_text_to(self, channel):
        texts = self.texts_to(channel)
        self.assertEqual(len(texts), 1, f"{channel} 로 간 메시지: {texts}")
        return texts[0]


class ContactSlackDisabledTests(ContactTestBase):
    """CONTACT_SLACK_NOTIFY 가 정확히 `true` 가 아니거나 토큰이 없으면 어떤 Slack 호출도 없다."""

    def _flows(self):
        """접수 → 상태 변경 → 코멘트 2종 → 수정 → 삭제까지 전부 돌린다(on_commit 도 실행)."""
        fake_threading = SimpleNamespace(
            Thread=_SyncThread, Lock=threading.Lock, current_thread=threading.current_thread)
        with mock.patch.object(contact_slack, "threading", fake_threading):
            with self.captureOnCommitCallbacks(execute=True):
                self.login(self.dev)
                self.client.post(u("create"), self.new_data(title="OFF-1"))
                item = ContactItem.objects.get(title="OFF-1")
                self.client.post(u("comment", pk=item.pk), {"body": "작성자 코멘트"})
                self.client.post(u("edit", pk=item.pk), self.new_data(title="OFF-1b"))
                self.login(self.admin)
                self.client.post(u("admin_process", pk=item.pk), {"status": "in_progress", "comment": "처리 시작"})
                self.client.post(u("admin_process", pk=item.pk), {"status": "done", "comment": ""})
                self.client.post(u("admin_comment", pk=item.pk), {"body": "관리자 코멘트"})
                self.client.post(u("admin_delete", pk=item.pk))

    def test_default_off_makes_no_calls(self):
        os.environ["SLACK_BOT_TOKEN"] = FAKE_BOT_TOKEN
        self._flows()
        self.slack.assert_not_called()

    def test_only_exact_true_enables(self):
        os.environ["SLACK_BOT_TOKEN"] = FAKE_BOT_TOKEN
        for value in ("", "false", "True", "TRUE", "1", "yes", "on", " true", "true "):
            os.environ["CONTACT_SLACK_NOTIFY"] = value
            ContactItem.objects.all().delete()
            self._flows()
            self.slack.assert_not_called()

    def test_enabled_but_no_token_makes_no_calls(self):
        os.environ["CONTACT_SLACK_NOTIFY"] = "true"
        os.environ["SLACK_BOT_TOKEN"] = ""
        self._flows()
        self.slack.assert_not_called()

    def test_off_even_when_item_actions_succeed(self):
        """알림이 꺼져 있어도 접수 자체는 정상(응답 302, 글 생성)."""
        self.login(self.dev)
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.client.post(u("create"), self.new_data())
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(ContactItem.objects.count(), 1)
        self.slack.assert_not_called()


class ContactSlackCreatedTests(ContactSlackBase):

    def test_created_notifies_author_and_handlers(self):
        resp = self.submit(self.dev, category="notify", title="알림이 안 와요", body="BODY-SECRET-XYZ 입니다")
        self.assertEqual(resp.status_code, 302)
        item = ContactItem.objects.get()
        # 작성자 DM
        author_text = self.one_text_to("U_DEV")
        self.assertIn("*개선·의견이 접수되었습니다*", author_text)
        self.assertIn(f"#{item.pk}", author_text)
        self.assertIn("담당자·Slack 알림", author_text)
        self.assertIn("알림이 안 와요", author_text)
        self.assertIn(f"<https://qw.jkintra.net/qg/contact/{item.pk}/|내 처리 현황에서 보기>", author_text)
        # 처리 담당: 활성 Admin 계정 전원에게 개인 DM
        for target in ("U_ADMIN1", "U_ADMIN2"):
            text = self.one_text_to(target)
            self.assertIn("*새 개선·의견이 접수되었습니다*", text, target)
            self.assertIn("알림이 안 와요", text, target)
            self.assertIn(self.dev.first_name, text, target)  # 작성자 이름
            self.assertIn(f"https://qw.jkintra.net/qg/contact/admin/{item.pk}/", text, target)
        self.assertEqual(len(self.posts()), 3)  # 작성자 DM + 관리자 2명 DM

    def test_created_text_has_no_email_or_body(self):
        self.submit(self.dev, title="제목-T", body="BODY-SECRET-XYZ")
        self.assertTrue(self.posts())
        for p in self.posts():
            self.assertNotIn("dev1@example.com", p["text"])
            self.assertNotIn("BODY-SECRET-XYZ", p["text"])
            self.assertNotIn(FAKE_BOT_TOKEN, p["text"])

    def test_payload_flags(self):
        self.submit(self.dev)
        self.assertTrue(self.posts())
        for p in self.posts():
            self.assertEqual(p["parse"], "none")
            self.assertIs(p["unfurl_links"], False)
            self.assertIs(p["unfurl_media"], False)
            self.assertIsInstance(p["text"], str)

    def test_author_who_is_handler_email_skips_handler_dm(self):
        self.submit(self.admin, title="관리자가 직접 접수")
        self.assertEqual(len(self.texts_to("U_ADMIN1")), 1, "작성자 확인 DM 1건만(담당 알림 DM 은 생략)")
        self.assertIn("*개선·의견이 접수되었습니다*", self.texts_to("U_ADMIN1")[0])
        self.assertEqual(len(self.texts_to("U_ADMIN2")), 1, "다른 Admin 에게는 담당 알림 DM")
        self.assertIn("*새 개선·의견이 접수되었습니다*", self.texts_to("U_ADMIN2")[0])

    def test_author_slack_user_id_preferred_over_email_lookup(self):
        self.dev.slack_user_id = "U_PREFERRED"
        self.dev.save()
        self.submit(self.dev)
        self.assertEqual(len(self.texts_to("U_PREFERRED")), 1)
        self.assertNotIn("dev1@example.com", self.lookups())
        self.assertEqual(self.texts_to("U_DEV"), [])

    def test_author_lookup_by_email_when_no_slack_id(self):
        self.submit(self.dev)
        self.assertIn("dev1@example.com", self.lookups())

    def test_author_not_found_skips_silently(self):
        del self.directory["dev1@example.com"]
        resp = self.submit(self.dev)
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(ContactItem.objects.count(), 1)
        self.assertEqual(self.texts_to("U_DEV"), [])
        self.assertEqual(len(self.texts_to("U_ADMIN1")), 1)   # 담당 알림은 그대로
        self.assertEqual(len(self.texts_to("U_ADMIN2")), 1)

    def test_author_not_found_logs_masked_email(self):
        del self.directory["dev1@example.com"]
        with self.assertLogs("apps.contact.slack", level="WARNING") as cm:
            self.submit(self.dev)
        joined = "\n".join(cm.output)
        self.assertNotIn("dev1@example.com", joined)
        self.assertNotIn(FAKE_BOT_TOKEN, joined)

    def test_no_admin_accounts_only_author_dm(self):
        User.objects.filter(role="qpe_admin").delete()
        self.submit(self.dev)
        self.assertEqual([p["channel"] for p in self.posts()], ["U_DEV"])

    def test_inactive_admin_gets_no_dm(self):
        self.admin2.is_active = False
        self.admin2.save()
        self.submit(self.dev)
        self.assertEqual(self.texts_to("U_ADMIN2"), [])
        self.assertNotIn("admin2@example.com", self.lookups(), "비활성 계정은 Slack 조회도 하지 않는다")
        self.assertEqual(sorted(p["channel"] for p in self.posts()), ["U_ADMIN1", "U_DEV"])

    def test_non_admin_users_never_get_handler_dm(self):
        """일반 사용자(tribe_dev/viewer/ops)는 담당 DM 을 받지 않는다 — 수신자는 작성자 + Admin 2명뿐."""
        self.directory.update({"viewer1@example.com": "U_VIEWER", "ops1@example.com": "U_OPS"})
        self.submit(self.dev)
        channels = sorted(p["channel"] for p in self.posts())
        self.assertEqual(channels, ["U_ADMIN1", "U_ADMIN2", "U_DEV"])
        for uid in ("U_OTHER", "U_VIEWER", "U_OPS"):
            self.assertEqual(self.texts_to(uid), [], uid)
        for email in ("other1@example.com", "viewer1@example.com", "ops1@example.com"):
            self.assertNotIn(email, self.lookups())

    def test_viewer_author_notifies_all_admins(self):
        self.directory["viewer1@example.com"] = "U_VIEWER"
        self.submit(self.viewer)
        self.assertEqual(sorted(p["channel"] for p in self.posts()), ["U_ADMIN1", "U_ADMIN2", "U_VIEWER"])

    def test_admin_slack_user_id_preferred_over_email_lookup(self):
        self.admin.slack_user_id = "U_ADMIN1_PREF"
        self.admin.save()
        self.submit(self.dev)
        self.assertEqual(len(self.texts_to("U_ADMIN1_PREF")), 1)
        self.assertEqual(self.texts_to("U_ADMIN1"), [], "slack_user_id 가 있으면 이메일 디렉터리 값은 쓰지 않는다")
        self.assertNotIn("admin1@example.com", self.lookups(), "slack_user_id 가 있으면 이메일 조회 없음")
        self.assertIn("admin2@example.com", self.lookups(), "slack_user_id 가 없는 Admin 은 이메일 조회")
        self.assertEqual(len(self.texts_to("U_ADMIN2")), 1)

    def test_admin_not_found_in_slack_others_still_notified(self):
        del self.directory["admin1@example.com"]
        resp = self.submit(self.dev)
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self.texts_to("U_ADMIN1"), [])
        self.assertEqual(len(self.texts_to("U_ADMIN2")), 1)
        self.assertEqual(len(self.texts_to("U_DEV")), 1)

    def test_admin_not_found_logs_masked_email(self):
        del self.directory["admin1@example.com"]
        with self.assertLogs("apps.contact.slack", level="WARNING") as cm:
            self.submit(self.dev)
        joined = "\n".join(cm.output)
        self.assertNotIn("admin1@example.com", joined)
        self.assertNotIn(FAKE_BOT_TOKEN, joined)

    def test_superuser_is_also_a_handler(self):
        root = make_user("root1", "viewer", is_superuser=True)
        self.directory["root1@example.com"] = "U_ROOT"
        self.submit(self.dev)
        self.assertEqual(len(self.texts_to("U_ROOT")), 1)
        self.assertEqual(len(self.posts()), 4)
        self.assertTrue(root.is_superuser)

    def test_admin_who_is_superuser_notified_once(self):
        make_user("root2", "qpe_admin", is_superuser=True)
        self.directory["root2@example.com"] = "U_ROOT2"
        self.submit(self.dev)
        self.assertEqual(len(self.texts_to("U_ROOT2")), 1, "Admin + superuser 중복 계정도 1건")

    def test_never_posts_to_channel_ids(self):
        """채널 게시는 없다 — 옛 환경변수가 남아 있어도 읽지 않고, post 대상은 전부 사용자 ID(U...) 다."""
        os.environ["CONTACT_SLACK_CHANNEL"] = "C_LEGACY"
        os.environ["CONTACT_SLACK_ADMIN_EMAILS"] = "ghost@example.com"
        item_resp = self.submit(self.dev)
        self.assertEqual(item_resp.status_code, 302)
        self.process(ContactItem.objects.get(), "done", "끝")
        self.post(u("comment", pk=ContactItem.objects.get().pk), {"body": "문의"}, user=self.dev)
        self.assertTrue(self.posts())
        for p in self.posts():
            self.assertTrue(p["channel"].startswith("U"), p["channel"])
            self.assertNotEqual(p["channel"], "C_LEGACY")
        self.assertNotIn("ghost@example.com", self.lookups())

    def test_escapes_user_supplied_text(self):
        self.dev.first_name = "<!channel> & Dev"
        self.dev.save()
        self.submit(self.dev, title="<!here> & <@U999> <https://evil.example|click>")
        self.assertTrue(self.posts())
        for p in self.posts():
            text = p["text"]
            self.assertNotIn("<!here>", text)
            self.assertNotIn("<@U999>", text)
            self.assertNotIn("<!channel>", text)
            self.assertNotIn("<https://evil.example|click>", text)
            self.assertIn("&lt;!here&gt; &amp; &lt;@U999&gt;", text)
        for target in ("U_ADMIN1", "U_ADMIN2"):
            self.assertIn("&lt;!channel&gt; &amp; Dev", self.one_text_to(target))

    def test_link_base_from_env(self):
        os.environ["CONTACT_LINK_BASE"] = "https://qg.example.org/portal/"
        self.submit(self.dev)
        item = ContactItem.objects.get()
        self.assertIn(f"<https://qg.example.org/portal/contact/{item.pk}/|", self.one_text_to("U_DEV"))
        for target in ("U_ADMIN1", "U_ADMIN2"):
            self.assertIn(f"https://qg.example.org/portal/contact/admin/{item.pk}/", self.one_text_to(target))

    def test_invalid_link_base_falls_back_to_default(self):
        for bad in ("", "http://insecure.example", "javascript:alert(1)", "https://a b", "https://x<y", "https://x>y",
                    "https://x|y", "qg.example.org", "ftp://x"):
            self.slack.reset_mock()
            ContactItem.objects.all().delete()
            os.environ["CONTACT_LINK_BASE"] = bad
            self.submit(self.dev)
            item = ContactItem.objects.get()
            text = self.one_text_to("U_DEV")
            self.assertIn(f"<https://qw.jkintra.net/qg/contact/{item.pk}/|", text, repr(bad))

    def test_links_use_only_configured_base_not_request_host(self):
        self.login(self.dev)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(u("create"), self.new_data(), HTTP_HOST="evil.example.com")
        for p in self.posts():
            self.assertNotIn("evil.example.com", p["text"])

    def test_failed_validation_sends_nothing(self):
        self.submit(self.dev, title="")
        self.submit(self.dev, category="")
        self.slack.assert_not_called()

    def test_failed_attachment_validation_sends_nothing(self):
        self.submit(self.dev, files=[upload("x.exe")])
        self.slack.assert_not_called()


class ContactSlackStatusTests(ContactSlackBase):

    def setUp(self):
        super().setUp()
        self.item = make_item(self.dev, title="상태 알림 글")

    def test_in_progress_dm_to_author_only(self):
        self.process(self.item, "in_progress")
        self.assertEqual([p["channel"] for p in self.posts()], ["U_DEV"])
        text = self.posts()[0]["text"]
        self.assertIn(f"*개선·의견 #{self.item.pk} 의 상태가 «처리 중» 으로 바뀌었습니다*", text)
        self.assertIn("상태 알림 글", text)
        self.assertIn(f"https://qw.jkintra.net/qg/contact/{self.item.pk}/", text)
        self.assertNotIn("*처리 답변*", text)

    def test_done_uses_completion_wording_and_quotes_comment(self):
        self.process(self.item, "done", "해결했습니다.\n배포 완료 <@U1> & 확인")
        posts = self.posts()
        self.assertEqual(len(posts), 1, "코멘트 DM 이 따로 가지 않고 한 번에 실린다")
        text = posts[0]["text"]
        self.assertEqual(posts[0]["channel"], "U_DEV")
        self.assertIn(f"*개선·의견 #{self.item.pk} 처리가 완료되었습니다* ✅", text)
        self.assertNotIn("상태가", text)
        self.assertIn("*처리 답변*", text)
        self.assertIn("> 해결했습니다.", text)
        self.assertIn("> 배포 완료 &lt;@U1&gt; &amp; 확인", text)
        self.assertNotIn("<@U1>", text)

    def test_done_without_comment_has_no_answer_section(self):
        self.process(self.item, "done")
        text = self.one_text_to("U_DEV")
        self.assertIn("✅", text)
        self.assertNotIn("*처리 답변*", text)

    def test_declined_includes_reason(self):
        self.process(self.item, "declined", "범위 밖 요청입니다")
        text = self.one_text_to("U_DEV")
        self.assertIn("«반려»", text)
        self.assertIn("> 범위 밖 요청입니다", text)
        self.assertEqual(len(self.posts()), 1)

    def test_back_to_received_notifies(self):
        ContactItem.objects.filter(pk=self.item.pk).update(status="in_progress")
        self.process(self.item, "received")
        self.assertIn("«접수»", self.one_text_to("U_DEV"))

    def test_each_status_change_notifies_once(self):
        self.process(self.item, "in_progress")
        self.process(self.item, "done", "끝")
        self.process(self.item, "in_progress", "다시 확인")
        self.assertEqual(len(self.posts()), 3)

    def test_same_status_save_without_comment_sends_nothing(self):
        ContactItem.objects.filter(pk=self.item.pk).update(status="in_progress")
        self.process(self.item, "in_progress")
        self.slack.assert_not_called()

    def test_rejected_declined_without_comment_sends_nothing(self):
        self.process(self.item, "declined", "")
        self.slack.assert_not_called()
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, "received")

    def test_invalid_status_sends_nothing(self):
        self.process(self.item, "bogus")
        self.slack.assert_not_called()

    def test_author_is_handler_no_dm(self):
        mine = make_item(self.admin, title="관리자 본인 글")
        self.process(mine, "in_progress", "내가 처리")
        self.assertEqual(self.texts_to("U_ADMIN1"), [])
        self.slack.assert_not_called()

    def test_only_that_items_author_is_notified(self):
        other_item = make_item(self.other, title="남의 글")
        self.process(self.item, "in_progress")
        self.assertEqual(self.texts_to("U_OTHER"), [])
        self.assertEqual(len(self.texts_to("U_DEV")), 1)
        self.assertNotIn("남의 글", self.posts()[0]["text"])
        self.assertTrue(other_item.pk != self.item.pk)

    def test_long_comment_truncated_to_2500_with_note(self):
        self.process(self.item, "done", "가" * 3000)
        text = self.one_text_to("U_DEV")
        self.assertIn("가" * 2500, text)
        self.assertNotIn("가" * 2501, text)
        self.assertIn("… 전체는 내 처리 현황에서 확인해 주세요", text)

    def test_comment_exactly_2500_not_truncated(self):
        self.process(self.item, "done", "나" * 2500)
        text = self.one_text_to("U_DEV")
        self.assertIn("나" * 2500, text)
        self.assertNotIn("… 전체는", text)

    def test_multiline_comment_each_line_quoted(self):
        self.process(self.item, "done", "첫째\n둘째\n\n넷째")
        text = self.one_text_to("U_DEV")
        for line in ("> 첫째", "> 둘째", "> 넷째"):
            self.assertIn(line, text)

    def test_author_not_in_slack_status_change_still_succeeds(self):
        del self.directory["dev1@example.com"]
        resp = self.process(self.item, "done", "ok")
        self.assertEqual(resp.status_code, 302)
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, "done")
        self.assertEqual(self.posts(), [])

    def test_status_change_never_posts_to_handlers(self):
        self.process(self.item, "done", "ok")
        self.assertEqual(self.texts_to("U_ADMIN1"), [])
        self.assertEqual(self.texts_to("U_ADMIN2"), [])

    def test_no_email_or_body_in_status_text(self):
        item = make_item(self.dev, title="T2", body="BODY-SECRET-QQQ")
        self.process(item, "in_progress")
        text = self.one_text_to("U_DEV")
        self.assertNotIn("BODY-SECRET-QQQ", text)
        self.assertNotIn("dev1@example.com", text)


class ContactSlackCommentTests(ContactSlackBase):

    def setUp(self):
        super().setUp()
        self.item = make_item(self.dev, title="코멘트 알림 글", status="in_progress")

    def test_handler_comment_dm_to_author(self):
        self.post(u("admin_comment", pk=self.item.pk), {"body": "확인 중입니다 <b>"}, user=self.admin)
        self.assertEqual([p["channel"] for p in self.posts()], ["U_DEV"])
        text = self.posts()[0]["text"]
        self.assertIn(f"#{self.item.pk}", text)
        self.assertIn("코멘트 알림 글", text)
        self.assertIn("> 확인 중입니다 &lt;b&gt;", text)
        self.assertIn(f"https://qw.jkintra.net/qg/contact/{self.item.pk}/", text)

    def test_handler_comment_via_user_route_also_dm_to_author(self):
        self.post(u("comment", pk=self.item.pk), {"body": "관리자 코멘트"}, user=self.admin)
        self.assertEqual([p["channel"] for p in self.posts()], ["U_DEV"])

    def test_handler_comment_via_process_same_status(self):
        self.process(self.item, "in_progress", "상태는 그대로, 코멘트만")
        self.assertEqual([p["channel"] for p in self.posts()], ["U_DEV"])
        self.assertIn("> 상태는 그대로, 코멘트만", self.posts()[0]["text"])
        self.assertNotIn("상태가", self.posts()[0]["text"])

    def test_author_comment_goes_to_handlers_not_author(self):
        self.post(u("comment", pk=self.item.pk), {"body": "추가로 궁금합니다 & 질문"}, user=self.dev)
        channels = sorted(p["channel"] for p in self.posts())
        self.assertEqual(channels, ["U_ADMIN1", "U_ADMIN2"])
        self.assertEqual(self.texts_to("U_DEV"), [])
        for target in ("U_ADMIN1", "U_ADMIN2"):
            text = self.one_text_to(target)
            self.assertIn(self.dev.first_name, text)
            self.assertIn("> 추가로 궁금합니다 &amp; 질문", text)
            self.assertIn(f"https://qw.jkintra.net/qg/contact/admin/{self.item.pk}/", text)
            self.assertNotIn("dev1@example.com", text)

    def test_author_comment_skips_inactive_admin_and_non_admins(self):
        self.admin2.is_active = False
        self.admin2.save()
        self.post(u("comment", pk=self.item.pk), {"body": "문의"}, user=self.dev)
        self.assertEqual([p["channel"] for p in self.posts()], ["U_ADMIN1"])

    def test_author_comment_with_no_admins_sends_nothing(self):
        User.objects.filter(role="qpe_admin").delete()
        self.post(u("comment", pk=self.item.pk), {"body": "문의"}, user=self.dev)
        self.assertEqual(self.posts(), [])

    def test_author_comment_admin_slack_user_id_preferred(self):
        self.admin.slack_user_id = "U_ADMIN1_PREF"
        self.admin.save()
        self.post(u("comment", pk=self.item.pk), {"body": "문의"}, user=self.dev)
        self.assertEqual(len(self.texts_to("U_ADMIN1_PREF")), 1)
        self.assertNotIn("admin1@example.com", self.lookups())
        self.assertEqual(len(self.texts_to("U_ADMIN2")), 1)

    def test_author_comment_admin_not_found_others_still_notified(self):
        del self.directory["admin2@example.com"]
        self.post(u("comment", pk=self.item.pk), {"body": "문의"}, user=self.dev)
        self.assertEqual([p["channel"] for p in self.posts()], ["U_ADMIN1"])

    def test_author_comment_in_any_status_notifies_handlers(self):
        ContactItem.objects.filter(pk=self.item.pk).update(status="done")
        self.post(u("comment", pk=self.item.pk), {"body": "완료 후 문의"}, user=self.dev)
        self.assertEqual(len(self.posts()), 2)

    def test_admin_commenting_on_own_item_skips_own_dm(self):
        mine = make_item(self.admin, title="내 글")
        self.post(u("comment", pk=mine.pk), {"body": "메모"}, user=self.admin)
        self.assertEqual(self.texts_to("U_ADMIN1"), [], "자기 글에 자기가 단 코멘트는 자기에게 DM 하지 않는다")
        self.assertEqual(len(self.texts_to("U_ADMIN2")), 1, "다른 Admin 에게는 DM")

    def test_rejected_comment_sends_nothing(self):
        self.post(u("comment", pk=self.item.pk), {"body": "   "}, user=self.dev)
        self.post(u("admin_comment", pk=self.item.pk), {"body": ""}, user=self.admin)
        self.post(u("comment", pk=self.item.pk), {"body": "x" * 100_001}, user=self.dev)
        self.slack.assert_not_called()

    def test_comment_by_non_owner_sends_nothing(self):
        self.post(u("comment", pk=self.item.pk), {"body": "침입"}, user=self.other)
        self.slack.assert_not_called()

    def test_comment_limit_rejection_sends_nothing(self):
        ContactComment.objects.bulk_create(
            [ContactComment(item=self.item, author=self.dev, kind="author", body="c") for _ in range(100)])
        self.post(u("comment", pk=self.item.pk), {"body": "101"}, user=self.dev)
        self.slack.assert_not_called()

    def test_edit_and_delete_do_not_notify(self):
        self.post(u("edit", pk=self.item.pk), self.new_data(title="바뀐 제목"), user=self.dev)
        self.assertEqual(ContactItem.objects.get(pk=self.item.pk).title, "바뀐 제목")
        self.post(u("delete", pk=self.item.pk), user=self.dev)  # in_progress 라 거절되지만 알림은 어차피 없다
        recv = make_item(self.dev, status="received")
        self.post(u("delete", pk=recv.pk), user=self.dev)
        self.post(u("admin_delete", pk=self.item.pk), user=self.admin)
        self.slack.assert_not_called()


class ContactSlackResilienceTests(ContactSlackBase):

    def test_slack_exception_does_not_break_create(self):
        self.slack.side_effect = RuntimeError("slack boom")
        resp = self.submit(self.dev)
        self.assertEqual(resp.status_code, 302)
        item = ContactItem.objects.get()
        self.assertEqual(item.history.count(), 1)

    def test_slack_exception_does_not_break_process_and_comment(self):
        item = make_item(self.dev)
        self.slack.side_effect = RuntimeError("slack boom")
        self.assertEqual(self.process(item, "done", "ok").status_code, 302)
        item.refresh_from_db()
        self.assertEqual(item.status, "done")
        self.assertEqual(self.post(u("comment", pk=item.pk), {"body": "c"}, user=self.dev).status_code, 302)
        self.assertEqual(self.post(u("admin_comment", pk=item.pk), {"body": "c"}, user=self.admin).status_code, 302)
        self.assertEqual(item.comments.count(), 3)

    def test_slack_api_error_responses_do_not_break_or_retry(self):
        item = make_item(self.dev)
        for err in ("channel_not_found", "user_not_found", "invalid_auth", "ratelimited"):
            self.slack.reset_mock()
            self.slack.side_effect = lambda m, p, err=err: (
                {"ok": True, "user": {"id": "U_X"}} if m == "users.lookupByEmail" else {"ok": False, "error": err})
            resp = self.process(item, "in_progress" if item.status != "in_progress" else "received")
            item.refresh_from_db()
            self.assertEqual(resp.status_code, 302, err)
            self.assertEqual(len(self.posts()), 1, f"{err}: 재시도·대체 전송 없이 1회로 끝")

    def test_thread_start_failure_does_not_break(self):
        class _Boom(_SyncThread):
            def start(self):
                raise RuntimeError("cannot start thread")
        fake = SimpleNamespace(Thread=_Boom, Lock=threading.Lock, current_thread=threading.current_thread)
        with mock.patch.object(contact_slack, "threading", fake):
            resp = self.submit(self.dev)
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(ContactItem.objects.count(), 1)
        self.assertEqual(contact_slack._inflight, 0, "시작 실패 후 inflight 카운터가 새지 않는다")

    def test_inflight_counter_returns_to_zero_even_on_exception(self):
        self.slack.side_effect = RuntimeError("boom")
        before = contact_slack._inflight
        self.submit(self.dev)
        self.assertEqual(contact_slack._inflight, before)

    def test_over_100_inflight_drops_new_notifications(self):
        with mock.patch.object(contact_slack, "_inflight", contact_slack.MAX_INFLIGHT):
            resp = self.submit(self.dev)
            self.assertEqual(resp.status_code, 302)
            self.slack.assert_not_called()
            self.assertEqual(contact_slack._inflight, contact_slack.MAX_INFLIGHT)
        self.assertEqual(ContactItem.objects.count(), 1)

    def test_nothing_sent_before_commit(self):
        """on_commit 이전(콜백 미실행)에는 아무 호출도 없다 — DB 커밋 후에만 보낸다."""
        self.login(self.dev)
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            self.client.post(u("create"), self.new_data())
        self.slack.assert_not_called()
        self.assertTrue(callbacks, "알림이 on_commit 에 등록돼야 한다")
        for cb in callbacks:
            cb()
        self.assertTrue(self.posts())

    def test_rolled_back_create_sends_nothing(self):
        """첨부 저장 중 실패해 접수가 롤백되면 알림도 나가지 않는다."""
        with mock.patch("apps.contact.views._attach_staged", side_effect=RuntimeError("disk full")):
            resp = self.submit(self.dev, files=[upload("ok.txt")])
        self.assertNotEqual(resp.status_code, 500)
        self.assertEqual(ContactItem.objects.count(), 0)
        self.slack.assert_not_called()
        self.assertEqual(self.uploaded_paths(), [])

    def test_each_email_looked_up_once_per_event(self):
        make_user("admin3", "qpe_admin", email="ADMIN1@example.com")  # 대소문자만 다른 같은 이메일
        self.submit(self.dev)
        lookups = self.lookups()
        self.assertEqual(len(lookups), len(set(lookups)), lookups)
        self.assertEqual(sorted(lookups), ["admin1@example.com", "admin2@example.com", "dev1@example.com"])


class ContactSlackRealThreadTests(ContactSlackBase):
    """동기 대역 없이 실제 daemon thread 경로 — flush() 로 기다린 뒤 호출을 확인한다."""

    def test_real_thread_sends_after_commit(self):
        with mock.patch.object(contact_slack, "threading", threading):
            self.login(self.dev)
            with self.captureOnCommitCallbacks(execute=True):
                resp = self.client.post(u("create"), self.new_data(title="REAL-THREAD"))
            contact_slack.flush(5)
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(len(self.posts()), 3)
        self.assertTrue(any("REAL-THREAD" in p["text"] for p in self.posts()))
        self.assertEqual(contact_slack._inflight, 0)


class ContactSlackApiTests(TestCase):
    """실제 `_slack_api`(HTTP 계층)를 urlopen mock 으로 검증 — 토큰 값이 로그/결과에 새지 않는다."""

    def setUp(self):
        env = mock.patch.dict(os.environ, {"SLACK_BOT_TOKEN": FAKE_BOT_TOKEN})
        env.start()
        self.addCleanup(env.stop)
        self.records = []

        class _H(logging.Handler):
            def emit(h, record):
                self.records.append(record.getMessage() + (" " + str(record.exc_info[1]) if record.exc_info else ""))

        self.handler = _H(level=logging.DEBUG)
        logging.getLogger().addHandler(self.handler)
        self.addCleanup(logging.getLogger().removeHandler, self.handler)

    def _resp(self, payload):
        cm = mock.MagicMock()
        cm.__enter__.return_value.read.return_value = json.dumps(payload).encode()
        return cm

    def test_no_token_makes_no_http_call(self):
        os.environ["SLACK_BOT_TOKEN"] = ""
        with mock.patch.object(contact_slack, "urlopen") as urlopen:
            res = _REAL_SLACK_API("chat.postMessage", {"channel": "C", "text": "t"})
        urlopen.assert_not_called()
        self.assertFalse(res["ok"])

    def test_post_message_is_json_with_bearer_and_timeout(self):
        with mock.patch.object(contact_slack, "urlopen", return_value=self._resp({"ok": True})) as urlopen:
            res = _REAL_SLACK_API("chat.postMessage", {"channel": "C1", "text": "hi"})
        self.assertTrue(res["ok"])
        req = urlopen.call_args.args[0]
        self.assertEqual(req.full_url, "https://slack.com/api/chat.postMessage")
        self.assertEqual(req.get_header("Authorization"), f"Bearer {FAKE_BOT_TOKEN}")
        self.assertEqual(json.loads(req.data), {"channel": "C1", "text": "hi"})
        self.assertEqual(urlopen.call_args.kwargs.get("timeout"), 5)

    def test_lookup_by_email_is_form_encoded(self):
        with mock.patch.object(contact_slack, "urlopen", return_value=self._resp({"ok": True, "user": {"id": "U1"}})) as urlopen:
            res = _REAL_SLACK_API("users.lookupByEmail", {"email": "a@b.c"})
        self.assertEqual(res["user"]["id"], "U1")
        req = urlopen.call_args.args[0]
        self.assertIn("application/x-www-form-urlencoded", req.get_header("Content-type"))
        self.assertIn(b"email=a%40b.c", req.data)

    def test_connection_error_retried_once_then_returns_not_ok_without_raising(self):
        with mock.patch.object(contact_slack, "urlopen", side_effect=URLError(f"unreachable {FAKE_BOT_TOKEN}")) as urlopen:
            res = _REAL_SLACK_API("chat.postMessage", {"channel": "C", "text": "t"})
        self.assertEqual(urlopen.call_count, 2)
        self.assertFalse(res["ok"])
        self.assertNotIn(FAKE_BOT_TOKEN, json.dumps(res))

    def test_5xx_retried_once(self):
        err = HTTPError("https://slack.com/api/x", 503, "unavailable", {}, None)
        with mock.patch.object(contact_slack, "urlopen", side_effect=[err, self._resp({"ok": True})]) as urlopen:
            res = _REAL_SLACK_API("chat.postMessage", {"channel": "C", "text": "t"})
        self.assertEqual(urlopen.call_count, 2)
        self.assertTrue(res["ok"])

    def test_429_waits_retry_after_capped_and_retries_once(self):
        err = HTTPError("https://slack.com/api/x", 429, "rate", {"Retry-After": "99"}, None)
        with mock.patch.object(contact_slack, "urlopen", side_effect=[err, self._resp({"ok": True})]) as urlopen, \
                mock.patch.object(contact_slack.time, "sleep") as sleep:
            res = _REAL_SLACK_API("chat.postMessage", {"channel": "C", "text": "t"})
        self.assertEqual(urlopen.call_count, 2)
        self.assertTrue(res["ok"])
        sleep.assert_called_once()
        self.assertLessEqual(sleep.call_args.args[0], 5)

    def test_4xx_not_retried(self):
        err = HTTPError("https://slack.com/api/x", 403, "forbidden", {}, None)
        with mock.patch.object(contact_slack, "urlopen", side_effect=err) as urlopen:
            res = _REAL_SLACK_API("chat.postMessage", {"channel": "C", "text": "t"})
        self.assertEqual(urlopen.call_count, 1)
        self.assertFalse(res["ok"])

    def test_token_never_in_logs_even_when_sending_fails_end_to_end(self):
        """접수 → 전송 실패(예외 메시지에 토큰이 들어 있어도) 전체 경로에서 로그에 토큰 값이 남지 않는다."""
        tmp = tempfile.mkdtemp(prefix="contact-test-")
        self.addCleanup(shutil.rmtree, tmp, True)
        fake_threading = SimpleNamespace(
            Thread=_SyncThread, Lock=threading.Lock, current_thread=threading.current_thread)
        dev = make_user("tok_dev", "tribe_dev")
        make_user("tok_admin", "qpe_admin")
        os.environ.update({"CONTACT_SLACK_NOTIFY": "true"})
        with override_settings(CONTACT_UPLOAD_DIR=Path(tmp)), \
                mock.patch.object(contact_slack, "threading", fake_threading), \
                mock.patch.object(contact_slack, "urlopen", side_effect=URLError(f"boom {FAKE_BOT_TOKEN}")):
            self.client.force_login(dev)
            with self.captureOnCommitCallbacks(execute=True):
                resp = self.client.post(u("create"), {"category": "other", "title": "t", "body": "b"})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(ContactItem.objects.count(), 1)
        self.assertTrue(self.records, "경고 로그가 남아야 한다")
        for rec in self.records:
            self.assertNotIn(FAKE_BOT_TOKEN, rec)


# ----------------------------------------------------------------------------------------------
# 8. 화면 렌더
# ----------------------------------------------------------------------------------------------
class ContactRenderTests(ContactTestBase):

    def test_index_form_fields_and_texts(self):
        self.login(self.dev)
        resp = self.client.get(u("index"))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode()
        self.assertIn("multipart/form-data", html)
        self.assertIn(u("create"), html)
        for field in ('name="category"', 'name="title"', 'name="body"', 'name="files"'):
            self.assertIn(field, html)
        self.assertIn("분류를 선택하세요", html)
        self.assertIn("Slack 에 등록된 이메일", html)
        self.assertIn("csrfmiddlewaretoken", html)
        for label in CATEGORY_LABELS.values():
            self.assertIn(label, html)
        # 작성자는 입력란 없이 읽기 전용 표시
        self.assertNotIn('name="author"', html)
        self.assertIn(self.dev.email, html)
        # 분류 기본 선택은 빈 값(필수)
        self.assertNotRegex(html, r'<option[^>]*value="other"[^>]*selected')

    def test_index_has_tabs_to_board(self):
        self.login(self.dev)
        self.assertIn(u("board"), self.client.get(u("index")).content.decode())

    def test_index_escapes_user_input_in_list(self):
        make_item(self.dev, title="<script>alert('x')</script>")
        self.login(self.dev)
        html = self.client.get(u("index")).content.decode()
        self.assertNotIn("<script>alert('x')</script>", html)
        self.assertIn("&lt;script&gt;", html)

    def test_detail_renders_for_author_with_everything(self):
        item = make_item(self.dev, title="DET-TITLE", body="첫 줄\n둘째 줄 <b>bold</b>", status="in_progress", category="notify")
        item.edited_at = timezone.now()
        item.save()
        att = self.add_attachment(item, "det-file.txt")
        ContactComment.objects.create(item=item, author=self.admin, kind="handler", body="DET-HANDLER-NOTE")
        ContactComment.objects.create(item=item, author=self.dev, kind="author", body="DET-AUTHOR-NOTE")
        ContactHistory.objects.create(item=item, actor=self.dev, from_status="", to_status="received")
        ContactHistory.objects.create(item=item, actor=self.admin, from_status="received", to_status="in_progress")
        self.login(self.dev)
        resp = self.client.get(u("detail", pk=item.pk))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode()
        for needle in ("DET-TITLE", "첫 줄", "det-file.txt", "DET-HANDLER-NOTE", "DET-AUTHOR-NOTE",
                       "처리 중", "담당자·Slack 알림", 'class="ct-edited"', "[처리 담당]", "[작성자]"):
            self.assertIn(needle, html)
        self.assertIn(u("attachment", pk=item.pk, aid=att.pk), html)
        self.assertNotIn("<b>bold</b>", html)
        self.assertIn("&lt;b&gt;bold&lt;/b&gt;", html)
        self.assertIn(u("comment", pk=item.pk), html)
        self.assertIn(u("edit", pk=item.pk), html)

    def test_detail_not_edited_badge_absent_for_unedited(self):
        item = make_item(self.dev)
        self.login(self.dev)
        self.assertNotContains(self.client.get(u("detail", pk=item.pk)), 'class="ct-edited"')
        item.edited_at = timezone.now()
        item.save()
        self.assertContains(self.client.get(u("detail", pk=item.pk)), 'class="ct-edited"')

    def test_detail_delete_enabled_only_when_received(self):
        recv = make_item(self.dev, status="received", title="DEL-RECV")
        prog = make_item(self.dev, status="in_progress", title="DEL-PROG")
        self.login(self.dev)
        html_r = self.client.get(u("detail", pk=recv.pk)).content.decode()
        html_p = self.client.get(u("detail", pk=prog.pk)).content.decode()
        disabled_trash = r'<button[^>]*\bdisabled\b[^>]*>\s*<i class="fas fa-trash">'
        self.assertIn(u("delete", pk=recv.pk), html_r)
        self.assertNotRegex(html_r, disabled_trash)
        self.assertRegex(html_p, disabled_trash)

    def test_status_labels_on_detail(self):
        self.login(self.dev)
        for status, label in STATUS_LABELS.items():
            item = make_item(self.dev, status=status, title=f"LBL-{status}")
            self.assertContains(self.client.get(u("detail", pk=item.pk)), label)

    def test_admin_list_and_detail_render_with_tabs(self):
        item = make_item(self.dev, title="ADM-RENDER")
        self.login(self.admin)
        resp = self.client.get(u("admin_list"))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode()
        self.assertIn(u("admin_list"), html)
        self.assertIn("ADM-RENDER", html)
        self.assertIn("admin-tabs", html)
        resp = self.client.get(u("admin_detail", pk=item.pk))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode()
        self.assertIn("admin-tabs", html)
        self.assertIn(u("admin_process", pk=item.pk), html)
        self.assertIn(u("admin_comment", pk=item.pk), html)
        self.assertIn(u("admin_delete", pk=item.pk), html)
        for label in STATUS_LABELS.values():
            self.assertIn(label, html)

    def test_admin_tab_present_on_other_admin_pages(self):
        self.login(self.admin)
        resp = self.client.get(reverse("accounts:user_list"))
        self.assertEqual(resp.status_code, 200)
        self.assertIn(u("admin_list"), resp.content.decode())
        self.assertIn("Contact", resp.content.decode())

    def test_admin_tab_unhandled_badge(self):
        self.login(self.admin)
        html0 = self.client.get(u("admin_list")).content.decode()
        make_item(self.dev, status="received")
        make_item(self.dev, status="in_progress")
        make_item(self.dev, status="done")
        html2 = self.client.get(u("admin_list")).content.decode()
        self.assertNotEqual(html0, html2)
        # 탭 줄의 배지 숫자 2 (정확한 마크업은 템플릿 구현에 따름 — Contact 탭 링크 근처에 2 가 있어야 한다)
        tab = re.search(r'<a[^>]*href="%s"[^>]*>(.*?)</a>' % re.escape(u("admin_list")), html2, re.S)
        self.assertIsNotNone(tab)
        self.assertIn("2", tab.group(1))
        tab0 = re.search(r'<a[^>]*href="%s"[^>]*>(.*?)</a>' % re.escape(u("admin_list")), html0, re.S)
        self.assertIsNotNone(tab0)
        self.assertNotRegex(tab0.group(1), r"\d")

    def test_sidebar_contact_menu_for_every_role(self):
        for role in ("viewer", "tribe_dev", "tribe_lead", "approver", "qpe_ops", "qpe_admin"):
            user = make_user(f"sb_{role}", role)
            self.login(user)
            resp = self.client.get("/")
            self.assertEqual(resp.status_code, 200, role)
            self.assertIn(f'href="{u("index")}"', resp.content.decode(), role)
            self.assertIn("Contact", resp.content.decode(), role)

    def test_sidebar_menu_not_hidden_by_portal_settings(self):
        from apps.accounts.models import PortalSettings
        ps = PortalSettings.get_solo()
        ps.show_quality_gate = False
        ps.save()
        self.login(self.viewer)
        self.assertIn(f'href="{u("index")}"', self.client.get("/").content.decode())

    def test_non_admin_pages_do_not_expose_admin_links(self):
        self.login(self.dev)
        html = self.client.get(u("index")).content.decode()
        self.assertNotIn(u("admin_list"), html)


# ----------------------------------------------------------------------------------------------
# 9. 마이그레이션
# ----------------------------------------------------------------------------------------------
class ContactMigrationTests(TestCase):

    def test_no_pending_model_changes(self):
        """모델 변경이 마이그레이션에 모두 반영됐는지(전체 앱 — ActivityLog choices 등 연쇄 변경 포함)."""
        call_command("makemigrations", check=True, dry_run=True, verbosity=0)

    def test_contact_initial_migration_exists(self):
        from django.db.migrations.loader import MigrationLoader
        loader = MigrationLoader(None, ignore_no_migrations=True)
        self.assertIn(("contact", "0001_initial"), loader.disk_migrations)



class ContactReviewFixTests(ContactTestBase):
    """코드 리뷰 반영 회귀 — 이력 라벨 · 커밋 뒤 파일 삭제 · 동시 처리 경합 · 페이지 링크 · 계정 삭제."""

    def test_history_labels_render_on_detail_pages(self):
        item = make_item(self.dev)
        ContactHistory.objects.create(item=item, actor=self.dev, from_status="", to_status="received")
        ContactHistory.objects.create(item=item, actor=self.admin, from_status="received", to_status="done")
        self.login(self.dev)
        body = self.client.get(u("detail", pk=item.pk)).content.decode()
        self.assertIn("접수 &rarr; <strong>처리 완료</strong>", body)
        self.assertIn("<strong>접수</strong> (접수)", body)
        self.login(self.admin)
        body = self.client.get(u("admin_detail", pk=item.pk)).content.decode()
        self.assertIn("접수 &rarr; <strong>처리 완료</strong>", body)

    def test_attachment_file_survives_rollback(self):
        """행 삭제가 롤백되면 파일은 남아야 한다(파일 삭제는 커밋 뒤)."""
        from django.db import transaction
        item = make_item(self.dev)
        att = self.add_attachment(item)
        path, att_pk = att.file.path, att.pk          # delete() 후엔 att.pk 가 None 이 된다
        try:
            with transaction.atomic():
                att.delete()
                raise RuntimeError("rollback")
        except RuntimeError:
            pass
        self.assertTrue(ContactAttachment.objects.filter(pk=att_pk).exists())
        self.assertTrue(os.path.exists(path))

    def test_edit_does_not_clobber_concurrent_status_change(self):
        item = make_item(self.dev)
        self.login(self.dev)
        real = __import__("apps.contact.views", fromlist=["x"])._stage_attachments

        def admin_processes_meanwhile(*a, **k):
            ContactItem.objects.filter(pk=item.pk).update(
                status="done", handled_by=self.admin, handled_at=timezone.now())
            return real(*a, **k)

        with mock.patch("apps.contact.views._stage_attachments", side_effect=admin_processes_meanwhile):
            resp = self.client.post(u("edit", pk=item.pk), self.new_data(title="수정한 제목"))
        self.assertEqual(resp.status_code, 302)
        item.refresh_from_db()
        self.assertEqual(item.title, "수정한 제목")
        self.assertEqual(item.status, "done")                 # 옛 값(received)으로 덮어쓰지 않는다
        self.assertEqual(item.handled_by_id, self.admin.pk)
        self.assertIsNotNone(item.handled_at)

    def test_edit_of_concurrently_deleted_item_does_not_resurrect_it(self):
        item = make_item(self.dev)
        self.login(self.dev)
        real = __import__("apps.contact.views", fromlist=["x"])._stage_attachments

        def deleted_meanwhile(*a, **k):
            ContactItem.objects.filter(pk=item.pk).delete()
            return real(*a, **k)

        with mock.patch("apps.contact.views._stage_attachments", side_effect=deleted_meanwhile):
            resp = self.client.post(u("edit", pk=item.pk), self.new_data(title="되살아나면 안 됨"))
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(ContactItem.objects.filter(pk=item.pk).exists())

    def test_author_delete_rechecks_status_at_delete_time(self):
        item = make_item(self.dev)                    # 조회 시점엔 received
        self.login(self.dev)
        stale = ContactItem.objects.get(pk=item.pk)
        ContactItem.objects.filter(pk=item.pk).update(status="in_progress")   # 그 사이 처리 시작
        with mock.patch("apps.contact.views._visible_item", return_value=stale):
            resp = self.client.post(u("delete", pk=item.pk))
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(ContactItem.objects.filter(pk=item.pk).exists())

    def test_failed_create_rerender_pagination_links_point_to_index(self):
        make_items(self.dev, 51)
        self.login(self.dev)
        resp = self.client.post(u("create"), self.new_data(category=""))   # 검증 실패 → index 재렌더
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'href="/contact/?page=2"')
        self.assertNotContains(resp, 'href="/contact/new/?page=')

    def test_deleting_account_with_contact_history_is_refused_not_500(self):
        make_item(self.dev)
        self.login(self.admin)
        resp = self.client.post(reverse("accounts:user_delete", kwargs={"pk": self.dev.pk}), follow=True)
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(User.objects.filter(pk=self.dev.pk).exists())
        self.assertContains(resp, "Contact(개선·의견) 이력이 있어 삭제할 수 없습니다")
