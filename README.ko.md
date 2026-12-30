# Chat2Print

[English](README.md) · [日本語](README.ja.md)

**Claude**나 **ChatGPT**에게 만들고 싶은 물건을 말하고, 채팅 안에서 3D로 확인한 뒤, 내 Bambu Lab 프린터로 바로 출력합니다.

<p>
<img src="docs/viewer.png" height="420" alt="채팅 안에서 3D로 보는 슬라이싱 결과">
<img src="docs/settings-ko.png" height="420" alt="프린터 두 대가 등록된 설정 화면">
</p>

## 할 수 있는 것
- 휴대폰이나 PC의 **채팅에서 만들고 바로 출력**합니다. AI가 OpenSCAD로 모델을 만들고, 내 PC의 Bambu Studio가 슬라이싱합니다.
- **출력 전에 속까지 확인**합니다. 슬라이싱 결과를 층별로 3D로 봅니다.
- **가진 파일도 출력**합니다. STL, 3MF, OBJ (한 색, 100MB까지).
- AMS에 끼운 스풀에 맞춰 **최대 4색**으로 출력합니다.
- 채팅에서 **실시간 카메라, 사진, 상태 확인, 출력 중지**를 합니다.
- 설정 방법도 **채팅에서 AI에게 물어보면** 됩니다.
- 화면은 한국어, 영어, 일본어로 나옵니다.

## 준비물
- 늘 켜 두는 윈도우 10 또는 11 PC (프린터와 같은 네트워크)
- AMS, 0.4mm 노즐, PLA나 PETG를 쓰는 Bambu Lab 프린터

  | 프린터 | 상태 |
  |---|---|
  | **P1S, A2L** | 실제 프린터로 확인함 |
  | **X1C, P1P, A1, A1 mini** | 시험 중: 슬라이싱만 확인했고 실제 출력은 해보지 않았습니다. X1C는 카메라가 아직 안 됩니다. |

  시험 중인 기종을 갖고 계시면 작은 물건으로 곁에서 지켜보며 해보시고 [결과를 알려주세요](https://github.com/boutiquer-lab/Chat2Print/issues). 접속 코드, 시리얼 번호, `data` 폴더는 절대 올리지 마세요.
- PETG는 새로 추가한 기능으로 Bambu Studio의 일반 PETG 설정을 씁니다. 아직 실제 출력으로 시험하지 않았으니 작은 물건부터 해보세요.
- [Bambu Studio](https://bambulab.com/en/download/studio)와 [Tailscale](https://tailscale.com/download) (Tailscale은 로그인까지)
- 사용자 지정 커넥터(MCP)를 쓸 수 있는 Claude 또는 ChatGPT 요금제

## 설치
1. 프린터의 네트워크 설정에서 **LAN Only**를 켠 다음 **개발자 모드**를 켭니다. 출력 중이 아닐 때 하세요.
2. 이 프로젝트를 내려받아(**Code → Download ZIP**) `C:\Chat2Print`에 풀고 **install.bat**을 실행합니다. 다운로드, 바탕 화면, 문서 폴더는 서비스가 읽을 수 없어서 안 됩니다. 처음에는 약 200MB를 내려받습니다.
3. 시계 근처에 생긴 아이콘을 누르고, **프린터 추가**에 프린터 화면에 나온 IP 주소와 접속 코드를 넣습니다.
4. 설정 화면의 주소를 복사해 Claude나 ChatGPT에 사용자 지정 커넥터로 추가합니다. 인증은 OAuth입니다. 승인 화면이 나오면 설정 화면의 6자리 코드를 넣습니다.
5. 채팅에서 "프린터 상태 알려줘"라고 해보세요.

업데이트하려면 새 버전을 같은 폴더에 덮어쓰고 install.bat을 다시 실행합니다. 제거하려면 uninstall.bat을 실행합니다.

## 쓰기 전에 알아두세요
- **개발자 모드를 켜면 그 프린터에서 Bambu 클라우드와 Bambu Handy 앱을 쓸 수 없습니다.** 같은 네트워크에서 접속 코드를 아는 사람은 프린터를 조종할 수 있습니다.
- Tailscale Funnel을 통해 **PC에 공개 주소가 생깁니다.** 6자리 코드로 승인한 AI 앱만 쓸 수 있고, 설정 화면은 그 PC에서만 열립니다.
- **연결된 AI는 출력을 시작하고 멈출 수 있습니다.** 먼저 승인과 빈 베드를 확인하도록 되어 있지만, 프로그램이 모든 것을 볼 수는 없습니다. 화재에 늘 주의하세요.
- 접속 코드와 로그인 정보는 내 PC의 `data` 폴더에만 있습니다. 이 폴더는 절대 공유하지 마세요.
- ntfy.sh 휴대폰 알림은 직접 켜기 전에는 꺼져 있습니다.

취미로 만든 프로젝트이며 **어떤 보증도 하지 않습니다.** Bambu Lab, Anthropic, OpenAI, Tailscale과 관련이 없고 이들의 승인을 받은 것도 아닙니다. 제품 이름은 각 소유자의 것입니다.

## 후원
Chat2Print는 무료입니다. 커피 한 잔 값을 보탤 수 있는 방법을 이곳에 추가할 예정입니다.

## 라이선스
[GNU AGPL v3](LICENSE). 고쳐서 배포하거나 서비스로 제공하면 그 소스도 공개해야 합니다. 개발자용 안내는 [영어 문서](README.md#for-developers)에 있습니다.

---
[Claude Code](https://claude.com/claude-code)의 도움을 받아 만들고, 실제 P1S와 A2L로 시험했습니다.
