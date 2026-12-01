<div align="center">

# 🧰 skills

**개발과 문서 작성에 쓰는 AI 에이전트 스킬 모음**

계획부터 검증, Git 전달, 인계, 학습 방식까지 일하는 방식을 스킬로 정리합니다.

![skills](https://img.shields.io/badge/skills-11-2ea44f?style=flat-square)
![Claude Code](https://img.shields.io/badge/Claude_Code-supported-d97757?style=flat-square)
![Codex](https://img.shields.io/badge/Codex-supported-111111?style=flat-square)
![lang](https://img.shields.io/badge/lang-한국어-blue?style=flat-square)

[스킬 목록](#-스킬-목록) •
[작업 흐름](#-작업-흐름) •
[야생 학습](#-wild-learning-야생-학습-모드) •
[설치](#-설치) •
[갱신과 검증](#-갱신과-검증)

</div>

---

> [!TIP]
> 처음이라면 [`task-orchestrator`](task-orchestrator/SKILL.md)부터 보세요. 다단계 작업에서 나머지 스킬을 필요한 만큼 골라 씁니다.

## 📚 스킬 목록

### 작업 흐름

| 스킬 | 하는 일 |
| :--- | :--- |
| 🎯 [**task-orchestrator**](task-orchestrator/SKILL.md) | 다단계 작업의 범위, 검증, 전달과 인계 조율 |
| 📝 [**task-planner**](task-planner/SKILL.md) | 작업 계획, 성공 조건과 검증 방법 정리 |
| ✅ [**task-verifier**](task-verifier/SKILL.md) | 변경 사항과 성공 조건을 실제 증거로 검증 |
| 🚀 [**task-integrator**](task-integrator/SKILL.md) | 개인 저장소의 Git 전달, PR과 리뷰 |
| 🗂️ [**task-archivist**](task-archivist/SKILL.md) | 작업 맥락 복구, 기술 결정과 인계 |

### 보조 도구

| 스킬 | 하는 일 |
| :--- | :--- |
| ✍️ [**technical-editor**](technical-editor/SKILL.md) | 기술 문서, PR, 안내문과 메시지 작성 |
| 🧭 [**direction-checker**](direction-checker/SKILL.md) | 문제 정의, 설계와 작업 방향 점검 |
| 🏛️ [**software-architect**](software-architect/SKILL.md) | 책임 배치, 경계와 의존성 방향, 도입 비용, 점진 전환 판단 |
| 🔎 [**evidence-analyst**](evidence-analyst/SKILL.md) | 보고와 기록에서 사실, 해석, 추정을 구분하고 근거 수준에 맞게 결론 내리기 |
| ⚙️ [**automation-engineer**](automation-engineer/SKILL.md) | 반복 작업을 그대로 둘지, 스크립트, 스킬, 훅으로 옮길지 판단하고 안전하게 설계 |

### 사고 틀

| 스킬 | 하는 일 |
| :--- | :--- |
| 🌱 [**wild-learning**](wild-learning/SKILL.md) | 《야생 학습》의 지도, 옵션, 가설, 액관해 모드로 사고와 학습 진행 |

> [!NOTE]
> [`engineering-analysis/`](engineering-analysis/)와 [`technical-writing/`](technical-writing/)는 이전 스킬 본문을 보관한 폴더입니다. 독립된 `SKILL.md` 폴더가 아니라서 설치 대상에서 뺍니다.

## 🔀 작업 흐름

### 스킬 관계

`task-orchestrator`가 다단계 작업에 필요한 스킬을 고릅니다. 각 스킬은 단독으로도 쓸 수 있습니다.

- **실선**: 스킬 본문이 직접 참조하는 관계
- **점선**: 상황에 따라 함께 쓰는 관계

```mermaid
flowchart TD
    O["🎯 task-orchestrator<br/>작업 조율"]
    P["📝 task-planner<br/>계획과 성공 조건"]
    V["✅ task-verifier<br/>검증"]
    I["🚀 task-integrator<br/>Git 전달"]
    A["🗂️ task-archivist<br/>맥락 복구와 인계"]
    W["📦 work-delivery<br/>공유 참조와 복구 도구"]
    E["✍️ technical-editor<br/>문서 작성"]
    D["🧭 direction-checker<br/>방향 점검"]
    S["🏛️ software-architect<br/>설계 판단"]
    N["🔎 evidence-analyst<br/>근거 구분"]

    O --> P
    O --> V
    O --> I
    O --> A
    O --> W
    O --> S
    A --> W
    V --> S
    V --> N
    A --> N
    E --> N
    D --> N
    D --> S
    O -. "문서 작성 시" .-> E
    O -. "방향 점검 시" .-> D

    classDef hub fill:#fff4e6,stroke:#d97757,stroke-width:2px,color:#000
    classDef core fill:#eef6ff,stroke:#4a90d9,color:#000
    classDef aux fill:#f3f3f3,stroke:#999,stroke-dasharray:4 3,color:#000
    classDef shared fill:#eefbea,stroke:#3fa34d,color:#000
    class O hub
    class P,V,I,A,W,S core
    class E,D aux
    class N shared
```

### 구현부터 전달까지

작업 성격과 요청 범위에 따라 단계를 생략하거나 반복합니다.

```mermaid
flowchart TD
    R["요청과 기존 맥락 확인"] --> P["계획과 성공 조건 정리<br/>task-planner"]
    P --> C["구현 또는 조사"]
    C --> V["결과 검증<br/>task-verifier"]
    V -->|"수정 필요"| C
    V -->|"검증 결과 확인"| T{"전달 방식"}
    T -->|"로컬 결과"| H["결과와 미결 전달"]
    T -->|"Git 전달 요청"| I["커밋, PR, 리뷰<br/>task-integrator"]
    I --> H
    H -->|"인계 필요"| A["결정, 증거, 다음 행동 기록<br/>task-archivist"]

    classDef step fill:#eef6ff,stroke:#4a90d9,color:#000
    classDef gate fill:#fff4e6,stroke:#d97757,stroke-width:2px,color:#000
    class R,P,C,V,H,I,A step
    class T gate
```

> [!IMPORTANT]
> PR 생성, push, 병합과 배포는 현재 요청의 승인 범위에서만 수행합니다.

## 🌱 wild-learning: 야생 학습 모드

김창준 《야생 학습》의 네 가지 모드로 생각하고 배우는 사고 틀입니다. 위 작업 흐름과 별개로 **모든 대화에 적용**합니다.

### 네 가지 모드

모드는 사고 방향과 시간, 두 축으로 나뉩니다.

| | ⏪ 과거와 현재 | ⏩ 미래 |
| :---: | :--- | :--- |
| **🌐 분산** (넓히기) | 🗺️ **지도**<br/>목표, 현재 위치, 자원, 제약, 모르는 영역 파악 | 🔀 **옵션**<br/>시도할 수 있는 대안과 경로 탐색 |
| **🎯 집중** (좁히기) | 🔬 **액관해**<br/>액션, 관찰, 해석을 나눠 배움 추출 | 🧪 **가설**<br/>예측을 세우고 작은 실험으로 좁히기 |

모드는 정해진 순서가 없습니다. 상황에 맞는 모드로 바로 들어가고 수시로 오갑니다.

```mermaid
flowchart LR
    M["🗺️ 지도"] <--> O["🔀 옵션"]
    O <--> H["🧪 가설"]
    H <--> X["🔬 액관해"]
    X <--> M
```

### 이렇게 부르세요

평소처럼 말하면 모드를 알아서 고릅니다. 특정 모드로 바로 들어가고 싶으면 다음처럼 말합니다.

| 모드 | 예시 표현 |
| :--- | :--- |
| 🗺️ 지도 | "막막해", "어디서부터 해야 할지 모르겠어" |
| 🔀 옵션 | "다른 방법 없을까", "대안 3개만" |
| 🧪 가설 | "뭐부터 해볼까", "오늘 1시간 안에 해볼 수 있는 거" |
| 🔬 액관해 | "해봤는데 안 돼", "회고해줘" |

`/wild-learning`으로 직접 부르거나 `[모드: 옵션]으로 가줘`처럼 모드를 지정할 수도 있습니다.

> [!IMPORTANT]
> 스킬 설명만으로는 모든 대화에서 호출된다는 보장이 없습니다. 항상 적용하려면 전역 지침 파일에 아래 내용을 직접 추가하세요.
> - Claude Code: `~/.claude/CLAUDE.md`
> - Codex: `AGENTS.md`

<details>
<summary><b>전역 지침에 넣을 내용 보기</b></summary>

```markdown
## 야생 학습 모드

모든 대화의 사고 틀로 `wild-learning` 스킬(지도, 옵션, 가설, 액관해)을 따른다. 세션에서 처음 실질적인 응답을 하기 전에 스킬을 읽고, 실질적인 응답은 첫 줄에 `[모드: …]`를 표시한다. 이 지침보다 프로젝트의 필수 절차와 위 작업 지침이 우선한다.
```

</details>

## 📦 설치

### 1. 저장소 복제

```sh
git clone git@github.com:dev-wooyeon/skills.git
cd skills
```

> [!NOTE]
> GitHub 계정을 여러 개 쓰면 개인 SSH 별칭을 쓰세요. 예를 들어 `reyu` 별칭이 있다면 `git@reyu:dev-wooyeon/skills.git`으로 복제합니다.

### 2. 스킬 복사

저장소 루트에서 실행합니다. 기본 설치 위치는 Codex(`~/.codex/skills`)입니다. Claude Code에 설치하려면 첫 줄의 `skill_home`을 `~/.claude/skills`로 바꾸세요.

> [!WARNING]
> 설치 위치에 같은 이름의 폴더가 **하나라도 있으면 복사를 멈춥니다.** 기존 설치가 있으면 내용을 비교해서 필요한 변경만 직접 반영하세요.

```sh
(
skill_home="${CODEX_HOME:-$HOME/.codex}/skills"
mkdir -p "$skill_home"

for name in task-orchestrator task-planner task-verifier task-integrator \
  task-archivist technical-editor direction-checker software-architect \
  evidence-analyst automation-engineer wild-learning work-delivery; do
  if [ -e "$skill_home/$name" ]; then
    printf '이미 존재합니다: %s\n' "$skill_home/$name" >&2
    exit 1
  fi
done

for name in task-orchestrator task-planner task-verifier task-integrator \
  task-archivist technical-editor direction-checker software-architect \
  evidence-analyst automation-engineer wild-learning work-delivery; do
  cp -R "$name" "$skill_home/$name"
done
)
```

`work-delivery/`는 스킬 진입점이 없는 공유 자료입니다. `task-orchestrator`와 `task-archivist`가 참조하므로 함께 설치합니다.

### 3. 확인

새 세션을 열고 스킬 목록과 필요한 도구 연결을 확인합니다.

- [ ] 스킬 목록에 설치한 스킬이 보이는가
- [ ] Jira, Git 같은 필요한 도구가 연결되어 있는가
- [ ] 항상 적용할 스킬을 전역 지침에 추가했는가

> [!CAUTION]
> 복사만으로는 자동 호출, MCP 접근, 다른 에이전트에서의 동작이 보장되지 않습니다. 이 저장소는 전역 `CLAUDE.md`나 `AGENTS.md`를 설치하거나 수정하지 않습니다.

<details>
<summary><b>📁 저장소 구조 보기</b></summary>

```text
skills/
├── task-orchestrator/      # 작업 흐름 조율
├── task-planner/           # 계획과 성공 조건
├── task-verifier/          # 검증과 완료 판단
├── task-integrator/        # Git 전달
├── task-archivist/         # 맥락 복구와 인계
├── technical-editor/       # 문서 작성과 참조 자료
├── direction-checker/      # 작업 방향 점검
├── software-architect/     # 설계 판단
├── evidence-analyst/       # 사실, 해석, 추정 구분
├── automation-engineer/    # 반복 작업의 시스템화 판단
├── wild-learning/          # 야생 학습 네 가지 모드
├── work-delivery/          # 공유 참조와 기존 상태 복구 스크립트
├── engineering-analysis/   # 이전 스킬 본문 보관
└── technical-writing/      # 이전 스킬 본문 보관
```

</details>

## 🔄 갱신과 검증

이 저장소는 로컬 스킬과 **자동으로 동기화하지 않습니다.**

| 방향 | 할 일 |
| :--- | :--- |
| 로컬 → 저장소 | 수정한 스킬 폴더와 참조 파일을 반영하고, 변경 내용을 확인한 뒤 커밋 |
| 저장소 → 다른 환경 | 기존 파일과 먼저 비교한 뒤 적용 |

`technical-editor`의 게시 검사 스크립트는 다음 명령으로 테스트합니다.

```sh
python3 -m unittest discover -s technical-editor/tests -v
```

> [!CAUTION]
> 인증 정보, 계정별 Jira 정책, 개인 계정 정책은 저장소에 넣지 않습니다. 원문과 참조 관계는 보존합니다.
