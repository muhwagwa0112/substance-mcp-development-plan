# Substance MCP 개발 계획

Substance 3D Painter, Sampler, Designer 각각의 전체 기능 지원을 목표로 하는 독립 MCP 3종의 조사 및 개발 계획입니다. 최초 조사 기준일은 2026-10-10이며, 구현 검토 및 코드 수정 명세 기준일은 2026-11-15입니다.

## 문서

- [코드 수정 명세 — 품질·자동화·안정성 검수 PASS](docs/substance-implementation-ready.md)
- [종합 개발 계획](docs/00-MASTER-PLAN.md)
- [기존 MCP 소스 분석](docs/01-SOURCE-REVIEW.md)
- [공통 아키텍처](docs/02-ARCHITECTURE.md)
- [Painter 개발 계획](docs/03-PAINTER.md)
- [Sampler 개발 계획](docs/04-SAMPLER.md)
- [Designer 개발 계획](docs/05-DESIGNER.md)

## 기능 및 API 목록

- [기능 매트릭스](docs/feature-matrix.csv)
- [설치된 API 목록](docs/installed-api-inventory.csv)
- [API 모델 목록](docs/installed-api-models.csv)
- [API와 기능 매핑](docs/api-to-feature-map.csv)
- [조사한 공개 저장소 및 기준 커밋](docs/upstream-repositories.csv)
- [기존 MCP 도구 목록](docs/upstream-tools.csv)
- [기존 구현의 추가 내부 연산](docs/upstream-extra-operations.csv)

## 현재 상태

`main`에는 조사 결과와 개발 계획을 저장합니다. 기존 MCP 구현은 [`codex/implementation-checkpoint`](https://github.com/muhwagwa0112/substance-mcp-development-plan/tree/codex/implementation-checkpoint) 브랜치에 있습니다. 최신 수정 명세는 해당 구현과 `sp-ai-projector`를 기준으로 38개 개선 단위와 코드 수정 계약을 정리했습니다. 명세의 검수 PASS와 실제 코드 수정·앱 통합 검증은 구분합니다. 정적 분석에서 확인한 API·도구 목록은 런타임 동작이나 전체 기능 지원을 보증하지 않습니다. 지원 경로가 불확실한 기능과 UI 전용 기능은 각 제품 계획서에 별도로 기록했습니다.

공개 저장소의 원본 소스와 Adobe 설치 파일은 포함하지 않았습니다. 출처와 분석 기준 커밋은 조사 문서와 CSV를 참조하세요.
