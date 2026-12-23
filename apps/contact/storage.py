"""Contact 첨부 저장소 — 저장 위치를 **요청 시점에** settings.CONTACT_UPLOAD_DIR 에서 읽는다.

모듈 import/모델 정의 시점에 경로를 고정하지 않아 테스트가 ``override_settings(CONTACT_UPLOAD_DIR=...)`` 로
임시 폴더를 지정할 수 있다. 업로드 폴더는 웹으로 직접 서빙하지 않는다(다운로드는 권한 검사하는 뷰만).
"""

import os

from django.conf import settings
from django.core.files.storage import FileSystemStorage
from django.utils.deconstruct import deconstructible


@deconstructible
class ContactStorage(FileSystemStorage):
    @property
    def base_location(self):
        return str(settings.CONTACT_UPLOAD_DIR)

    @property
    def location(self):
        return os.path.abspath(self.base_location)

    @property
    def base_url(self):
        return None
