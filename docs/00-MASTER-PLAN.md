# Substance 3종 독립 MCP 신규 개발 계획

작성 기준: 2026-10-10 KST. 대상은 이 PC의 **Painter 12.1.5 / Sampler 6.0.4 / Designer 16.0.7**이다.

## 1. 개발 결정

**세 제품에 각각 완성형 MCP를 새로 만든다.** 하나의 거대한 서버로 합치지 않는다. 각 MCP는 독립 설치·실행·업데이트하며, 호스트 플러그인과 외부 MCP 서버를 분리한다. 공통화 대상은 프로토콜, 오류, 작업 상태, 객체 참조, 파일 전달 계약이다. Adobe 객체와 기능별 실행 코드는 제품별로 유지한다.

기존 후보 하나를 그대로 포크해서 모든 기능이 되는 것으로 간주하지 않는다. 설치된 버전의 API를 기준으로 새 기능 모델을 만들고, 기존 구현에서 확인한 유효한 설계만 선별한다. 원본 코드 활용 여부는 각 저장소의 라이선스와 소스 상태에 따라 결정한다.

사용자의 목표인 **현재 제품의 모든 기능 지원**을 유지한다. API가 없는 UI 기능을 목표에서 조용히 빼지 않는다. 이들 기능은 별도 구현 과제로 포함하고, 해결되지 않은 동안 전체 완성이라고 표시하지 않는다.

## 2. 이번에 실제로 조사한 범위

- 앞서 발견한 후보 **11개 저장소**를 내려받아 HEAD 커밋을 고정했다. 그중 **10개에 구현 코드가 있고**, AI Forge 공개 저장소에는 설명 문서와 스크린샷만 있다.
- 11개 저장소의 Python 파일 **337개, 91,928줄**을 정적으로 파싱하여 함수·메서드·호출·도구 등록을 색인했다. 수치는 테스트/보조 스크립트를 포함한다. 소스를 실행하거나 테스트를 돌린 수치가 아니다.
- MCP 등록 선언/YAML **408개**, 추가 브리지 operation 선언 **75개**를 추출했다. 서로 중복되는 기능이 있고, 공개 MCP 도구와 내부 command는 같은 개념이 아니다.
- 각 후보의 MCP 진입점→전송→호스트 디스패처→주요 도메인 동작을 읽어 비교했다. 전체 파일의 모든 분기를 수동 검증했다는 뜻은 아니다. 임의 Python 실행 뒤 가능한 동작 전체도 검증한 것이 아니다.
- 설치된 Painter Python 소스·JS 문서, Designer Python 래퍼, Sampler HTML API 문서를 대조했다. **API 항목 1,092개**와 별도 **클래스/enum/구조 모델 272개**를 정리했다. 함수, 속성 getter/setter, 오류 생성자, 도움 함수 등이 섞여 있으므로 이 숫자를 사용자 기능 수로 해석하지 않는다.
- 주요 기능을 **69개 기능군**으로 나눴다. 공통 8, Painter 22, Designer 21, Sampler 18이다. 실행 가능한 MCP는 아직 개발하지 않았다.

**조사 제한:** Adobe 앱을 실행하지 않았으며 실제 MCP 호출, 렌더, 베이킹, 프로젝트 변경을 하지 않았다. 따라서 이번 결과는 소스/설치 API 기반 개발 설계다. UI 전체 메뉴, 설치된 동적 노드·필터의 런타임 목록, 비공개 Forge 구현까지 파악했다고 주장하지 않는다.

## 3. 기존 설치와 달라져야 하는 점

| 대상 | 확인한 사실 | 신규 설계에 반영 |
|---|---|---|
| Painter 플러그인 | 로컬 `painter_plugin.py`가 Navelol 커밋 `494541a5` 파일과 SHA-256 일치 | 기존 9876 포트·플러그인을 식별하고 새 제품 설치 시 충돌 없이 이전 |
| Designer 플러그인 | 로컬 `sd_mcp_plugin/__init__.py`가 matthieuhuguet `93565585` 파일과 SHA-256 일치 | 기존 9881 브리지와 분리하고 사용자가 만든 재질은 유지 |
| Painter API | Python API 0.3.5, Python 3.13, PySide6 사용 소스 확인 | PySide2 고정 코드·구식 베이킹 가정을 교체 |
| Designer API | Python 3.13 및 `sd.api` 설치 소스 확인 | 15.x 노드/포트 가정을 16.0.7 런타임 정의로 대체 |
| Sampler API | Python 3.11 런타임과 PySide6 파일, `run_in_main_thread`, OpenPBR API 문서 확인 | 내부 플러그인은 Python 3.11 호환, 메인 스레드 실행 설계 |
| 기존 Codex 연결 | 앞선 조사에서 Substance 서버 등록·리스너 미확인 | 플러그인 존재와 MCP 연결 완료를 구분 |

버전 숫자가 가깝거나 `hasattr`가 성공하는 것만으로 기능 완료를 판정하지 않는다. 예를 들어 Painter의 layer duplicate와 instantiate는 내용/참조 의미가 다르고, Designer의 history transaction은 실패 시 자동 rollback을 보장하지 않는다.

## 4. 완성의 정의

완성은 도구 수나 레시피 수가 아니라 **기능 범위와 실제 결과**로 정의한다.

1. **범위 목록:** 현재 버전의 공식 API·기능 문서·실제 UI에서 확인한 모든 기능을 등록한다. 노드/필터/프리셋은 동적 카탈로그와 범용 타입 처리로 포괄한다. ‘대표 재질 79개’를 전체 노드 지원으로 계산하지 않는다.
2. **API 기능 완료:** 공식 API가 제공하는 읽기·쓰기·생성·삭제·비동기 상태가 입력/결과 스키마와 연결된다. helper/enum/색공간 변환은 대응 도메인의 지원 구성요소로 추적한다.
3. **UI 기능 완료:** 브러시, 페인트 스트로크, 일부 렌더/UI 전용 기능도 각각 실행·관찰 가능한 어댑터를 가진다. UI 접근이 없는 상태는 `blocked`이며 완료가 아니다.
4. **오류 의미:** `started`, `completed`, `partially_applied`, `outcome_unknown`, `unsupported`, `removed`를 구분한다. 실행 시간 초과 후 쓰기를 재전송하지 않는다.
5. **재현 가능한 출력:** 실제 프로젝트·그래프·레이어·텍스처·SBSAR/SSA/SPP가 요청 의미를 보존한다. 입력을 그대로 돌려주거나 도구 이름만 등록한 상태는 구현이 아니다.
6. **제품 지원 한계:** 제품에서 삭제된 기능은 `removed_in_host`로 기록한다. 이를 현 버전에서 구현했다고 말하지 않으며, 구버전/타 제품 제공은 별도 확장으로 구분한다.

권장 지원 상태: `documented_unprobed → detected_unverified → implemented_unverified → verified_on_target`. 예외 상태는 `ui_adapter_required`, `external_dependency_required`, `removed_in_host`, `blocked`다. 증거가 없는 상태 전이는 허용하지 않는다.

**API 전체를 지원하는 릴리스와 제품 전체를 지원하는 릴리스는 따로 표시한다.** 전자는 중간 납품으로 유용하지만 후자를 달성한 것으로 보고하지 않는다. 필수 기능에 `blocked`가 남아 있으면 ‘완성형’ 목표는 미완료다.

## 5. 현재 제품에서 제거되거나 불확실한 범위

| 제품 | 항목 | 현재 판단 |
|---|---|---|
| Painter | 레이어 이동/독립 복제 | 설치 Python 공개 함수에서 `move_node`, `duplicate_node`를 찾지 못했다. 기존 후보의 `alg.layers` fallback도 설치 JS 문서에 없다. 실제 UI/추가 공식 경로 조사 필요 |
| Painter | 브러시·획·패스·스큐 페인팅·Iray | 공식 API로 전 범위 제어 가능한 근거가 없다. 현재 버전 UI 어댑터 연구 필요 |
| Sampler | 3D Capture | Adobe 변경 이력에서 제거 확인. 설치 문서 `three_d_object`도 deprecated |
| Sampler | 생성형 AI | 제품에서 제거된 기능. **AI-powered Image to Material는 별개이며 설치 API에 남아 있다** |
| Sampler | USD/USDA/USDZ | 6.x 릴리스 문서의 UI 지원과 설치 Python `MaterialExportFormat` 목록이 다르다. 런타임 enum 또는 UI 경로 확인 필요 |
| Sampler | 레이어 이동/이름/블렌드 모드·모델 전환 | 일부 속성은 문서상 getter만 있다. 무조건 대입 가능한 것으로 가정하지 않는다 |
| Sampler | Captis | 기능은 제품 문서에 있으나 장치/API 접근은 미확인. 장치 없이 검증 완료 불가 |
| Designer | MDL 그래프·Iray | **16.0.0에서 제거**. 16.0.7 계획의 현재 기능으로 넣지 않는다 |
| Designer | Model graph | 과거 종료된 별도 기능. 현재 합성/함수/FX-Map/SDF 범위와 혼동하지 않는다 |

근거: [Sampler 전체 변경 이력](https://experienceleague.adobe.com/en/docs/substance-3d-sampler/using/release-notes/all-changes), [Sampler 6.0](https://experienceleague.adobe.com/en/docs/substance-3d-sampler/using/release-notes/version-6-0), [Designer MDL/Iray 종료](https://experienceleague.adobe.com/en/docs/substance-3d-designer/using/technical-issues/mdl-graph-iray-eol), [Painter 12.1](https://experienceleague.adobe.com/en/docs/substance-3d-painter/using/release-notes/version-12-1).

## 6. 실행 순서와 선행 관계

| 순서 | 작업 | 결과와 종료 조건 |
|---|---|---|
| 0 | 세 제품 capability/참조 계약 및 UI 공백 해결 가능성 조사 | 아래 제품 계획의 P2R/P5R/S4R/D5R에서 실제 구현 수단을 확정. 막히는 기능은 이유와 필요한 수단을 명시 |
| 1 | 공통 C1/C2 + Painter P1 | 앱 발견→프로젝트→객체 참조→작업 상태가 연결된 첫 실사용 수직 경로 |
| 2 | Painter P2~P4, P2R/P5R 해결 병행 | 레이어·베이크·리소스·출력이 실제로 연결된 Painter API 릴리스; UI 미완료는 별도 표시 |
| 3 | Sampler S1~S3, S4R 해결 병행 | 사진→OpenPBR 재질→필터→SBS/SBSAR/텍스처 출력까지 연결 |
| 4 | Designer D1~D4, D5R 해결 병행 | 일반 그래프→함수/FX-Map/SDF→출판까지 연결 |
| 5 | 남은 UI 어댑터 + 제품별 설치/복구 | 각 제품 전체 기능 범위에서 미구현/blocked 항목 해소 |
| 6 | 3종 교환 | Sampler 재질→Designer 편집/출판→Painter 적용/출력. 파일·색공간·물리크기·엔진 버전 보존 |

순서는 구현 난이도와 공통 기반 재사용을 고려한 제안이다. 한 제품의 API 기능이 준비되면 그 제품은 독립 납품한다. UI 연구를 끝까지 미루지 않으므로 기능 제한이 마지막에 발견되는 상황을 줄인다. 구체적 달력 일정은 UI와 Sampler export/computation 경로를 확인한 뒤 산정한다. 근거 없이 ‘몇 주면 모든 기능 완성’이라고 약속하지 않는다.

병렬 분담이 가능할 때는 Painter 도메인, Designer 도메인, Sampler 도메인, 공통 전송을 비중첩 작업으로 나눈다. 공통 계약 변경은 통합 담당자가 반영한다. 이 조사에서는 별도 subagent를 사용하지 않았다.

## 7. 문서 구성

- [01-SOURCE-REVIEW.md](01-SOURCE-REVIEW.md): 11개 후보별 실제 구조, 차이, 한계, 재사용 판단과 커밋 고정 소스 링크.
- [02-ARCHITECTURE.md](02-ARCHITECTURE.md): 독립 서버/플러그인 구조, 작업·참조·오류·복구 계약, 설치/이전.
- [03-PAINTER.md](03-PAINTER.md), [04-SAMPLER.md](04-SAMPLER.md), [05-DESIGNER.md](05-DESIGNER.md): 제품별 구현 패키지, 예시 도구 계약, 완료 조건, 미확정 기능 해결 계획.
- [feature-matrix.csv](feature-matrix.csv): 69개 기능군의 범위·경로·선행 패키지·완료 조건.
- [upstream-repositories.csv](upstream-repositories.csv): 11개 저장소 커밋/소스 규모/라이선스 파일.
- [upstream-tools.csv](upstream-tools.csv): 408개 정적 MCP 도구 등록. 등록이 동작을 보장하지 않는다.
- [upstream-extra-operations.csv](upstream-extra-operations.csv): jwang/yamahigashi의 내부 브리지 operation 75개. 공개 도구 수에 합산하지 않는다.
- [installed-api-inventory.csv](installed-api-inventory.csv): 1,092개 설치 API 문서/코드 항목과 원본 위치.
- [installed-api-models.csv](installed-api-models.csv): 272개 클래스/enum/필드 모델.
- [api-to-feature-map.csv](api-to-feature-map.csv): 1,092개 API 항목을 개발 기능군과 작업 패키지에 연결. 정적 module/symbol 분류이며 runtime 지원 판정이 아니다.

위 CSV는 계획을 구체화하기 위한 조사 산출물이다. 실행 테스트 결과나 신규 MCP 구현체가 아니다. 이번 작업은 요청한 **개발 계획 작성까지 완료**하며, 설치된 앱·플러그인·계정·Codex 설정을 변경하지 않았다.
