# Telegram Notice Translator

텔레그램에 한국어 공지를 올리면, 번역 봇이 같은 토픽에서 원문에 영어로 답글을 답니다. 공지를 게시하는 방식은 그대로이고, 번역과 복사에 들던 수작업을 줄일 수 있습니다.

**2026년 12월 4일 기준 번역·전송 완료 413건** · **11월 최초 처리 기록분 중 완료 260건** · **오프라인 회귀 테스트 287개 통과**

운영 DB를 읽기 전용으로 집계해 원본 메시지 단위로 중복을 제거했습니다. 별도 테스트 DB는 제외했으며, 운영 DB에서 구분할 수 없는 테스트 메시지는 포함됐을 수 있습니다. 월별 건수는 실제 전송 시점 대신 원본의 최초 처리 기록월을 기준으로 합니다.

## 사용 예시

가상의 한국어 공지와 예상 답글입니다.

| 원문 | 영어 답글 |
| --- | --- |
| 프로젝트 회의는 12월 15일 오후 2시에 온라인으로 열립니다.<br>자료: https://example.org/meeting | The project meeting will be held online at 2:00 PM on December 15.<br>Materials: https://example.org/meeting |

[시연 가이드](docs/DEMO_GUIDE.md) · [긴 공지 샘플](docs/demo_long_notice.txt)

## 지원 범위

- 지정된 그룹·토픽의 공지 봇 메시지를 처리합니다. 별도 사용자 경로에서는 토픽별 발신 허용 목록을 설정할 수 있습니다.
- 일반 텍스트, 사진·영상·문서 캡션, Poll·Quiz의 질문과 선택지, 지원되는 Rich Message 블록을 번역합니다. Poll은 텍스트 답글로 표시합니다.
- URL, 하이퍼링크 대상, 전화번호, 멘션처럼 보존해야 할 요소를 번역 전후로 확인합니다. 긴 답글은 Telegram의 UTF-16 기준으로 나눕니다.
- 표가 포함된 공지는 Gemini에 본문과 셀을 JSON으로 한 번에 보냅니다. Python이 순서와 병합 관계를 복원하고, 셀별 숫자와 링크가 유지됐는지 검사합니다. 검증에 실패하면 불완전한 답글의 전송을 차단합니다.

Rich Message는 제목·목록·인용·표·갤러리 캡션 등 지원되는 내용을 일반 답글로 풀어 씁니다. 일반 GIF·애니메이션 캡션, 음성 번역, OCR, 모든 Rich Message 형식의 재현은 지원 범위 밖입니다.

## 로컬에서 실행하기

별도 테스트 봇과 Forum 그룹을 준비하세요. 기본 경로는 지정된 발신 봇의 공지를 수신할 수 있어야 합니다. 아래 명령은 처음 설정하는 경우를 기준으로 합니다.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
umask 077
mkdir -p private
printf '%s\n' '{"header_1":"Notice","mark_1":"Important","mark_2":"Reminder"}' > private/emoji_labels.json
cp .env.example .env
chmod 600 .env private/emoji_labels.json
```

`.env`에 테스트용 `TELEGRAM_BOT_TOKEN`, `GEMINI_API_KEY`, `TARGET_CHAT_ID`, `TARGET_THREAD_ID`, `TARGET_BOT_ID`를 입력하고 `PRIVATE_LABELS_FILE=private/emoji_labels.json`을 지정합니다. 앱이 파일을 자동으로 읽지 않으므로, 직접 작성한 셸 호환 환경 파일을 불러온 뒤 실행합니다.

```bash
set -a
source ./.env
set +a
python app.py
```

실행하면 Telegram과 Gemini에 실제로 연결됩니다. 같은 봇 토큰으로 polling 프로세스는 하나만 실행하세요. 사용자 번역과 Forward 테스트의 설정은 [.env.example](.env.example)에 있습니다. 사용자 경로의 Outbox에는 재시작 후에도 같은 Fernet 키를 사용해야 합니다.

## 오프라인 테스트

테스트는 봇 토큰이나 API 키 없이 실행할 수 있습니다. 아래는 Python 3.12.15에서 287개 테스트를 통과한 환경을 재현하는 명령입니다. `dev/requirements-probe.txt`는 선택적 MTProto 도구의 테스트에만 필요합니다.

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
```

실제 Telegram 수신 권한과 Gemini 응답 품질은 사용하는 환경에서 따로 확인해야 합니다.

## 코드와 운영

| 파일 | 역할 |
| --- | --- |
| [app.py](app.py) | 수신 필터, Gemini 호출, 검증, 답글과 처리 상태 관리 |
| [rich_message.py](rich_message.py) | Rich Message에서 텍스트 추출, 표 구간 분리와 재조립 |
| [secondary_outbox.py](secondary_outbox.py) | 사용자 경로의 암호화 전송 대기열과 재시도 |
| [deploy/](deploy/) | Ubuntu용 systemd 서비스 예제와 시작 전 점검 스크립트 |

SQLite는 원본 메시지 ID와 처리 상태를 기록해 중복 처리를 막습니다. 사용자 경로의 Outbox는 전송 대기 중인 번역문을 암호화해 보관합니다. Telegram 전송 결과가 불확실한 경우 사용자 경로의 재시도로 중복 답글이 생길 수 있습니다. 번역할 문구는 Gemini에 전송되며, 저장소의 설정과 시연 자료에는 가상 데이터만 사용합니다.

systemd 예제의 설치 경로는 `/opt/demo-translator`, 환경 파일은 `/etc/demo-translator.env`입니다. 전용 계정에 필요한 읽기 권한과 `data/` 쓰기 권한을 부여한 뒤, 서비스를 시작하기 전에 [deploy/preflight.sh](deploy/preflight.sh)로 점검합니다.
