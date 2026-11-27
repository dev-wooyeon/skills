# 작업별 상태와 재개

진행 기록은 현재 작업의 파일에만 둔다. 저장소 작업은 `<작업 루트>/.agent-work/tasks/<작업 ID>/`, 저장소 없는 작업은 사용자 작업 폴더의 `work/`를 작업 루트로 사용한다. 기존 합의 경로가 있으면 보존한다. 프로젝트의 추적 파일이나 공유 설정을 임의로 바꾸지 않으며 로컬 기록을 커밋 산출물에 섞지 않는다.

## 정본과 요약

- `state.json`: 목표·승인·성공 조건·검증·외부 대기·다음 행동의 정본.
- `current.md`: 상태에서 생성한 짧은 재개 요약. 직접 별도 수정하지 않는다.
- 요구사항 manifest와 출처 파일: 원문 조건, 출처 버전/지문, 로컬 조건의 대응 근거.
- 로그·검토·원격 관측: 필요한 범위의 실제 증거. 비밀·불필요한 개인 정보·대화 전문은 저장하지 않는다.

명령은 설치된 [portable_task.py](../scripts/portable_task.py)와 [task_state.py](../scripts/task_state.py)를 사용한다. 아래 예시는 설치된 `work-delivery/` 폴더 기준이며 작업·출처·산출물 인자는 실제 절대 경로로 지정한다. 상태 안의 상대 파일 경로는 상태 파일 부모 기준이다. 호스트 전용 환경 변수나 전역 registry를 요구하지 않는다.

## 요구사항 연결

명세나 실제 Jira 조회 결과를 작업 안에 저장하고 관찰 가능한 성공 조건을 빠짐없이 대응시킨다. manifest 형식:

```json
{
  "version": 1,
  "contract": {
    "goal": "사용자가 얻을 결과",
    "included_scope": ["합의한 변경 범위"],
    "excluded_scope": ["이번 작업에서 제외한 범위"],
    "delegation": {
      "allowed": ["승인 범위의 로컬 수정과 검증"],
      "ask_before": ["새 외부 변경이나 제품 정책 결정"]
    },
    "verification_methods": [{"condition_id": "C1", "method": "합의한 동작 검사"}]
  },
  "sources": [{
    "id": "SPEC",
    "kind": "local_spec",
    "path": "/work/project/spec.md",
    "items": [{
      "id": "AC1",
      "text": "원문에 있는 성공 조건",
      "condition_id": "C1",
      "required_at": "ready"
    }]
  }]
}
```

`contract`는 목표·포함/제외 범위·위임·검증 방법의 공통 계약이다. 합의된 내용만 기록한다. 실행 승인 원문과 조건은 기존 `task_state.py authorization` 기록에 보존하며 manifest에 중복된 승인 체계를 만들지 않는다. `contract.goal`이 있으면 시작 명령의 `--goal`은 생략할 수 있고, 둘 다 주면 일치해야 한다.

원문은 Markdown의 `성공 조건` 제목 아래 목록(선택적으로 `[AC1]` 같은 ID) 또는 JSON의 `success_conditions: [{"id": "AC1", "text": "..."}]` 형식을 사용한다. 원문에 ID가 없으면 순서에 따라 AC1부터 부여한다. 지원하지 않는 중첩 구조나 누락은 임의로 평탄화하지 말고 실제 원문을 보존한 채 확인한다.

Jira 출처는 `kind: "jira_snapshot"`과 실제 조회 파일을 사용하고 원문 URL은 `uri`로 연결할 수 있다. 원문을 바꿔 조건을 줄이거나 불리한 조건을 목록에서 빼지 않는다. 출처가 바뀌면 사용자 합의와 새 원문을 대조한 뒤 조건 대응과 영향받는 증거를 갱신한다.

원문 지문·항목 대응 검사는 기록의 누락·변경을 찾는 장치다. 모델이 처음부터 추출하지 않은 자연어 조건의 의미까지 자동으로 알아내는 검사는 아니다. 시작과 완료 전에 사람이 합의한 원문 전체와 대응표를 실제로 읽고 대조한다.

## 시작·재개·갱신

```sh
python3 scripts/portable_task.py start task-id --root /work/project --kind review --delivery-mode artifact --requirements /work/project/requirements.json
python3 scripts/portable_task.py recover /work/project/.agent-work/tasks/task-id/state.json
python3 scripts/portable_task.py checkpoint /work/project/.agent-work/tasks/task-id/state.json --next '실패 경로 검증'
python3 scripts/portable_task.py verify /work/project/.agent-work/tasks/task-id/state.json --target done
```

정확한 인자와 지원 값은 각 명령의 `--help`를 따른다. `start`는 manifest가 이미 합의됐다고 기록하므로 미확정이면 `--unconfirmed`를 사용한다. 실제 개발 구현은 `--jira-key`·`--jira-cloud-id`와 실제 Jira 조건 출처를 연결한다. 해당 작업의 명시적 로컬 스펙·티켓 생략 합의만 `--ticket-waiver-source`·`--ticket-waiver-reason`으로 기록한다. 옵션을 적는 행위가 예외 승인을 만들지는 않는다. 새 작업의 `--owner`는 선택 사항이며 기본값은 작업 ID다. 이후 checkpoint와 상태 변경은 저장된 작업 식별자를 재사용하므로 세션마다 등록·인자를 반복할 필요가 없다. 다른 값을 명시해 기존 작업을 임의 인계하지 않는다. 구형 registry 점유를 이관한 작업만 실제 기존 소유자를 명시한다.

새로 만들기 전에 현재 요청과 연결된 기존 작업을 찾는다. 같은 ID를 덮어쓰거나 같은 폴더의 다른 작업을 임의로 재개하지 않는다. 새 호스트에서는 기존 파일 경로를 그대로 지정한다. 기록 위치를 알 수 없거나 후보가 여러 개면 필요한 위치·작업만 확인한다. 전역 작업 검색이나 중앙 목록을 만들지 않는다.

재개 시 `current.md`뿐 아니라 `state.json`의 미결·불명 실행과 실제 브랜치·미커밋·외부 상태를 확인한다. 중요한 결정·실행 결과·대기·전달 변화에 checkpoint를 남기고 종료 전 다음 행동을 기록한다. 요구사항 변경은 확정된 원문만 `checkpoint --requirements ... --confirm-requirements`로 반영한다. 조건을 삭제하려면 `--change-source`에 그 범위 변경의 실제 사용자 근거도 필요하다. 같은 합의를 새 승인처럼 반복 요청하지 않는다.

## 검증과 증거

새 작업의 `task_state.py` 명령은 저장된 작업 식별자를 재사용한다. 구형 registry 점유를 이관한 상태를 바꿀 때만 `--execution-owner`로 실제 기존 소유자를 명시한다. 읽기와 검사는 소유자 인자가 필요 없다. 실제 실행 근거는 `task_state.py record-run`에 shell 문자열 대신 argv JSON과 검사 입력을 전달한다. `condition`으로 성공 조건별 근거를 연결한다. TDD의 예상된 요구 동작 실패는 일반 환경 오류와 구분한다. 구체적인 필수 인자는 각 하위 명령 도움말을 확인한다.

검증 입력에는 최종 산출물·검사기·필요한 프로필·환경 근거를 포함한다. 입력 변경 시 영향받는 검증만 갱신한다. 자기 선언이나 로컬 파일 해시만으로 원격 최신성·실사용 성공을 증명하지 않는다. PR·CI·Jira는 해당 행동 직전에 실제 연결 도구로 다시 확인한다.

프로세스 중단이나 외부 효과 불명은 실제 실행 여부·결과를 조사하기 전 성공 또는 미적용으로 바꾸지 않는다. 기존 `unknown` 기록을 새 작업으로 지우지 않는다. 외부 효과가 없는 안전한 검사만 근거와 함께 재실행한다. 로컬 기록은 서버의 멱등성 보증이 아니다.

## 성공 조건의 확인 시점

성공 조건은 기본적으로 Ready 전에 검증한다. 실제 병합 버전 확인처럼 병합 후에만 가능한 조건은 manifest의 해당 항목에 `required_at: "done"`을 명시하고 checkpoint로 반영한다. 기본값은 `ready`다. 기존 `condition --required-at ready|done` 명령도 유지하지만, 출처에 연결된 새 상태에서는 manifest와 함께 바뀌어야 하므로 그 명령만으로 시점을 바꾸지 않는다. 문구로 자동 추론하지 않으며 실제 구현·테스트 선행 조건을 뒤로 미루지 않는다. Ready와 병합 실행은 선행 조건·CI·리뷰·실행 승인을 확인하고, 전체 완료와 Jira 완료는 후행 조건까지 확인한다. 기존 조건은 `ready`로 유지하며 선행 조건이 하나도 없는 PR은 승격하지 않는다. 조건 삭제나 미검증의 `met` 변경으로 순환 의존을 풀지 않는다.

## 완료와 외부 대기

완료 전 `verify`를 명시 호출하고 요구사항 대응, 조건별 결과, 유효한 검증과 합의한 전달을 확인한다. 검사가 통과해도 누락된 원문 조건·잘못된 의미 해석·호스트에서 실행하지 않은 절차까지 보장되지는 않는다.

산출물·PR·Jira 동기화·운영 검증은 별도로 보고한다. Jira 댓글 실패는 독립적인 산출물 완료를 취소하지 않지만 게시 완료로 쓰지 않는다. PR 전달의 전체 완료는 필수 PR 실제 병합 후다. 외부 대기에서는 이유·담당 또는 필요한 결정·다음 행동을 남긴다. 승인 밖 병합·배포나 백그라운드 감시를 추가하지 않는다.

## 기존 기록 이관

구형 상태는 원본과 증거를 보존하고 `onboard STATE --requirements MANIFEST --owner OWNER --legacy-registry EXISTING_REGISTRY`로 명시 이관한다. 이 명령의 기존 registry 인자는 과거 점유를 확인하기 위한 읽기 경로이며 새 중앙 등록을 만드는 것이 아니다. 기존 소유자·진행 중 실행·불명 결과·승인 범위를 삭제해 통과시키지 않는다. 자동 이관 또는 같은 폴더의 추측 선택을 하지 않는다. 구형 registry·세션·훅 명령은 이 공통 흐름의 필수 절차가 아니다.

## Jira 계획·실행·재조회

Jira 변경에는 [담당자 검사](jira-ownership.md)와 별도로 기존 작업별 계획·전송·결과 확인을 유지한다. 정확한 인자는 하위 명령 도움말을 사용한다. 새 상태는 별도 소유자 인자 없이 저장된 작업 식별자를 재사용하고, 구형 registry 점유를 이관한 상태만 `--execution-owner`를 지정한다.

- 상태 전환은 실제 issue·가능 transitions·프로젝트 상태 매핑으로 `jira-plan`을 준비한다. 승인된 본문 편집만 `--description-file`로 지정하며 기존 본문 형식·라벨·무관한 상태를 보존한다.
- 실행 직전 issue와 transitions를 다시 읽고 `jira-check`한다. 계획한 action만 연결 도구로 실행하고 `jira-ack`에 실제 재조회 결과를 연결한다.
- 응답 유실·부분 반영은 새 계획으로 pending을 지우지 않는다. 현재 원격 상태로 `jira-retry`를 준비하더라도 미반영이 확인된 action만 검사 후 실행한다.
- 신규 생성은 `jira_sync.py`의 prepare-create → intent 저장 → mark-create-dispatched → 연결 도구 실행 → 실제 식별 조회와 reconcile-create 순서로 중복 위험을 관리한다. 도움말과 기존 요청 상태를 먼저 확인한다.
- 댓글은 [댓글 절차](progress-comments.md)의 작업별 준비·전송·관측 명령을 사용한다.

이 절차는 외부 변경의 새 승인이 아니며 실행 결과가 불명확한 쓰기를 자동으로 재전송하지 않는다.
