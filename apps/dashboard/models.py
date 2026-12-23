"""Dashboard 모델 — Weekly AI 분석 코멘트.

``WeeklyAiComment`` 는 Weekly 지표 주차(목~수)가 마감된 뒤 ``claude`` CLI 가 만든 «주요 코멘트» 를 보관한다
(생성 로직은 ``apps/dashboard/weekly_ai.py``). 행은 작게 유지한다 — 본문 ≤ 6000자, 프롬프트·다이제스트 원문·
토큰은 저장하지 않는다(``error`` 는 300자 이내 요약만).
"""

from django.db import models


class WeeklyAiComment(models.Model):
    KIND_API = "api"
    KIND_UI = "ui"
    KIND_CHOICES = [(KIND_API, "API"), (KIND_UI, "UI")]

    class Status(models.TextChoices):
        RUNNING = "running", "생성 중"
        OK = "ok", "완료"
        FAILED = "failed", "실패"

    kind = models.CharField(max_length=8, choices=KIND_CHOICES)
    week_start = models.DateField(help_text="주차 시작 목요일 (로컬 날짜)")
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.RUNNING)
    body = models.TextField(blank=True, default="", help_text="AI 코멘트 본문 (≤ 6000자)")
    model = models.CharField(max_length=100, blank=True, default="")
    effort = models.CharField(max_length=16, blank=True, default="")
    attempts = models.PositiveIntegerField(default=0)
    error = models.CharField(max_length=300, blank=True, default="")
    digest_bytes = models.PositiveIntegerField(default=0)
    started_at = models.DateTimeField()
    generated_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "dashboard_weekly_ai_comment"
        constraints = [
            models.UniqueConstraint(fields=["kind", "week_start"], name="uniq_weekly_ai_kind_week"),
        ]
        ordering = ["-week_start", "kind"]

    def __str__(self) -> str:
        return f"WeeklyAiComment({self.kind} {self.week_start} {self.status})"
