# 월별 기록 시연 데이터

현재 시연 히스토리는 **실제 분석 결과가 아닌 예시 데이터**다.
9·10·11월 점수는 각각 62·68·74점이며 같은 `target-reference.png`를 사용한다.
사진 3장과 목표 이미지는 로컬에만 복사하고, 12월 사진은 포함하지 않는다.
`is_demo=true`, `score_source=DEMO` 및 예시 고지를 저장한다.
기존 Sapiens·VLM·점수 계산·운동 추천 로직을 실행하거나 수정하지 않는다.

## 만들어진 DB

- 작업 폴더 안 `tmp/monthly-demo-file/history.sqlite3`: 오프라인 SQLite DB
- 같은 폴더의 `photos/`: 사진 파일 (DB는 상대 경로로 연결)
- `verification.json`: DB 재조회·사진 존재·무결성 확인 결과
- `seed-postgres.sql`: 빈 전용 PostgreSQL DB용 INSERT 자료. 미적용 상태이며 사진 Storage 업로드는 별도다.

이 SQLite DB는 실제 Supabase 서버가 아니다. 기존 FastAPI의 Supabase 저장소와 모바일 앱에는
아직 연결하지 않았다. 브라우저 미리보기는 전용 읽기 서버를 통해 이 DB의 사진·점수·월별 예시 총평을 읽는다.
SQLite에는 운영 인증·루틴·분석 잡을 넣지 않는다.

브라우저 서버: `python -m scripts.serve_monthly_demo` → `http://127.0.0.1:9188`.
앱 작업 폴더에서 `npm run preview:progress`로 Expo 미리보기를 먼저 export한다.
localhost에만 바인딩하고 DB는 읽기 전용으로 연다.
`verification.json`의 `app_connected=false`는 실제 모바일 앱의 연결이 남아 있다는 뜻이다.

## 재생성 / 확인

저장소 루트에서 실행한다. 사진 경로는 이 작업공간 구성 기준이다.

```powershell
python -m scripts.seed_monthly_demo --assets-dir ../../output/demo-photos --export-dir tmp/monthly-demo-file
python -m scripts.create_demo_sqlite --fixture-dir tmp/monthly-demo-file
```

동일 데이터로 재실행하면 중복 INSERT하지 않는다. 다른 데이터로 기존 DB를 덮어쓰지 않는다.
사용자 요청으로 예시 총평을 수정할 때만 `--update-examples`를 추가한다. 기존 DEMO 기록의
계정·사진·점수가 동일한지 확인한 뒤 분석 JSON의 예시 문구를 갱신한다.
사진·DB·환경 파일은 `tmp/` 안에 있으므로 Git에서 제외된다.

## Supabase로 옮길 때

전용 로컬 Supabase가 정상 실행된 후, 기존 Flyway 스키마를 적용하고
`refit_demo_environment(name)` 테이블에 `refit-monthly-demo` 표시를 준비한다.
`SUPABASE_URL=http://127.0.0.1:56321`과 해당 로컬 서비스 키를 사용한다.
`python -m scripts.seed_monthly_demo --assets-dir ../../output/demo-photos --apply`는
그 주소와 표시가 모두 일치할 때만 시연 데이터와 사진을 등록한다.
이 도구는 원격 DB에 쓰지 않는다. 실제 완료 분석 등록 도구인 `register_progress`와 다르다.

이번 환경에서는 Docker 기동 도중 C드라이브 공간 부족으로 Supabase 시작에 실패했다.
공유 Supabase 적용, 실제 AI 호출, 모델 다운로드, 서버 배포는 수행하지 않았다.
