"""설정 화면과 상태바에 나오는 모든 한국어 문구에 영어, 일본어 번역이 있는지 확인한다."""
import ast
import re
import unittest

import support  # noqa: F401

from config import ROOT
from languages import TABLE, tr

HANGUL = re.compile("[가-힣]")
INTERNAL = ("만 연결할 수", "등록 요청", "허용되지 않", "이 서버의", "승인 대기", "이미 쓴", "연결이 해제", "첨부파일 주소", "https 주소", "file_id", "없는 파일입니다", "아직 파일이", "압축된 크기",
            "ntfy 실패", "업로드가", "프린터가 사용 중", "프린터에 오류", "용 파일이", "파일의 색", "노즐 크기", "번 슬롯은", "외부 스풀", "노즐에 들어", "TPU 는 AMS", "번 슬롯이", "필라멘트를 넣거나", "출력이 시작되지", "일시정지할 수", "일시정지가 확인", "멈춰 있는 출력이", "다시 시작이 확인")  # 채팅에서만 쓰인다


def python_texts(name, errors_only=False):
    """docstring 을 뺀 한국어 문자열. errors_only 면 설정 화면으로 전달되는 오류 문구만 본다. f-string 의 값 자리는 1 로 채운다."""
    tree, parts = ast.parse((ROOT / name).read_text(encoding="utf-8")), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            parts.update(id(v) for v in node.values)
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            parts.add(id(node.value))
    roots = [n for n in ast.walk(tree) if isinstance(n, ast.Raise) or isinstance(n, ast.Assign) and "error" in ast.unparse(n.targets[0])] if errors_only else [tree]
    for node in (n for root in roots for n in ast.walk(root)):
        if isinstance(node, ast.JoinedStr):
            yield "".join(v.value if isinstance(v, ast.Constant) else "1" for v in node.values)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in parts:
            yield node.value


class LanguagesTest(unittest.TestCase):
    def check(self, texts, where):
        texts = [t for t in texts if HANGUL.search(t) and "<" not in t and not any(word in t for word in INTERNAL)]
        self.assertTrue(texts, where)
        for text in texts:
            for language in ("en", "ja"):
                self.assertIsNone(HANGUL.search(tr(text, language)), f"{where}: {language} 번역 없음: {text}")

    def test_everything_is_translated(self):
        for name in ("tray.py", "monitor.py", "settings_app.py", "printer.py", "live.py", "machines.py", "flatten_presets.py", "toolpath.py", "installer.py", "auth.py", "importer.py"):
            self.check(python_texts(name, errors_only=name == "printer.py"), name)  # printer.py 에는 명령 창 문구도 있다
        for name in ("settings.html", "viewer.html", "live.html"):
            page = (ROOT / name).read_text(encoding="utf-8")
            body, script = page[page.index("<body>"):].split("<script>")
            script = re.sub(r"^\s*//.*$|/\* .*? \*/|\s// .*$", "", script, flags=re.M)
            self.check([t.strip() for t in re.findall(r">([^<>]+)<", body)] + re.findall(r'"([^"]*)"', body), name + " 본문")
            plain = re.sub(r"\$\{(?:[^{}`]|`[^`]*`)*\}", "1", script)
            self.check(re.findall(r'"([^"\n]*)"', plain) + re.findall(r"`([^`\n]*)`", plain), name + " 스크립트")

    def test_server_pages(self):
        import auth
        import importer
        for language, word in (("en", "Connect Claude"), ("ja", "Claude を接続")):
            text = "연결하면 이 AI 가 프린터 상태와 카메라를 보고, 출력을 시작하고 멈출 수 있습니다."
            page = auth.page("Claude 연결", text, auth.FORM.replace("MESSAGE", ""), language=language).body.decode()
            self.assertIn(word, page)
            for body in (page, importer.show(language=language).body.decode(), importer.show("링크가 끝났습니다. 채팅에서 새 링크를 달라고 하세요.", 410, language).body.decode()):
                self.assertIsNone(HANGUL.search(body), body[-600:])

    def test_rules(self):
        for source, translated in TABLE.items():
            self.assertEqual(len(translated), 2, source)
            for text in translated:
                self.assertEqual(text.count("{}"), source.count("{}"), source)
        self.assertEqual(tr("연결하지 못했습니다: 프린터가 상태를 보내지 않습니다", "en"), "Could not connect: The printer is not sending its status")
        self.assertEqual(tr("P1S 출력 완료", "ja"), "P1S 印刷完了")
        self.assertEqual((tr("P1S 출력 완료", "ko"), tr("unknown", "en")), ("P1S 출력 완료", "unknown"))


if __name__ == "__main__":
    unittest.main()
