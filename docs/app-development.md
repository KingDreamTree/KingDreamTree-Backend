# 앱 개발 시작점과 자동 배포

## 월별 변화 기록 작업 브랜치

히스토리 소개용 오프라인 예시 DB는 [월별 시연 데이터](monthly-demo.md)를 따른다.
실제 분석 결과와 구분해 `score_source=DEMO`로 표시하며 공유 DB에는 적용하지 않았다.

`GET /api/v1/progress`는 인증된 사용자의 가장 최근 목표에 속한 월별 분석 기록을 날짜순으로
반환한다. `target_session_id` 쿼리로 본인 소유의 다른 목표를 지정할 수 있다. 서로 다른
목표를 한 그래프로 섞지 않는다. `GET /api/v1/progress/{record_id}`는 해당 기록의 저장된
분석 결과와 새로 발급한 사진 URL을 반환한다. 조회 중 분석·사진 교체·세션 보관·루틴 변경은
수행하지 않는다. 기존 Sapiens/VLM/점수·추천 코드는 수정하지 않았다.

신규 `V20261129073528000000__add_monthly_progress.sql`은 별도 이력 테이블만 추가한다.
기존 완료 분석 전체를 JSON snapshot으로 보존하고 날짜·원본 분석·목표·사진 ID를 연결한다.
같은 계정/목표/달의 중복 등록과 다른 계정의 세션 연결을 DB 제약으로 막는다.
사진이 삭제되어도 저장된 점수·총평은 유지하며, 사진은 표시할 수 없다고 안내한다.
기존 활성 운동 세션과 루틴은 건드리지 않는다. 공유 DB에 이 작업을 적용하지 않았다.

시연 데이터는 기존 분석을 먼저 완료한 후 등록한다. 생성 사진에 임의 점수나 총평을 넣지 않는다.
다음 명령의 UUID는 실제 **분리된 개발 DB**의 본인 세션 ID로 지정한다.

```bash
python -m scripts.register_progress --target-session-id TARGET_UUID --session-id SEPTEMBER_UUID --measured-at 2026-09-01 --demo
```

기본 동작은 조회·검증만 한다. 동일 목표 이미지(저장된 이미지 바이트 기준), 같은 계정,
DONE 결과를 확인한 뒤에만 등록 계획을 만든다. 10·11월도 각자 별도의 완료 분석을 지정한다.
`--apply`를 추가해야 새 기록을 INSERT하며 이 시연 도구는 localhost의 로컬 Supabase에만
쓰기를 허용한다. 공유/운영 DB에 대한 저장은 거절한다. 기존 기록을 upsert하거나 기존 세션을
archive하지 않는다. 같은 사진의 다른 인코딩은 일치로 추정하지 않고 거절하므로 고정 목표
사진의 저장 바이트를 재사용한다. DB 설정·토큰·실사진은 커밋하지 않는다.

검증: `python -m unittest tests.test_progress`, `python scripts/check_api_docs.py --output tmp/openapi.json`.
`python scripts/test_database_migrations.py`는 임시 PostgreSQL에서 전체 마이그레이션과
`tests/sql/monthly_progress.sql`의 계정/중복/불완전 분석/사진 삭제 제약을 확인한다.
Docker가 없는 환경에서는 in-memory PostgreSQL로 동일 SQL을 검증할 수 있으나 Flyway
실행 검증을 대체하지 않는다. 현재 준비된 이미지 자산만으로 실제 분석 완료 데이터가 생기지는 않는다.

2026-11-24부터 기존 EC2 인스턴스와 `api.refit.live`를 앱 개발용으로 재사용한다.

## 코드 기준점

- 웹 전용 코드: 태그 `web-only-before-app-2026-11-24`
- 기준 커밋: `87421881e3578a822c59d6343ae92b893461b4f4`
- 앱 개발 통합 브랜치: `app/develop`
- GitHub 기본 브랜치 및 새 PR의 병합 대상: `app/develop`
- `main`은 웹 전용 코드로 남겨 둔다.

태그는 Git에 커밋된 소스의 기준점이다. 로컬의 미추적 `web/architecture-guide/`,
`.env`, DB 데이터, 모델 파일, AWS 설정은 포함하지 않는다.

기능 작업은 `app/develop`에서 새 브랜치를 만들어 진행하고, 완료되면 다시 합친다.
먼저 실제 이슈를 만들고 Assignee를 지정한다. 브랜치·커밋·PR 형식은
[Refit 협업 가이드](../CONTRIBUTING.md)를 따른다.

```bash
git switch app/develop
git pull --ff-only
# 실제 생성한 이슈 번호와 작업 설명을 입력한다.
git switch -c 'feat/#이슈번호-app-login'
```

전환 전 코드를 별도 브랜치로 꺼내려면, 현재 작업을 먼저 커밋하거나 보관한 뒤:

```bash
git fetch origin --tags
git switch -c restore/web-only web-only-before-app-2026-11-24
```

이 명령은 로컬 코드만 전환한다. 서버나 DB를 과거 상태로 돌리는 명령이 아니다.

## 자동 반영 흐름

`app/develop`에 push → Swagger/OpenAPI 생성 검사 및 임시 DB 마이그레이션 검사 → OpenAPI 파일 보관 →
EC2에서 해당 커밋의 Docker 이미지 빌드 → API/worker 재시작 → 외부 접속 검사.

- 워크플로: `.github/workflows/app-deploy.yml` (`app-deploy`)
- PR은 문서와 임시 DB 검사만 실행한다. 서버 배포는 `app/develop` push에서만 실행한다.
- 실제 DB 변경은 [Flyway 운영 안내](database-migrations.md)에 따라 로컬에서 먼저 적용한다.
  DB 비밀번호는 로컬에만 보관하며 GitHub/AWS에서 실제 DB 마이그레이션을 실행하지 않는다.
- 기존 `deploy.yml` (`main` 배포)은 GitHub Actions에서 **비활성화**한다.
  같은 EC2를 사용하는 두 브랜치가 서로의 배포를 덮어쓰지 않도록 유지해야 한다.
  `gh workflow disable deploy.yml`로 비활성화 상태를 다시 설정할 수 있다.
- `app-deploy`는 `main`에 없으므로 수동 실행 버튼에 의존하지 않는다.
  서버를 켠 뒤 실패한 실행의 **Re-run failed jobs**를 사용하거나 새 커밋을 push한다.
- `EC2_HOST`, `EC2_SSH_KEY`는 기존 GitHub Actions repository secrets를 사용한다.
- `EC2_HOST`는 `api.refit.live`로 설정한다. `EC2_SSH_KEY`는 현재 인스턴스의
  `refit-ec2` 키 페어에 해당하는 개인키이며, 저장소 파일에 넣지 않는다.
- repository variable `EC2_HOST_FINGERPRINT`로 검증된 서버 SSH 지문을 고정한다.
  서버 교체 시 AWS 콘솔 등 신뢰할 수 있는 경로로 서버를 확인한 뒤 갱신한다.
- 서버 경로는 `~/KingDreamTree-Backend`, SSH 사용자는 `ubuntu`다.
- 배포 서버는 커밋을 직접 체크아웃한다. 서버에서 `git pull`로 수동 갱신하지 않는다.
- Docker의 `BUILD_REVISION`에 커밋 SHA를 넣는다. 서버 `.env`에 같은 변수를
  지정하면 이미지 값을 덮어쓰므로 넣지 않는다.
- Swagger의 버전은 `0.2.0+<커밋 SHA>`다. 배포 검사는 이 SHA까지 일치해야 통과한다.
- `/health`의 HTTP 상태뿐 아니라 `status=ok`, `db=ok`도 검사한다.
- EC2가 꺼져 있어도 문서 생성 검사와 OpenAPI artifact 저장은 가능하다.
  SSH 단계는 실패하며, 이 상태는 배포 완료가 아니다.

## 앱 개발자에게 전달할 주소

- Swagger: https://api.refit.live/docs
- OpenAPI JSON: https://api.refit.live/openapi.json
- API 기본 주소: https://api.refit.live/api/v1
- 상세 연동 가이드: [FRONTEND.md](FRONTEND.md)

주소는 EC2 기동과 배포 성공 후 사용할 수 있다. Swagger의 요청/응답 형식은
FastAPI 라우트와 Pydantic 스키마에서 생성된다. 형식을 변경하면 해당 코드도 함께
수정해야 한다. 업무 로직만 바꾼다고 설명 문구까지 자동 작성되지는 않는다.

서버를 켜기 전에도 GitHub Actions의 `app-deploy` 실행 화면에서
`openapi-<커밋 SHA>` artifact를 다운로드해 API 명세를 볼 수 있다.

## 중지된 EC2 다시 시작하기

1. 기존 EC2 인스턴스를 시작하고 상태 검사 통과를 기다린다.
2. 탄력적 IP 연결과 `api.refit.live` DNS를 확인한다. IP가 달라졌다면
   DNS를 새 IP에 맞춘다. `EC2_HOST`는 도메인 이름을 그대로 사용한다.
3. 기존 보안 그룹의 SSH(배포용), HTTP/HTTPS 접근과 서버 `.env`를 확인한다.
4. GitHub Actions에서 최신 `app-deploy` 실패 실행을 재실행한다.
5. `deploy` 작업이 성공하고 Swagger에 같은 커밋 SHA가 표시되는지 확인한다.

문서와 API 서버의 기동 검사는 GPU RunPod 워커의 전체 사진 분석까지 검증하지 않는다.
사진 분석 통합 테스트에는 기존 RunPod 등 별도 의존 서비스도 필요하다.

## 로컬 문서 검사

```bash
python scripts/check_api_docs.py --output tmp/openapi.json
```

이 검사는 `/docs`, `/openapi.json`만 읽으며 DB·AI API를 호출하지 않는다.
로컬 `.env`가 Pod 모드라면 기존 `POD_UPLOAD_SECRET` 설정이 필요하거나
검사할 프로세스에서 `PHOTO_PIPELINE=storage`로 지정한다.
