# 문서 안내

## 발표와 공식 벤치 결과

| 찾을 내용 | 문서 |
| --- | --- |
| 최종 발표와 저장·조회 정책별 성적 | [최종 발표자료 (PPTX)](presentations/20261129-memory-policy-final.pptx) · [PDF](presentations/20261129-memory-policy-final.pdf) · [5분 발표 원고](presentations/20261206-final-talk-5min.md) · [5분 발표 준비 노트](presentations/20261206-final-talk-5min-brief.md) · [장표별 발표 가이드](presentations/20261206-final-talk-guide.md) · [초안 v0.5 (PPTX)](presentations/20261129-memory-policy-v0.5.pptx) · [실험 개요와 결과표](../README.md) |
| 공식 리테일·항공의 다섯 기억 형식과 필수 조회 | [과제별 성공·실패, 조회 시점, 토큰·업무 호출](reports/20261129-retail-airline-five-forms.md) |
| BFCL V4 함수 호출 필요성 판단 256문항 | [전체 결과와 비용](reports/20261129-bfcl-five-forms-256.md) · [먼저 수행한 45문항](reports/20261129-bfcl-five-forms-45.md) |
| 뱅킹을 포함한 앞선 네 벤치의 사실형·교훈형 및 자기·혼합 기억 비교 | [공식 벤치 회고](reports/20261129-official-benchmark-retrospective.md) · [성패 전환별 분석](reports/20261129-own-mixed-transition-diagnosis.md) |
| 항공·뱅킹에서 에이전트가 스스로 조회를 시작했는지 | [선택적 조회 실험](reports/20261129-optional-transfer.md) |

## 연구와 설계

| 읽을 내용 | 문서 |
| --- | --- |
| 새 개발 세션의 시작점·실제 상태·합의·미정 값 | [인수인계](handoff/next-session.md) |
| 최근 방향 논의·구성 스케치·재검토·남은 상세 결정 | [방향 논의 노트](design/direction-notes.md) |
| 추가 실험팀 문서의 제안·기존 합의·출처 검토 | [검토와 반영](handoff/experiment-handoff-review.md) |
| 연구 목적·질문·기여·기대 효과와 미정 사항 | [연구 계획](research/plan.md) |
| 저장·조회 조건, 두 회차, 자기 경험·혼합·누적·전이·개입 | [실험 프로토콜](research/experiment-protocol.md) |
| 같은 경험의 일반 요약/조건·절차 비교와 선택적 필터 | [파일럿 제안](research/condition-sensitive-pilot.md) |
| 수치의 정의·분모·필요 근거·통계와 한계 | [측정과 분석](research/metrics.md) |
| 유사 벤치·정책 연구와 기여 비교 | [관련 연구](research/related-work.md) |
| 파일럿 이후 발전 방향·선행연구와의 관계·첫 주장 후보 | [발전 방향 노트](research/novelty-direction-review.md) |
| 기억 실험으로 에이전트 행동을 보는 지표·개입·과제 제언 | [행동 연구 제언](research/agent-behavior-suggestions.md) |
| 모듈·도구·은행·벤치·상태·오류·재개 | [상세 설계](design/architecture.md) |
| 단일 원본 로그·요청 출처·혼합 호출·v1.1 기준 | [코어 계약](design/core-contracts.md) |
| 실제 입력·원본·사용량·채점·결측의 기록 | [기록 설계](design/recording.md) |

## 구현과 재현

| 읽을 내용 | 문서 |
| --- | --- |
| 실험 계획 작성, 과제 배정, 실행과 점수표 | [선언형 실험 계획과 공용 실행기](development/study-plans.md) |
| 구현 순서와 단계별 완료 기준 | [개발 계획](development/roadmap.md) |
| 과거 재현과 현재 코드 분리·journal 성능·공통 실행 기능·다음 기억 실험의 개선 순서 | [실험 계층 개선안](development/experiment-layer-improvement-plan.md) |
| 고정 분석 commit·전용 환경·입력 사본으로 과거 세 실험을 재검증 | [과거 실험 재현 실행](development/historical-reproduction.md) |
| 실제 과거 네 명령 재현·schema 캐시 49.80→5.87초·추가 코드/연구 리뷰 반영 | [구조 개선 진행 보고](reports/20261116-reproduction-and-review-update.md) |
| null 사용량의 원응답·비용 미확인, `+1` 항공편 시각, 마지막 배정 완료 사유 | [실행 경계 버그 수정](development/runtime-edge-fixes.md) |
| 보존 원본 10개의 전체 감사 출력 해시·현재 코드 호환 명령 | [원본 호환 검사](development/preserved-run-audits.md) |
| writer의 blob 읽기 재사용·손상 탐지 범위·사본에서의 비용 측정 | [blob 검증 캐시](development/blob-verification-cache.md) |
| 같은 공개 경험·세 피드백의 기억 작성·새 native 세션·과거 메모 표시 | [작업자 작성 기억 연결](development/worker-written-memory.md) |
| writer 추론 재입력·전체 대화/비용 감사·역할별/입력 한도·도달 상태·동결 검사 | [추가 실행 보완](development/runtime-hardening.md) |
| 첫 구현 명세·가짜 실행·행동 검증의 요구 | [첫 구현 작업](development/first-implementation.md) |
| 구현한 파일 코어·합성 실행 명령·검증 범위와 한계 | [오프라인 코어](development/offline-core.md) |
| 실제 OpenRouter·Luna·τ² 단일 과제 연결과 사용량/비용 | [연결 확인](development/tau2-connection.md) |

## 초기 실험과 개발 기록

| 읽을 내용 | 문서 |
| --- | --- |
| 공식 리테일 과제에서 무기억·빈 기억 대조와 반복 간 변동 | [40과제 분석](reports/20261119-retail-full-forms.md) · [66과제 확장](reports/20261120-retail-sample-expansion.md) |
| 발표·보고서의 네 장 구성 | [보고서 구성](handoff/report-outline.md) |
| 실제 파일럿 결과의 해석·우선 보완·다음 2주 산출물 | [진행 보고서와 2주 계획](reports/20261114-progress-and-two-week-plan.md) |
| 기존 9회 실행의 거절 설명·이관 근거·대안 제안 검토 | [업무 행동 사례 검토](reports/20261114-tau2-case-review.md) |
| 다음 train 과제 후보·DB 누락 탐지·행동과 설명 주석 | [과제 후보와 채점 기준](research/tau2-task-selection-and-rubric.md) |
| 전체 train 무기억 탐색·경험 재사용 후보표·미정 실행 한도 | [다음 단계 초안](research/tau2-baseline-screening-draft.md) |
| 무기억 배치의 준비 검사·회차 격리·개별/전체 중단·원본 감사 | [무기억 탐색 실행](development/tau2-baseline.md) |
| 공식 train 30개 무기억 측정: 55회 채점·44회 성공·실패 경로와 채점 한계 | [측정 결과](reports/20261115-tau2-baseline-screening-results.md) |
| 실패 11회의 실제 입력·strict 재생·채점/시나리오 정합성과 HTTP 503 진단 | [실패 원인 진단](reports/20261115-tau2-baseline-failure-diagnosis.md) |
| 추가 검증 의견 반영: 14·11 분류 정정·향후 주 비교 범위·병행 진행 | [추가 리뷰 반영](reports/20261115-baseline-review-update.md) |
| 원본/medium/연구자 메모의 한 응답 진단·업무 도구 미실행·draft 비용 차단 | [결정 지점 재전송](development/decision-replay.md) |
| 첫 유료 진단의 동결한 120요청·$0.50 한도·조건 가림 판정 방법 | [120요청 프로토콜](research/decision-replay-pilot-v1.md) |
| 실제 120/120 응답·수하물 교정·보류·새 오류·비용과 후속 방향 | [결정 지점 결과](reports/20261116-decision-replay-results.md) |
| 고정 은행의 본문 시작 제공·자율 조회와 여러 과제/반복 실행 | [전달 비교 실행](development/tau2-delivery.md) |
| 세 과제·네 조건 48회 결과·실패 경로·시나리오 제시·한계 | [전달 비교 결과](reports/20261114-tau2-delivery-development-results.md) |
| 자율 조회 0회의 도구 노출·원응답·라우팅·설계 가설 재점검 | [기억 조회 진단](reports/20261114-memory-retrieval-diagnosis.md) |
| 실행 전에 고정한 과제·조건·은행·예산과 분석 범위 | [개발 파일럿 프로토콜](research/delivery-development-pilot.md) |

## 출처와 보관 자료

| 읽을 내용 | 문서 |
| --- | --- |
| 가져온 자료와 원본 연결·변환·제외 이유 | [이관 내역](migration.md) |
| 기존 문헌 조사 표의 범위 | [문헌 자료](references/README.md) |
| 이전 datasets·설계 자료의 보관 범위·라벨 의미·재사용 | [데이터 보관 안내](data/legacy-datasets.md) |
| 팀 Google Drive의 실행 원본·압축 해시·다운로드와 복원 | [팀 원본 공유 안내](data/team-run-sharing.md) |

날짜별 실험과 재현 절차는 각 보고서에 있다. [전체 보고서](reports/) · [실험 설정](../protocols/README.md) · [형식 계약](../schemas/README.md) · [테스트 안내](../tests/README.md)
