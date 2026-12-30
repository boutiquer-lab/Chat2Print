#!/bin/sh
# 서로 독립된 시험을 동시에 돌린다. 프린터에는 아무것도 보내지 않는다.
# 사용법: sh tests/run_tests.sh [python 경로]    필요한 것: Bambu Studio, tools/ 의 OpenSCAD (install.bat 이 받는다)
cd "$(dirname "$0")"; export PYTHONIOENCODING=utf-8 L=$(mktemp -d) PY="${1:-../runtime/python/python.exe}"
"$PY" -c "import support; support.presets()" || exit 1
("$PY" -m unittest test_printer test_monitor test_login test_toolpath test_languages test_arrange > "$L/fast" 2>&1; echo "fast: $(grep -E '^(OK|FAILED)' "$L/fast")") &
grep -oE 'def test_\w+' test_mcp.py | cut -c5- | xargs -P 4 -I{} sh -c '"$PY" -m unittest test_mcp.McpTest.{} > "$L/{}" 2>&1; echo "{}: $(grep -E "^(OK|FAILED)" "$L/{}")"'
wait
if grep -LE '^OK' "$L"/* | grep -q .; then grep -hE -B12 '^\w*(Error|Exception)\b' $(grep -LE '^OK' "$L"/*); exit 1; fi
