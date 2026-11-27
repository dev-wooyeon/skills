# skills

AI를 활용하며 반복적으로 사용하는 스킬 중 유지 필요가 높은 스킬의
실제 `SKILL.md` 본문을 보관하는 저장소입니다.

기존 Markdown 파일은 로컬 `~/.codex/skills/<skill-name>/SKILL.md`의
원문을 그대로 복사해 관리합니다. 표준 스킬 폴더가 필요한 경우에는
`<skill-name>/SKILL.md`와 관련 메타데이터를 함께 보관합니다.

기존 세 묶음과 아래 개인 작업 스킬을 관리합니다.

- `technical-writing/`: 기술 문서 작성 파이프라인
- `engineering-analysis/`: 엔지니어링 분석과 의사결정 보조
- `instruction-gate/`: 사용자 지시를 실행 전 분류하는 상시 적용 게이트

## 디렉터리 구조

```text
.
├── README.md
├── instruction-gate/
│   ├── SKILL.md
│   └── agents/
│       └── openai.yaml
├── technical-writing/
│   ├── technical-writing-pipeline.md
│   ├── technical-writing-type-selector.md
│   ├── technical-writing-structure-review.md
│   └── technical-writing-sentence-polish.md
└── engineering-analysis/
    ├── git-analysis.md
    ├── refactor.md
    ├── double-check.md
    ├── problem-structuring.md
    └── tradeoff-decision.md
```

## Instruction Gate

- [instruction-gate/SKILL.md](instruction-gate/SKILL.md)
  - 실제 `instruction-gate` 스킬 본문
- [instruction-gate/agents/openai.yaml](instruction-gate/agents/openai.yaml)
  - 암묵 호출 허용을 포함한 UI/정책 메타데이터

## Technical Writing

- [technical-writing/technical-writing-pipeline.md](technical-writing/technical-writing-pipeline.md)
  - 실제 `technical-writing-pipeline` 스킬 본문
- [technical-writing/technical-writing-type-selector.md](technical-writing/technical-writing-type-selector.md)
  - 실제 `technical-writing-type-selector` 스킬 본문
- [technical-writing/technical-writing-structure-review.md](technical-writing/technical-writing-structure-review.md)
  - 실제 `technical-writing-structure-review` 스킬 본문
- [technical-writing/technical-writing-sentence-polish.md](technical-writing/technical-writing-sentence-polish.md)
  - 실제 `technical-writing-sentence-polish` 스킬 본문

## Engineering Analysis

- [engineering-analysis/git-analysis.md](engineering-analysis/git-analysis.md)
  - 실제 `git-analysis` 스킬 본문
- [engineering-analysis/refactor.md](engineering-analysis/refactor.md)
  - 실제 `refactor` 스킬 본문
- [engineering-analysis/double-check.md](engineering-analysis/double-check.md)
  - 실제 `double-check` 스킬 본문
- [engineering-analysis/problem-structuring.md](engineering-analysis/problem-structuring.md)
  - 실제 `problem-structuring` 스킬 본문
- [engineering-analysis/tradeoff-decision.md](engineering-analysis/tradeoff-decision.md)
  - 실제 `tradeoff-decision` 스킬 본문

## 관리 원칙

- 이 저장소는 요약 설명이 아니라 실제 `SKILL.md` 원문 보관을 우선합니다.
- 원본은 로컬 `~/.codex/skills/<skill-name>/SKILL.md` 또는 이 저장소의
  표준 스킬 폴더입니다.
- 로컬 스킬이 바뀌면 대응하는 GitHub 파일도 같이 갱신합니다.
- 파일명은 스킬 이름과 동일하게 유지해 검색성과 식별성을 높입니다.

## 개인 작업 스킬

- `task-orchestrator/`, `task-planner/`, `task-verifier/`: 작업 조율, 계획, 검증
- `task-integrator/`, `task-archivist/`: Git 전달과 작업 인계
- `technical-editor/`, `direction-checker/`: 글 작성과 작업 방향 점검
- `work-delivery/`: 위 스킬이 공유하는 참조와 기존 작업 복구 도구

각 스킬 폴더를 `~/.codex/skills/` 아래에 설치한다.
`work-delivery/`는 단독 스킬이 아니지만 `task-orchestrator`와
`task-archivist`의 참조가 연결되므로 함께 같은 경로에 둔다.
복사만으로 모든 호스트에서 자동 호출이나 도구 접근이 보장되지는 않는다.
기존 파일이 있는 환경에서는 내용을 비교하고 사용자 변경을 보존한다.
