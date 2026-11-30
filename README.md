# skills

개발과 문서 작성에 사용하는 AI 에이전트 스킬과 관련 자료를 관리합니다.
`task-*`, `technical-editor`, `direction-checker`는 개인 프로젝트에서 쓸 수 있도록 정리한 스킬입니다.

## 스킬 목록

| 스킬 | 용도 |
| --- | --- |
| [task-orchestrator](task-orchestrator/SKILL.md) | 다단계 작업의 범위, 검증, 전달과 인계 조율 |
| [task-planner](task-planner/SKILL.md) | 작업 계획, 성공 조건과 검증 방법 정리 |
| [task-verifier](task-verifier/SKILL.md) | 변경 사항과 성공 조건을 실제 증거로 검증 |
| [task-integrator](task-integrator/SKILL.md) | 개인 저장소의 Git 전달, PR과 리뷰 |
| [task-archivist](task-archivist/SKILL.md) | 작업 맥락 복구, 기술 결정과 인계 |
| [technical-editor](technical-editor/SKILL.md) | 기술 문서, PR, 안내문과 메시지 작성 |
| [direction-checker](direction-checker/SKILL.md) | 문제 정의, 설계와 작업 방향 점검 |
| [instruction-gate](instruction-gate/SKILL.md) | 사용자 지시를 실행 전에 분류 |

[engineering-analysis](engineering-analysis/)와 [technical-writing](technical-writing/)에는
이전에 사용한 스킬 본문을 Markdown 파일로 보관합니다.
이 파일들은 각각 독립된 `SKILL.md` 폴더가 아니므로 아래 설치 대상에 포함하지 않습니다.

## 스킬 관계와 작업 흐름

`task-orchestrator`는 다단계 작업에서 필요한 스킬을 선택합니다.
실선은 스킬 본문의 참조, 점선은 상황에 따라 함께 사용할 수 있는 관계입니다.
각 스킬은 필요한 작업에 직접 사용할 수도 있습니다.

```mermaid
flowchart TD
    O["task-orchestrator<br/>작업 조율"]
    P["task-planner<br/>계획과 성공 조건"]
    V["task-verifier<br/>검증"]
    I["task-integrator<br/>Git 전달"]
    A["task-archivist<br/>맥락 복구와 인계"]
    W["work-delivery<br/>공유 참조와 복구 도구"]
    E["technical-editor<br/>문서 작성"]
    D["direction-checker<br/>방향 점검"]
    G["instruction-gate<br/>지시 분류"]

    O --> P
    O --> V
    O --> I
    O --> A
    O --> W
    A --> W
    O -. "문서 작성 시" .-> E
    O -. "방향 점검 시" .-> D
    G -. "별도 설치 및 적용 시" .-> O
```

다음은 구현부터 전달까지 이어지는 작업의 예시입니다.
작업 성격과 요청 범위에 따라 단계를 생략하거나 반복할 수 있습니다.
PR 생성, push, 병합과 배포는 현재 요청의 승인 범위에서만 수행합니다.

```mermaid
flowchart TD
    R["요청과 기존 맥락 확인"] --> P["계획과 성공 조건 정리<br/>task-planner"]
    P --> C["구현 또는 조사"]
    C --> V["결과 검증<br/>task-verifier"]
    V -->|"수정 필요"| C
    V -->|"검증 결과 확인"| T{"전달 방식"}
    T -->|"로컬 결과"| H["결과와 미결 전달"]
    T -->|"Git 전달을 요청한 경우"| I["커밋 · PR · 리뷰<br/>task-integrator"]
    I --> H
    H -->|"인계가 필요한 경우"| A["결정 · 증거 · 다음 행동 기록<br/>task-archivist"]
```

## 구조

```text
skills/
├── task-orchestrator/      # 작업 흐름 조율
├── task-planner/           # 계획과 성공 조건
├── task-verifier/          # 검증과 완료 판단
├── task-integrator/        # Git 전달
├── task-archivist/         # 맥락 복구와 인계
├── technical-editor/       # 문서 작성과 참조 자료
├── direction-checker/      # 작업 방향 점검
├── instruction-gate/       # 지시 분류
├── work-delivery/          # 공유 참조와 기존 상태 복구 스크립트
├── engineering-analysis/   # 기존 스킬 본문
└── technical-writing/      # 기존 스킬 본문
```

`work-delivery/`는 스킬 진입점이 없는 공유 자료입니다.
`task-orchestrator`와 `task-archivist`가 이 폴더를 참조하므로 함께 설치해야 합니다.
계정별 Jira 정책과 인증 정보는 포함하지 않습니다.

## Codex에 설치

저장소를 SSH로 복제한 뒤 저장소 루트에서 실행합니다.
이 명령은 **기존 폴더가 하나라도 있으면 복사를 중단**합니다.
기존 설치가 있다면 내용을 비교한 뒤 필요한 변경만 직접 반영하세요.

```sh
git clone git@github.com:dev-wooyeon/skills.git
cd skills
```

여러 GitHub 계정을 사용하는 환경에서는 개인 SSH 별칭을 사용하세요.
예를 들어 이 계정의 `reyu` 별칭이 설정된 환경에서는
`git@reyu:dev-wooyeon/skills.git`을 사용할 수 있습니다.

```sh
(
skill_home="${CODEX_HOME:-$HOME/.codex}/skills"
mkdir -p "$skill_home"

for name in task-orchestrator task-planner task-verifier task-integrator \
  task-archivist technical-editor direction-checker work-delivery; do
  if [ -e "$skill_home/$name" ]; then
    printf '이미 존재합니다: %s\n' "$skill_home/$name" >&2
    exit 1
  fi
done

for name in task-orchestrator task-planner task-verifier task-integrator \
  task-archivist technical-editor direction-checker work-delivery; do
  cp -R "$name" "$skill_home/$name"
done
)
```

설치 후 새 Codex 세션에서 스킬 목록과 필요한 도구 연결을 확인합니다.
복사만으로 자동 호출, MCP 접근이나 다른 에이전트에서의 동작이 보장되지는 않습니다.
이 저장소는 각 환경의 전역 `AGENTS.md`를 설치하거나 수정하지 않습니다.

`instruction-gate`는 별도 스킬입니다. 필요하면 기존 설치를 확인한 뒤
`instruction-gate/` 폴더를 같은 위치에 복사하세요.

## 갱신과 검증

로컬에서 스킬을 수정했다면 해당 폴더와 필요한 참조 파일을 이 저장소에 반영하고
변경 내용을 확인한 뒤 커밋합니다. 이 저장소는 로컬 스킬을 자동으로 동기화하지 않습니다.
반대로 원격 변경을 다른 환경에 적용할 때도 기존 파일과 먼저 비교하세요.

`technical-editor`의 게시 검사 스크립트는 다음 명령으로 검증할 수 있습니다.

```sh
python3 -m unittest discover -s technical-editor/tests -v
```

원문과 참조 관계를 보존하고, 인증 정보나 개인 계정 정책을 저장소에 넣지 않습니다.
