"""Contact(개선·의견 접수) 도메인 모델 — 접수 글 / 코멘트 / 상태 이력 / 첨부."""

import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone

from .storage import ContactStorage

TEXT_MAX = 100_000
TITLE_MAX = 200
AUTHOR_COMMENT_LIMIT = 100
HANDLER_COMMENT_LIMIT = 200


def display_name(user) -> str:
    """화면·Slack 에 쓰는 이름 — 풀네임이 비면 username."""
    if user is None:
        return ""
    return (user.get_full_name() or "").strip() or user.username


class ContactItem(models.Model):
    class Category(models.TextChoices):
        DASHBOARD = "dashboard", "Dashboard"
        API_TEST = "api_test", "API Test Automation"
        UI_TEST = "ui_test", "UI Test Automation"
        RELIABILITY = "reliability", "Reliability Test"
        QUALITY_GATE = "quality_gate", "Quality Gate"
        NOTIFY = "notify", "담당자·Slack 알림"
        ACCOUNT = "account", "계정 관련 이슈"
        OTHER = "other", "그 외"

    class Status(models.TextChoices):
        RECEIVED = "received", "접수"
        IN_PROGRESS = "in_progress", "처리 중"
        DONE = "done", "처리 완료"
        DECLINED = "declined", "반려"

    category = models.CharField(max_length=20, choices=Category.choices)
    title = models.CharField(max_length=TITLE_MAX)
    body = models.TextField()
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.RECEIVED)
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="contact_items")
    handled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+")
    handled_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    # 작성자가 내용을 실제로 고친 마지막 시각 — 있으면 «수정됨».
    edited_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "contact_item"
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["author", "-created_at"]),
            models.Index(fields=["status", "-created_at"]),
        ]

    def __str__(self):
        return f"#{self.pk} {self.title[:40]}"

    @property
    def is_edited(self) -> bool:
        return self.edited_at is not None

    @property
    def status_badge(self) -> str:
        """`.status-badge` 변형 클래스 접미 — 접수 na / 처리 중 running / 처리 완료 pass / 반려 warning."""
        return {
            self.Status.RECEIVED: "na",
            self.Status.IN_PROGRESS: "running",
            self.Status.DONE: "pass",
            self.Status.DECLINED: "warning",
        }.get(self.status, "na")

    @property
    def author_name(self) -> str:
        return display_name(self.author)


class ContactComment(models.Model):
    class Kind(models.TextChoices):
        HANDLER = "handler", "처리 담당"
        AUTHOR = "author", "작성자"

    item = models.ForeignKey(ContactItem, on_delete=models.CASCADE, related_name="comments")
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="contact_comments")
    # 쓴 순간의 역할 — 서버가 결정(글 작성자 본인이면 author, 아니면 handler).
    kind = models.CharField(max_length=10, choices=Kind.choices)
    body = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "contact_comment"
        ordering = ["created_at", "id"]
        indexes = [models.Index(fields=["item", "created_at"])]

    def __str__(self):
        return f"#{self.item_id} {self.kind} comment {self.pk}"

    @property
    def author_name(self) -> str:
        return display_name(self.author)

    @property
    def is_handler(self) -> bool:
        return self.kind == self.Kind.HANDLER


class ContactHistory(models.Model):
    """상태 변경 한 줄. 접수 시 from_status="" → received 한 줄도 남긴다."""

    item = models.ForeignKey(ContactItem, on_delete=models.CASCADE, related_name="history")
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+")
    from_status = models.CharField(max_length=20, blank=True, default="")
    to_status = models.CharField(max_length=20, choices=ContactItem.Status.choices)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "contact_history"
        ordering = ["created_at", "id"]

    def __str__(self):
        return f"#{self.item_id} {self.from_status or '-'} -> {self.to_status}"

    @property
    def from_status_display(self) -> str:
        return dict(ContactItem.Status.choices).get(self.from_status, "")

    @property
    def to_status_display(self) -> str:
        return dict(ContactItem.Status.choices).get(self.to_status, self.to_status)

    @property
    def actor_name(self) -> str:
        return display_name(self.actor)


def attachment_upload_to(instance, filename):
    """저장 이름은 서버가 uuid 로 새로 짓는다(원본 이름은 original_name 에만)."""
    return f"{timezone.now():%Y%m}/{uuid.uuid4().hex}"


class ContactAttachment(models.Model):
    item = models.ForeignKey(ContactItem, on_delete=models.CASCADE, related_name="attachments")
    file = models.FileField(upload_to=attachment_upload_to, storage=ContactStorage(), max_length=255)
    original_name = models.CharField(max_length=255)
    size = models.PositiveBigIntegerField(default=0)
    content_type = models.CharField(max_length=100, blank=True, default="")
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "contact_attachment"
        ordering = ["created_at", "id"]

    def __str__(self):
        return self.original_name

    @property
    def is_image(self) -> bool:
        from .forms import image_mime

        return image_mime(self.original_name) is not None
