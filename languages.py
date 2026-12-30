"""한국어 문구를 윈도우 언어(한국어, 일본어, 그 밖에는 영어)로 바꾼다. 문구는 languages.json 에 있다.

코드는 한국어 문구를 그대로 쓰고 화면에 내보낼 때만 바꾼다. {} 자리의 값도 다시 번역한다.
화면 안의 스크립트는 translate.js 의 tr() 로 같은 규칙을 쓴다.
"""
import ctypes
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TABLE = json.loads((ROOT / "languages.json").read_text(encoding="utf-8"))
CODES = ("ko", "en", "ja")
PATTERNS = [(re.compile("(.*?)".join(map(re.escape, text.split("{}"))), re.S), text) for text in TABLE if "{}" in text]


def system_language():
    """로그인한 사용자의 윈도우 표시 언어."""
    return {0x12: "ko", 0x11: "ja"}.get(ctypes.windll.kernel32.GetUserDefaultUILanguage() & 0x3FF, "en")


def tr(text, language):
    if language == "ko" or not text:
        return text
    column = CODES.index(language) - 1
    if text in TABLE:
        return TABLE[text][column]
    for pattern, source in PATTERNS:
        found = pattern.fullmatch(text)
        if found:
            values = iter(found.groups())
            return re.sub(r"\{\}", lambda _: tr(next(values), language), TABLE[source][column])
    return text


def wanted(request):
    """보는 사람의 휴대폰이나 브라우저 언어. 알 수 없으면 한국어."""
    first = (request.headers.get("accept-language") or "ko")[:2].lower()
    return first if first in CODES else "en"


def with_translations(path):
    """화면 파일의 /*TRANSLATE*/ 자리에 번역표와 tr() 을 넣는다."""
    script = (ROOT / "translate.js").read_text(encoding="utf-8")
    table = json.dumps(TABLE, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    return path.read_text(encoding="utf-8").replace("/*TRANSLATE*/", script.replace("/*TABLE*/{}", table))


def translate_html(page, language):
    """서버가 만드는 간단한 화면: 태그 사이의 글과 따옴표 안의 글을 바꾼다."""
    page = re.sub(r">([^<>]*[가-힣][^<>]*)<", lambda m: f">{tr(m[1], language)}<", page)
    return re.sub(r'"([^"<>\n]*[가-힣][^"<>\n]*)"', lambda m: json.dumps(tr(m[1], language), ensure_ascii=False), page)
