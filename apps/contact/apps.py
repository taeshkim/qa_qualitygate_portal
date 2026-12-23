from django.apps import AppConfig


class ContactConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.contact"
    verbose_name = "Contact (개선·의견 접수)"

    def ready(self):
        from . import signals  # noqa: F401  (첨부 행 삭제 시 파일 삭제)
