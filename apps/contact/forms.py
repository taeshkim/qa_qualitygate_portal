"""Contact 입력 검증 헬퍼 — 서버에서 전부 검증한다(클라이언트 검사는 편의일 뿐)."""

import posixpath
import re
import unicodedata

from .models import TEXT_MAX, TITLE_MAX, ContactItem

MAX_FILES = 5
MAX_FILE_BYTES = 10 * 1024 * 1024  # 10 MiB
MAX_FILE_MB = 10
MAX_SHOWN_REJECTS = 5

BLOCKED_EXTENSIONS = frozenset({
    "exe", "bat", "cmd", "com", "scr", "msi", "dll", "jar", "js", "vbs", "ps1", "sh", "app", "apk",
    "dmg", "iso", "lnk", "vbe", "jse", "wsf", "wsh", "msp", "hta", "cpl", "reg", "pif",
})

_IMAGE_MIME = {
    "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
    "gif": "image/gif", "webp": "image/webp", "bmp": "image/bmp",
}

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")


def normalize_newlines(text: str) -> str:
    """CRLF/CR → LF. multipart 로 오면 브라우저가 CRLF 로 바꾸므로 길이 판정이 같도록 먼저 맞춘다."""
    return (text or "").replace("\r\n", "\n").replace("\r", "\n")


def _visible(text: str) -> bool:
    """공백·보이지 않는 글자(zero-width 등 서식 문자)만이 아니면 True."""
    return any(not (ch.isspace() or unicodedata.category(ch) in ("Cf", "Cc", "Zs", "Zl", "Zp")) for ch in text)


def clean_long_text(raw: str, label: str):
    """내용/코멘트 검증 → (정리된 글, 오류 문구). 앞뒤 공백 제거, 1~100,000자(코드포인트)."""
    text = normalize_newlines(raw).strip()
    if "\x00" in text or _SURROGATE_RE.search(text):
        return text, f"{label}에 사용할 수 없는 문자가 들어 있습니다."
    if not text or not _visible(text):
        return text, f"{label}을(를) 입력해 주세요."
    if len(text) > TEXT_MAX:
        return text, f"{label}은(는) {TEXT_MAX:,}자까지 입력할 수 있습니다. (현재 {len(text):,}자)"
    return text, ""


def clean_item_fields(category: str, title: str, body: str):
    """접수·수정 공통 필드 검증 → (cleaned dict, 오류 문구). 오류가 없으면 문구는 ""."""
    category = (category or "").strip()
    title = _CONTROL_RE.sub(" ", normalize_newlines(title)).strip()
    cleaned = {"category": category, "title": title, "body": normalize_newlines(body)}
    if category not in ContactItem.Category.values:
        return cleaned, "분류를 선택해 주세요."
    if not title or not _visible(title):
        return cleaned, "제목을 입력해 주세요."
    if _SURROGATE_RE.search(title):
        return cleaned, "제목에 사용할 수 없는 문자가 들어 있습니다."
    if len(title) > TITLE_MAX:
        return cleaned, f"제목은 {TITLE_MAX}자까지 입력할 수 있습니다. (현재 {len(title)}자)"
    text, err = clean_long_text(body, "내용")
    cleaned["body"] = text
    return cleaned, err


def clean_original_name(name: str) -> str:
    """업로드 파일의 표시용 이름 — 경로 구분자·제어문자 제거, 255자 제한(확장자는 보존)."""
    name = (name or "").replace("\\", "/")
    name = posixpath.basename(name)
    name = _CONTROL_RE.sub("", name).strip().strip(".")
    if not name:
        name = "file"
    if len(name) > 255:
        stem, dot, ext = name.rpartition(".")
        if dot and 0 < len(ext) <= 20:
            name = stem[: 255 - len(ext) - 1] + "." + ext
        else:
            name = name[:255]
    return name


def file_ext(name: str) -> str:
    base = posixpath.basename((name or "").replace("\\", "/")).rstrip(". ")
    return base.rpartition(".")[2].lower() if "." in base else ""


def image_mime(name: str):
    """이미지 확장자면 MIME, 아니면 None."""
    return _IMAGE_MIME.get(file_ext(name))


def validate_files(files, existing_count: int = 0):
    """첨부 검증 → 오류 문구("" = 통과). 거부된 파일은 전부(최대 5건 + 건수) 파일명과 함께 알린다."""
    files = list(files or [])
    problems = []
    for f in files:
        shown = clean_original_name(getattr(f, "name", ""))
        ext = file_ext(shown)
        if ext in BLOCKED_EXTENSIONS:
            problems.append(f"{shown}: 보안상 올릴 수 없는 파일 형식입니다.")
        elif f.size > MAX_FILE_BYTES:
            problems.append(f"{shown}: 파일당 {MAX_FILE_MB}MB 까지 올릴 수 있습니다.")
        elif f.size <= 0:
            problems.append(f"{shown}: 빈 파일은 올릴 수 없습니다.")
    msgs = []
    if existing_count + len(files) > MAX_FILES:
        msgs.append(f"첨부는 글당 {MAX_FILES}개까지 올릴 수 있습니다. (기존 {existing_count}개 + 새 파일 {len(files)}개)")
    if problems:
        msgs.extend(problems[:MAX_SHOWN_REJECTS])
        if len(problems) > MAX_SHOWN_REJECTS:
            msgs.append(f"그 밖에 {len(problems) - MAX_SHOWN_REJECTS}개 파일도 올릴 수 없습니다.")
    return " ".join(msgs)
