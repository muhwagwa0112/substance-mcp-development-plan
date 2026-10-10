# 3종 MCP 공통 설계

## 배포 단위

독립 제품명은 가칭 `substance-painter-mcp-next`, `substance-sampler-mcp-next`, `substance-designer-mcp-next`로 한다. 실제 이름은 구현 저장소를 만들 때 확정한다. 세 제품을 같은 workspace에서 개발하더라도 각각 별도 wheel/실행 진입점, 플러그인 ZIP, 설정, 로그, 버전, 설치/제거 경로를 제공한다.

```text
Codex / 다른 MCP 클라이언트
  ├─ stdio → painter-server  → Painter 전용 bridge → Python + 문서화된 JS + UI adapter
  ├─ stdio → sampler-server  → Sampler 전용 bridge → Python + QML + UI adapter
  └─ stdio → designer-server → Designer 전용 bridge→ sd.api + 선택적 CLI + UI adapter

공유: wire schema · typed results · job/ref model · 파일 교환 모델
독립: 앱 상태 · 작업 큐 · 제품 API adapter · 설치/업데이트 · capability
```

세 앱을 통합해서 호출해야만 개별 서버를 쓸 수 있게 만들지 않는다. 교환 작업은 파일과 명시적인 참조를 받아 수행한다. 선행 앱의 성공이 후행 앱의 성공을 뜻하지 않는다.

## 책임 경계

| 모듈 | 책임 |
|---|---|
| `server/tools/<domain>` | MCP 입력/출력 스키마, 사용자 기능 설명, 오류 의미 전달 |
| `server/services/<domain>` | 도메인 workflow, 여러 앱 호출이 필요한 경우 순서와 상태 관리 |
| `server/bridge_client` | 발견·인증·요청/응답 프레이밍·deadline·재연결 |
| `plugin/bridge` | 소켓 수신·검증·메인 스레드 디스패치, 도메인 로직 없음 |
| `plugin/adapters/<version>` | Adobe API 호출과 현재 버전 차이 처리 |
| `plugin/services/<domain>` | 실제 프로젝트·노드·레이어·내보내기 작업 |
| `plugin/refs`, `plugin/jobs` | 객체 유효성·문서 revision·진행중인 작업·callback cleanup |
| `ui_adapter/<product_version>` | 공식 API가 없는 기능의 관찰/조작. 버전·모드·선택 상태를 계약에 포함 |
| `installer` | 실제 사용자 Documents 경로 발견·백업·설치·설정 예시·복구 |

외부 서버에 Adobe 패키지를 pip 설치해 호스트 객체를 다루지 않는다. Adobe가 제공하는 `substance_painter`, `substance_sampler`, `sd`는 앱 내부에서만 import한다. 외부 MCP 런타임은 관리된 Python 환경을 사용하고 패키지 버전을 잠근다. 내부 플러그인에는 MCP SDK·requests 같은 불필요한 외부 의존성을 가져오지 않는다.

Painter/Designer의 확인된 내장 Python은 3.13, Sampler는 3.11이다. 공통 wire 모델은 JSON이며 plugin 공통 코드가 필요하면 Python 3.11 문법을 기준으로 한다. 제품 플러그인은 설치된 PySide6를 사용한다. Qt 앱에 다른 버전의 Qt 바인딩을 주입하지 않는다.

## Capability가 계약의 출발점

`capabilities.list/get`은 각 기능에 다음을 반환한다.

```json
{
  "id": "painter.layers.duplicate",
  "host_version": "12.1.5",
  "route": "ui_adapter_required",
  "implementation_state": "planned",
  "runtime_state": "unprobed",
  "reason": "No documented native duplicate operation identified in inspected installation",
  "input_schema_ref": "capability://painter/layers/duplicate/input"
}
```

native API 존재, MCP 구현 여부, 실제 버전 검증은 각각 별도 필드다. 전체 도구 수를 줄이려고 임의 Python 실행 한 개로 나머지 기능을 대체하지 않는다. 반대로 노드마다 수천 개 도구를 만드는 대신 `nodes.catalog`, `node.create`, `property.describe/set`으로 동적 종류를 처리한다.

MCP 도구 이름은 `painter_...`, `sampler_...`, `designer_...`로 겹치지 않게 한다. 입력 enum은 실제 호스트 카탈로그에서 얻으며 source ID와 표시 이름을 분리한다. 클래스 생성자·색 변환·enum은 해당 도메인의 입력 모델/serializer에 매핑한다.

## 전송과 실행

기본 클라이언트 전송은 stdio다. 앱 브리지는 루프백 TCP의 길이 접두 JSON 또는 동등한 검증 가능한 framing으로 설계한다. 제품별 임의 사용 가능 포트를 할당하고 세션 파일로 발견한다. 기존 9876/9881/60041/60043/27182를 강제로 재사용하지 않는다.

세션 식별자는 app/PID/start-time/random session UUID를 조합한다. 세션 파일은 현재 Windows 사용자만 읽도록 ACL을 적용하고 atomic replace로 게시한다. `chmod(0o600)`만으로 Windows 접근 제어가 끝났다고 가정하지 않는다. 토큰을 도구 출력이나 일반 로그에 포함하지 않는다. 토큰은 별도 사용자 승인 절차를 만드는 용도가 아니라 로컬 브리지가 잘못된 요청을 받지 않게 하는 구현 요소다.

네트워크 스레드는 JSON 처리와 큐잉만 한다. Adobe API는 앱의 Qt 메인 스레드에서 실행한다. Sampler는 공식 `run_in_main_thread`를 우선한다. Qt dispatcher를 생성할 수 없으면 실행을 거부한다. socket thread에서 직접 API를 호출하는 fallback은 두지 않는다.

문서별 mutation queue는 하나다. 읽기도 Adobe API가 요구하는 스레드 규칙을 따른다. bake/export/compute가 UI를 차지하면 허용된 상태 조회만 통과시키고 나머지는 queue 또는 busy로 반환한다. UI 화면을 조작할 때는 API 쓰기와 동일한 문서 잠금을 공유한다.

## 요청과 결과

요청: `protocol_version`, `session_id`, `request_id`, `operation`, `target_ref`, `expected_revision`, `args`, `deadline`.

응답: `request_id`, `status`, `data`, `job_id`, `observed_revision`, `warnings`, `error`, `changes_applied`, `recovery`.

- `success`: 요청한 동작의 완료 상태를 확인했다.
- `accepted`: 실제 완료 전이며 `job_id`를 반환한다.
- `partial_failure`: 일부 변경됐으며 변경 범위와 복구 결과를 반환한다.
- `outcome_unknown`: 앱/연결이 끊겨 실제 완료 여부가 불명이다. 성공도 실패 재실행도 단정하지 않는다.
- `unsupported`/`removed_in_host`: 기능의 구현/제품 지원 경계를 명시한다.

경고만으로 필수 단계 실패를 덮지 않는다. 예를 들어 그래프 출력 노드 생성이 실패했으면 ‘material created’로 응답하지 않는다. 파일 export도 예정 경로만 반환하지 않고 완료 callback 또는 실제 결과를 확인한다.

## 비동기 작업 계약

`queued → running → succeeded/failed/cancelled`, 필요하면 `cancelling`, `outcome_unknown` 상태를 둔다. 진행률을 제공하지 않는 API에는 `progress=null`과 단계만 반환한다. 경과시간 기반 가짜 퍼센트를 만들지 않는다.

취소는 ‘요청 취소’, ‘호스트 연산 취소’, ‘이미 수행한 변경 복원’을 구분한다. native cancellation이 없는 Designer compute는 `can_cancel=false`다. UI thread를 강제 중단하거나 앱 프로세스를 죽여 취소를 흉내 내지 않는다.

쓰기 요청은 동일 세션 내 request ID와 입력 digest로 중복을 막고, 재접속 후 job 상태를 먼저 조회한다. 앱 재시작으로 내부 ID가 소실되면 `outcome_unknown`으로 남긴다. 디스크에 유지할 것은 복구에 필요한 최소 job metadata이며 임의의 작업 보고서 묶음을 만들지 않는다. 기존 jwang client의 통신 오류 후 무조건 한 번 재전송하는 패턴은 채택하지 않는다.

Sampler `ExportController.wait_for(timeout)`은 문서상 만료 시 export를 취소한다. 따라서 상태 polling 용도로 쓰지 않는다. callback 기반 export 상태 관리가 우선이며 해당 callback threading을 실기에서 확인한 뒤 활성화한다. `wait_for_computation()` 호출 문맥도 처음부터 연구 대상으로 둔다.

## 객체 참조와 변경 충돌

- Painter: project UUID/session epoch + texture-set/stack identity + layer UID. 프로젝트 교체·재열기 때 이전 참조를 무효화한다.
- Designer: session + package UID/URL + graph URL/UID + node identifier + property ID/category. 패키지 배열 순번만으로 참조하지 않는다.
- Sampler: 공개 API에 확실한 영속 UID 근거가 부족하므로 내부 opaque handle registry를 사용한다. 프로젝트/asset/stack revision을 붙이고 변경 후 reference validity를 재평가한다. UI 이름과 layer index만으로 삭제·수정을 결정하지 않는다.

사용자가 UI에서 편집하면 캐시를 무효화한다. 공식 이벤트가 없으면 쓰기 직전 최소 구조 snapshot과 예상 revision을 비교한다. 충돌이면 조용히 다른 대상을 편집하지 않고 새 참조를 요구한다. 이를 매번 사용자의 별도 승인 토큰을 요구하는 절차로 만들지 않는다.

## 트랜잭션과 파일

Painter `ScopedModification`과 Designer history transaction은 편집 묶음에 활용한다. 그것만으로 원자적 rollback이라고 설명하지 않는다. 새 요소 추가는 생성 목록에 기반한 보상 삭제를 지원한다. 기존 객체 삭제/replace/flatten은 원래 내용 복구 가능성을 따로 평가하고, 필요한 경우 앱의 복사 저장을 이용한다. 복구가 실패하면 어떤 변경이 남았는지 반환한다.

파라미터에 사용자 경로를 Python 코드 문자열로 삽입하지 않는다. 구조화 JSON으로 전달한다. 파일명·한글 경로·공백·URL·UNC는 해당 앱 API가 지원하는 범위에서 명확히 처리한다. 덮어쓰기와 원본 저장은 입력에 명시한다. 요청된 저장을 위해 불필요한 별도 확인 화면을 매번 추가하지 않는다.

교환 데이터는 source app/version/engine, output files, material model, channel usages, color space, normal handedness, physical size/unit, resolution, UDIM을 포함한다. 이름이 같은 채널을 자동 동일시하지 않는다. SBSAR는 편집 원본 그래프를 대신하지 않으므로 편집이 필요한 파이프라인에는 SBS를 함께 유지한다.

## UI가 필요한 기능의 구현 원칙

UI 기능을 제외하는 대신 별도 제품 모듈로 구현한다. 우선 순위는 공식 API → 문서화된 JS/CLI → 앱 소유 Qt action/control → 외부 접근성/입력 어댑터다. 컨트롤 식별 근거와 현재 버전 매칭이 없는 임의 클릭을 자동 기능으로 표시하지 않는다.

연구 대상마다 ‘대상 선택/모드 설정 → 입력 → 결과 관찰 → 오류/대화상자 처리’를 완성한다. Painter 스트로크는 메시/UV·카메라·브러시·압력·좌표계가 계약에 들어가야 한다. 단순 마우스 드래그 성공을 텍스처링 성공으로 세지 않는다.

이 대화의 현재 도구는 native desktop UI 제어가 활성화되어 있지 않다. 따라서 이번 조사에서 화면 전용 기능을 조작·검증하지 않았다. 향후 구현은 플러그인 내부 UI 어댑터의 실제 가용성 또는 허용된 native 제어 수단이 필요하다. 이 제한은 계획의 미확정 조건이지 제품 기능을 삭제할 이유가 아니다.

## 설치와 이전

Windows Known Folder에서 Documents 실제 위치를 얻는다. 이 PC에는 과거 OneDrive 문서 경로가 Sampler 설정/캐시에 남아 있어 고정 문자열 경로는 적합하지 않다. 기존 Painter startup, 기존 Designer plugin, 플러그인 설정을 발견하고 해당 파일만 백업한다. 사용자 재질·프로젝트·계정 데이터는 설치 대상과 분리한다.

신규 플러그인을 별도 이름으로 배치하고 연결 확인 후 기존 플러그인 자동시작 중복을 해소하는 migration을 제공한다. 사용자 Codex config에는 요청된 서버 항목만 추가/수정한다. 모델·reasoning·서비스 계층·sandbox 설정은 바꾸지 않는다. uninstall은 해당 설치가 만든 파일만 제거하며 이전 플러그인 복원을 제공한다.

## 구현 시 필요한 확인의 범위

이번 계획 단계에서 테스트/앱 실행은 하지 않았다. 구현 단계에는 각 기능의 실제 호스트 동작을 확인하는 최소한의 연결·변경·결과 읽기 경로가 필요하다. mock 성공만으로 완료를 표시하지 않는다. 특히 비동기 완료, 삭제/참조 무효화, 프레임 분할, 중복 쓰기, 파일 export 등 코드만으로 결론이 안 나는 경계에 집중한다.

전체 회귀·전 저장소 lint·새로운 대규모 테스트 스위트는 기본 단계로 넣지 않는다. 이미 확인한 결과는 관련 코드나 호스트가 바뀐 경우에만 다시 확인한다. 사용자가 실행을 금지하면 해당 항목은 정적 구현 상태로 남기고 호환 검증을 주장하지 않는다.
