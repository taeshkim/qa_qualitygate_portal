"""첨부 행이 지워질 때(첨부 단독 삭제·글 삭제 cascade) 저장된 파일도 함께 지운다."""

import logging

from django.db import transaction
from django.db.models.signals import post_delete
from django.dispatch import receiver

from .models import ContactAttachment

logger = logging.getLogger(__name__)


@receiver(post_delete, sender=ContactAttachment)
def delete_attachment_file(sender, instance, **kwargs):
    """행 삭제가 **커밋된 뒤에** 파일을 지운다 — 트랜잭션이 롤백되면 행은 되살아나므로 파일도 남아야 한다."""
    if not (instance.file and instance.file.name):
        return
    storage, name, pk = instance.file.storage, instance.file.name, instance.pk

    def _delete():
        try:
            storage.delete(name)
        except Exception:  # 파일 삭제 실패가 DB 삭제를 막지 않는다
            logger.warning("contact attachment file delete failed id=%s", pk, exc_info=True)

    transaction.on_commit(_delete)
