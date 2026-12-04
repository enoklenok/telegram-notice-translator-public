# Telegram Notice Translator

> Telegram에 올라오는 한국어 공지를 감지해 영어로 번역하고, 원문에 답글로 전송하는 Python 자동화 서비스입니다.

`Python` · `Telegram Bot API` · `Gemini API` · `SQLite` · `Ubuntu` · `systemd`

## 01. Project Overview

한국어 공지를 해외 구성원에게 전달할 때 매번 번역하고 복사해야 하는 반복 업무를 줄이기 위해 개발했습니다. 기존 공지 발송 방식은 변경하지 않고 별도 Worker가 지정된 메시지를 수신하여 번역합니다. Ubuntu 서버에서 운영하며 실제 메시지 형식과 번역 오류에 대응해 왔습니다.

이 포트폴리오 스냅샷의 설정과 시연 예시는 가상 데이터입니다.

**운영 성과 (2026년 12월 4일 기준)** · 누적 번역·전송 완료 **413건**, 11월 최초 처리 기록분 중 완료 **260건**, 공개 후보 오프라인 회귀 테스트 **287개 통과**.

운영 DB를 읽기 전용으로 집계하고 원본 메시지 단위로 중복을 제거했습니다. 별도 테스트 DB는 제외했으며, 운영 DB에서 구분할 수 없는 테스트 메시지는 포함됐을 수 있습니다. 월별 건수는 실제 전송 완료 시점 대신 원본 메시지의 최초 처리 기록월 기준입니다.

## 02. Demo

가상 공지 예시 (실제 실행 결과가 아닌 예상 출력):

| 한국어 원문 | 영어 Reply 예시 |
|---|---|
| 프로젝트 정기 회의 안내<br>12월 15일 오후 2시, 온라인 회의실에서 진행합니다.<br>자료: https://example.org/meeting | Project Meeting Notice<br>The meeting will be held online at 2:00 PM on December 15.<br>Materials: https://example.org/meeting |

<!-- 실제 검수 후 docs/demo.webp 또는 docs/demo.mp4 등의 가상 데이터 시연 자료를 추가합니다. -->

시연 자료는 일반 공지, 하이퍼링크, 구조화된 표, 긴 번역문 분할 사례를 별도의 테스트 그룹에서 촬영할 예정입니다.

## 03. Key Features

| 기능 | 구현 범위 |
|---|---|
| 자동 번역 | 한국어 → 영어, 원문 Reply, 별도 명령어 없음 |
| 수신 제한 | Group/Supergroup, Topic, 실제 Bot ID 또는 허용된 사용자 ID 검증 |
| 사용자 경로 | 별도 그룹, 복수 Topic 및 Topic별 추가 사용자 설정 |
| 입력 | 일반 텍스트, 사진·영상·문서 Caption, 일반 Poll/Quiz 질문·선택지 |
| 보호 요소 | URL, text_link, 멘션, 전화번호, 명령어, 해시태그, Spoiler 등 지원 요소 |
| Rich Message | 제목, 문단, 인용, 목록, 표·병합 셀, 갤러리 Caption, Footer, Details, 일부 버튼 |
| 표 번역 | 구간 ID 기반 JSON 일괄 번역, 셀별 검증, Python 재조립 |
| 긴 메시지 | 최대 4,096 UTF-16 단위 기준 분할, 링크 경계 및 지원 Entity 보호 |
| 운영 | SQLite 중복 방지, 제한적 재시도, 사용자 경로의 암호화 Outbox |

굵게·기울임 등 일반 시각 서식은 텍스트로 정규화합니다. 모든 Telegram UI를 재현하지 않습니다. Poll은 번역된 텍스트 Reply로 제공하며 투표 자체를 새로 생성하거나 정답을 추론하지 않습니다. 표는 좌표가 포함된 읽을 수 있는 텍스트 형태로 전송합니다.

표 JSON 경로는 오프라인 회귀 테스트로 검증한 구현입니다. 복잡한 실제 API 입력·출력에 대한 검증은 지속적으로 필요합니다.

## 04. System Architecture

```mermaid
flowchart TD
    A[Telegram Bot API / Long Polling] --> B[Chat · Topic · 실제 발신자 검증]
    B -->|허용| C[Text / Caption / Poll / Rich Message 정규화]
    B -->|거부| X[처리 제외]
    C --> D[경로별 SQLite claim · 중복 및 Rate Limit 검사]
    D --> E[URL · Entity 등 보호 요소 처리]
    E --> F{표 포함 여부}
    F -->|일반| G[Gemini 텍스트 번역 또는 Poll JSON]
    F -->|표| H[구간 ID 기반 Gemini JSON 번역]
    G --> I[복원 · 검증 · UTF-16 분할]
    H --> I
    I --> J{경로}
    I -->|검증 실패| Z[실패 상태 및 메타데이터 로그]
    J -->|기본 공지 / DEV| K[원문 Reply]
    J -->|지정 사용자| L[별도 SQLite / Fernet 암호화 Outbox]
    L --> M[제한 경로에서 Reply · 전송 재시도]
    K --> N[처리 상태 갱신]
    M --> N
```

- `app.py`: 수신 필터, 메시지 정규화, Gemini 호출, 복원, 상태 관리, 전송 및 시작 검증
- `rich_message.py`: Rich Block/RichText 추출, 표 구간 분리, JSON 응답 검증 및 재조립
- `secondary_outbox.py`: 지정 사용자 경로의 암호화된 전송 대기열 및 재시도·에스컬레이션 (레거시 그룹 간 배포는 비활성화)
- `dev/`: 합성 데이터 기반 회귀 테스트와 독립 DEV 실행 도구
- `deploy/`: systemd 서비스 및 환경 검증 스크립트

## 05. Tech Stack

| 영역 | 기술 |
|---|---|
| Runtime | Python 3.12에서 테스트 |
| Telegram | python-telegram-bot 22.8, Long Polling |
| AI | Gemini REST API (`gemini-3.5-flash-lite` 코드 기준) |
| Storage | SQLite |
| Security | cryptography / Fernet, 접근 허용 목록, 민감값을 제외한 로그 |
| Network | httpx, Python urllib |
| Infrastructure | Ubuntu, systemd |
| Testing | unittest, unittest.mock; 선택적 MTProto 테스트에는 Telethon |

## 06. Engineering Decisions

### 메시지 구조와 번역 대상 분리

링크의 실제 주소, 멘션 등 번역하면 안 되는 요소를 보호 marker로 치환한 뒤 번역 결과에서 복원합니다. 복원 전후의 개수와 순서 등을 확인하고, 안전하게 복원할 수 없는 경우 전송을 중단합니다. 일반 URL과 하이퍼링크의 표시 문구를 구분하고 Telegram의 UTF-16 offset을 고려합니다.

### 복합 표는 Python이 구조를 관리

복잡한 공지를 통째로 번역할 때 표 셀 경계 marker가 누락되거나 순서가 달라지는 문제가 있었습니다. 표가 있는 메시지만 구간 ID 기반 JSON 응답으로 처리하고 Python이 원래 순서 및 병합 관계를 복원하도록 변경했습니다. 누락·중복·추가 ID, 빈 응답, 셀별 숫자·보호 요소를 검증합니다. 구조가 일치해도 번역 의미의 정확성을 완전히 보장하지는 않습니다.

### SQLite 기반 중복 방지와 전송 상태

원본 Chat ID와 메시지 ID의 복합 키로 처리권을 선점합니다. 처리 상태를 기록해 재시작 후 중복 번역을 줄입니다. 기본 공지 경로에서 전송 성공 여부가 불확실하면 `uncertain` 상태로 기록하고 무조건 다시 보내지 않습니다.

### 지정 사용자 경로의 Outbox

사용자 번역 경로는 분리된 SQLite와 Fernet 암호화 Outbox를 사용합니다. 전송에 실패한 항목은 상태에 따라 재시도하며, 성공한 항목의 암호화 payload는 제거합니다. 모호한 타임아웃 후 재전송에서 중복 가능성이 있으므로 정확히 한 번 전송을 보장하지 않습니다. 장기 미해결 항목은 에스컬레이션되고 암호화 payload가 자동 삭제되는 것은 아닙니다.

### 운영 환경과 테스트 환경 분리

운영과 DEV는 별도 그룹 및 원장을 사용합니다. 허용된 발신자만 처리하며 운영 API를 호출하지 않는 회귀 테스트로 예외 상황을 재현합니다. 운영에서는 본문이나 토큰 대신 상태, 오류 단계, 메시지 ID 등으로 장애를 추적합니다.

## 07. Getting Started

### 설치

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m pip check
```

### 설정

실제 운영 Bot이 아닌 테스트 Bot과 별도 Forum 그룹을 준비합니다. 기본 경로는 지정 Source Bot의 메시지만 처리하므로 Bot-to-Bot 수신 설정과 실제 수신 권한을 확인해야 합니다. 일반 사용자 시연은 별도 사용자 경로 또는 DEV Forward 경로를 이용합니다. 숫자 ID는 예시 그대로 실행하지 말고 테스트 환경의 값으로 바꿉니다.

```bash
umask 077
mkdir -p private
printf '%s\n' '{"header_1":"Notice","mark_1":"Important","mark_2":"Reminder"}' > private/emoji_labels.json
chmod 600 private/emoji_labels.json
cp .env.example .env
chmod 600 .env
```

`.env`를 로컬에서 편집합니다. `TELEGRAM_BOT_TOKEN`, `GEMINI_API_KEY`, `TARGET_CHAT_ID`, `TARGET_THREAD_ID`, `TARGET_BOT_ID`, `PRIVATE_LABELS_FILE=private/emoji_labels.json`을 설정합니다. 현재 기본 경로는 실제 Forum Topic ID가 필요합니다. 사용자 경로를 사용하려면 `ENABLE_USER_TRANSLATION_ROUTE=1`, 별도 `USER_TRANSLATION_CHAT_ID`, `USER_TRANSLATION_THREAD_ID` 또는 `USER_TRANSLATION_THREAD_IDS`, `USER_TRANSLATION_SENDER_ID`, 안정적인 `USER_TRANSLATION_OUTBOX_KEY`를 설정합니다. 두 그룹은 달라야 합니다. 추가 사용자는 `USER_TRANSLATION_ADDITIONAL_SENDERS=7121:900000002`과 같은 Topic:User 형식입니다(가상 값).

실제 키는 로컬 파일 안에서만 관리합니다. 새 Outbox 키는 다음 명령으로 로컬에서 생성할 수 있으며, 기존 DB의 키를 임의 교체하면 안 됩니다.

```bash
python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'
```

출력한 키는 화면 공유·로그·Git에 노출하지 마세요. 앱은 `.env`를 자동 로드하지 않습니다. 본인이 작성한 신뢰할 수 있는 쉘 호환 `.env`만 다음과 같이 읽습니다.

```bash
set -a
source ./.env
set +a
python app.py
```

동일 Bot Token으로 Poller를 두 개 이상 실행하지 않습니다. 로컬 실행도 실제 Telegram/Gemini API를 호출할 수 있으며, 대기 중인 적격 메시지를 처리할 수 있습니다.

## 08. Testing

아래 명령은 Python 3.12.15 격리 환경에서 검증한 테스트 의존성 조합을 재현합니다. 저장소 루트에서 실행하며, 테스트에는 Bot Token이나 Gemini API Key가 필요하지 않습니다.

```bash
python3.12 -m venv .venv-review
source .venv-review/bin/activate
python -m pip install 'pip==26.2.2'
python -m pip install -r requirements.txt -r dev/requirements-probe.txt \
  'anyio==4.16.0' 'certifi==2026.11.20' 'cffi==2.1.1' \
  'h11==0.16.0' 'httpcore==1.0.9' 'idna==3.21' 'pyaes==1.6.1' \
  'pyasn1==0.6.5' 'pycparser==3.12' 'rsa==4.9.1' 'typing_extensions==4.16.0'
env -u TELEGRAM_BOT_TOKEN -u GEMINI_API_KEY PYTHONDONTWRITEBYTECODE=1 PTB_TIMEDELTA=1 \
  python -m unittest discover -s dev -p 'test_*.py' -v
python -m pip check
bash -n deploy/preflight.sh
```

직접 의존성은 python-telegram-bot 22.8, httpx 0.28.1, cryptography 50.0.2, 선택적 probe용 Telethon 1.45.0입니다. 선택적 probe 의존성은 오프라인 전체 회귀를 위한 테스트 환경에 설치합니다.

회귀 테스트는 필터링, 일반 입력, 표 JSON 응답, marker 검증, UTF-16 분할, 사용자 권한, 중복 방지, Outbox 복구, 실패 로그 등을 합성 입력 및 모의 API로 점검합니다. 실제 Telegram 권한과 Gemini Schema 수락·번역 품질은 별도의 통합 검증 대상입니다.

## 09. Deployment

Ubuntu 서버에 전용 서비스 계정(`demo-translator` 예시)과 venv를 만들고 `/opt/demo-translator`에 코드 및 가상 설정을 배치합니다. 코드와 venv는 서비스 계정이 읽을 수 있게, `data/`는 서비스 계정만 쓰도록 설정합니다. 운영 환경파일은 `/etc/demo-translator.env`에 root 소유 0600, private label 파일은 서비스 계정이 읽을 수 있는 0600으로 관리합니다. `deploy/notice-worker.service`를 `/etc/systemd/system/demo-translator.service`에 설치합니다. 서버마다 실제 값은 따로 설정해야 합니다.

```bash
sudo systemctl daemon-reload
sudo bash /opt/demo-translator/deploy/preflight.sh
sudo systemctl enable --now demo-translator
sudo systemctl status demo-translator --no-pager
sudo journalctl -u demo-translator -n 30 --no-pager
```

Preflight가 실패하면 시작하지 않습니다. 오류를 수정하고 필요할 때 `sudo systemctl reset-failed demo-translator` 후 시작합니다. 소스 교체 전 백업 및 롤백 경로를 준비합니다. 기존 운영 서버에 테스트 설정을 적용하지 않습니다.

## 10. Security & Limitations

- Bot Token, API Key, 실제 ID, DB, 로그, private label, Raw Update는 저장소에 포함하지 않습니다. 외부 공개 전 소스와 Git 이력을 별도로 검사합니다.
- 기본 메시지 원장은 ID와 상태 및 처리 시각을 저장하고 원문·번역문을 저장하지 않습니다. 사용자 Outbox에는 전송에 필요한 번역문/Entity가 암호화되어 대기할 수 있습니다. 키를 잃으면 복구할 수 없습니다.
- 번역할 문구는 외부 Gemini API로 전송됩니다. 고객·사용자 동의, 서비스 약관 및 데이터 처리 조건을 확인해야 하며 완전 무보관을 보장하지 않습니다.
- 지정 Topic 기반, 한국어→영어 전용입니다. 자동 다국어 감지, 양방향 배포, 일반 그룹의 Topic 없는 경로는 기본 지원하지 않습니다.
- 일반 GIF/Animation Caption, Audio·Voice 등 미지원 메시지, OCR, 미디어 내부 번역, 임의 Rich Block 및 복합 Entity는 처리하지 않거나 제한적으로 처리합니다. Rich 내부 미디어 Caption 지원과 일반 미디어 메시지는 서로 다릅니다.
- 수정/삭제 이벤트 자동 동기화, 영구적인 메시지 수집, 모든 오류의 자동 복구를 보장하지 않습니다. 60초당 30개 적격 원본 메시지 제한을 초과하면 대기열이 아닌 제외 처리가 될 수 있습니다.
- 기본 공지 경로의 모호한 전송 결과는 중복 방지를 우선하며, 사용자 Outbox는 재시도 과정에서 중복될 수 있습니다. Telegram과 SQLite 사이의 원자적 커밋은 불가능하므로 무손실·exactly-once·무중단을 보장하지 않습니다.
