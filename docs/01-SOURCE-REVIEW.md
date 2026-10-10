# 기존 MCP 11개 코드 비교

기준: 2026-10-10에 확보한 커밋. 이 문서는 소스 조사 결과이며 실제 앱 동작 판정은 아니다. 전 파일 정적 색인과 주요 실행 경로 수동 읽기를 조합했다. upstream 테스트 파일도 색인했지만 실행하지 않았다.

## 비교 요약

| 저장소 | 고정 커밋 앞 8자리 | 정적 공개 도구 등록 | 전송/앱 실행 | 신규 개발에서의 역할 |
|---|---|---:|---|---|
| Navelol/substance-painter-mcp | `494541a5` | 49 | stdio→TCP 9876→Qt queued signal | 현재 설치의 실제 원본, 기본 도메인 참고 |
| josharghhh/Substance-Paint-MCP | `dee62771` | 50 | Navelol 계열, mesh reload 추가 | 파생본 비교와 async 대기 문제 참고 |
| jwang47/substance-painter-mcp | `c4f7c10c` | 28 | stdio→TCP 60043→QtNetwork | Painter 12/API 0.3.5·비동기 bake·registry 참고 |
| elliezu/SubstancePainterMCP | `e382927c` | 79 | stdio→공식 HTTP 60041→Python/JS | 프로젝트·레이어·리소스 업무 범위 참고 |
| diffdaff/substance-painter-mcp | `23a1e372` | 10 | stdio→공식 HTTP 60041 | 작은 remote client·JS 호환 경로 참고 |
| mdanuz/SubstanceMcp | `b51f288b` | 26 | stdio→TCP 7002→Qt timer queue | 워크플로 예시만, 코드 직접 채택 보류 |
| ora233-fantaea/SP-MCP | `d3ef3d60` | 94 | stdio→HTTP 27182→Qt timer queue | UI 기능의 실제 난점·미지원 범위 조사 |
| matthieuhuguet/substance-designer-mcp | `93565585` | 29 | stdio→TCP 9881→Qt signal | 현재 설치 원본, 레시피/그래프 생성 참고 |
| MikeLi-28/Substance-3D-Designer-MCP | `69d7787c` | 29 | stdio→인증된 로컬 TCP→Qt dispatcher | 모듈 경계·명시 참조·patch·출판 설계 참고 |
| yamahigashi/dcc-mcp-substancedesigner | `6cd02051` | YAML 14 | dcc-mcp-core/gateway→TCP 9881→sd.api | 함수·FX-Map·SDF·타입·preview 범위 참고 |
| HurtzDonutStudios/ai-forge-mcp | `10aea2db` | 구현 확인 불가 | 문서상 ForgePainter/Designer/Sampler | 요구사항 비교만. 공개 서버 코드 없음 |

도구 수는 이름이 선언된 수다. 실제 성공 수·독립 기능 수·검증 수가 아니다. matthieuhuguet README의 16개 설명과 코드의 29개 등록이 다르므로 코드 기준을 사용했다. jwang은 공개 도구 외 **36개 operation**, yamahigashi는 **39개 내부 command**도 있다. 내부 command와 공개 도구를 중복 합산하지 않는다.

## 1. Navelol — 현재 설치 Painter 플러그인의 원본

[고정 소스](https://github.com/Navelol/substance-painter-mcp/tree/494541a5f49cbc26ed66b641d9df5e351c86e179)

`server.py:list_tools/call_tool → send_to_painter → painter_plugin.py:HANDLERS → run_handler_on_painter_thread → HandlerDispatcher`로 이어진다. 외부 MCP가 도구 스키마를 수동 선언하고, 내부 플러그인은 1줄 JSON 요청을 Qt queued signal로 디스패치한다. project busy 시 `execute_when_not_busy`를 사용한다. 레이어는 texture-set 이름과 layer 이름으로 찾는 경로가 많다.

좋은 부분은 기본 프로젝트·텍스처셋·채널·카메라·환경·LUT·리소스·메타데이터를 실제 API로 연결한 점이다. 이 PC의 `painter_plugin.py`는 확보한 원본과 파일 해시가 정확히 일치한다.

구체적인 공백은 [레이어 복제/이동](https://github.com/Navelol/substance-painter-mcp/blob/494541a5f49cbc26ed66b641d9df5e351c86e179/painter_plugin.py#L1720)이다. `duplicate_node/clone_node/move_node`를 탐색하고 없으면 `alg.layers`를 시도한다. 설치된 12.1.5 공개 Python 소스와 JS 문서에는 해당 경로가 확인되지 않는다. 따라서 등록된 도구를 그대로 지원 완료로 계산할 수 없다. 동명 레이어도 모호하다.

[베이크 코드](https://github.com/Navelol/substance-painter-mcp/blob/494541a5f49cbc26ed66b641d9df5e351c86e179/painter_plugin.py#L439)는 JS 우회와 맵 필터 fallback을 쓴다. 필터가 적용되지 않은 경로도 존재하며, 시작/완료를 일관된 job으로 관리하지 않는다. 현재 Python 비동기 API로 다시 작성해야 한다.

**채택:** 기능 이름/기본 흐름 참고. **교체:** 이름 기반 대상, 추정 API fallback, bake 완료 판정, 중복/취소/세션 관리. 라이선스 파일은 MIT.

## 2. josharghhh — Navelol 계열 파생 묶음

[고정 소스](https://github.com/josharghhh/Substance-Paint-MCP/tree/dee62771ce63e43863ce1ecad2c708bcf3b56a27)

`substance-painter-mcp/server.py → painter_plugin.py` 구조다. 동반 skill/reference 문서는 제품 기능 구현과 구분했다. 원본 대비 도구 등록은 mesh reload 추가로 50개다. 로컬 설치 플러그인과는 일치하지 않는다.

`handle_reload_mesh`는 공식 `reload_mesh`와 callback을 사용하지만, 디스패치된 handler 안에서 `threading.Event.wait(REQUEST_EXECUTION_TIMEOUT)`을 호출한다. 메인 스레드에서 callback 처리가 필요한 경우 UI 정체/완료 지연의 위험이 있다. 시간 초과 응답은 `success: true, status: PENDING`이므로 완료 여부를 쉽게 오해할 수 있다. 이는 정적 코드에서 확인한 구조적 위험이며 실기에서 재현했다고 주장하지 않는다.

**채택:** reload 입력 옵션과 callback 상태 모델의 소재. **교체:** 메인 스레드 blocking wait를 job start/poll로 분리. 번들 내부 플러그인 LICENSE는 MIT이며 동반 문서의 재배포 조건은 별도로 취급한다.

## 3. jwang47 — 현재 Painter API에 가까운 작은 브리지

[고정 소스](https://github.com/jwang47/substance-painter-mcp/tree/c4f7c10c05b916ededd78482d8d35c516488512a)

`src/.../server.py → bridge.py:PainterBridge.call → painter_plugin/.../server.py:BridgeServer → registry.dispatch → ops.py`다. `marshal.py`가 Adobe 객체를 JSON으로 변환한다. QtNetwork 서버가 호스트의 메인 이벤트 루프에서 요청을 처리한다. 베이크는 API 0.3.5의 async 호출과 progress/end 이벤트로 추적한다.

스마트 재질/마스크, 필터/생성기, source parameters, screenshot, export 기능을 명시한 registry가 장점이다. 공개 도구 28개와 내부 operation 36개는 구분해야 한다. `painter_call/painter_exec`로 모든 앱 기능이 구현됐다고 볼 수 없다.

[client 재시도](https://github.com/jwang47/substance-painter-mcp/blob/c4f7c10c05b916ededd78482d8d35c516488512a/src/substance_painter_mcp/bridge.py#L85)는 OSError/EOF/JSON 오류 후 한 번 재전송한다. 첫 요청이 앱에 적용되고 응답만 유실되면 중복 생성/삭제가 일어날 수 있다. request ID는 있지만 호스트의 idempotency 저장소를 의미하지 않는다. bake 상태도 하나의 전역 상태이므로 동시에 여러 작업을 명시적으로 소유하는 모델은 추가해야 한다.

**채택:** registry, typed marshal, Qt main-thread, async bake 접근. **교체/확장:** 자동 쓰기 retry, 단일 전역 job, 포괄적인 참조/권한/세션 수명주기. MIT.

## 4. elliezu — 업무 범위가 가장 넓은 API 중심 Painter 후보

[고정 소스](https://github.com/elliezu/SubstancePainterMCP/tree/e382927cc1a3ea7d4bd6e48d28403d339a4613df)

`server.py → PainterOperations(operations.py) → PainterRemote(client.py) → /run.json`으로 이어진다. 대부분의 호스트 실행 코드를 문자열로 구성하지만 사용자 값은 base64 JSON payload로 분리한다. Python 결과를 식 평가 가능한 envelope로 돌려주는 방식이 diffdaff의 print 중심 접근보다 명확하다.

프로젝트 생성 옵션, mesh reload, baker introspection, batch bake, geometry mask, UID layer reference, fill projection/source, anchor, recipe, shelf import/refresh, export profile 기능이 있다. [operations.py](https://github.com/elliezu/SubstancePainterMCP/blob/e382927cc1a3ea7d4bd6e48d28403d339a4613df/src/substance_painter_mcp/operations.py)는 약 5천 줄 규모의 중앙 모듈이므로 새 제품에서는 도메인별로 나누는 편이 적합하다.

레이어 레시피는 생성한 요소를 추적해 실패 시 삭제한다. 다만 보상 삭제의 예외를 일부 무시하므로 ‘원자적 rollback’을 일반 계약으로 가져올 수 없다. 원본 프로젝트의 모든 상태 복구를 보장하는 것도 아니다. capabilities의 `hasattr`는 존재 검사이며 runtime 성공 증거가 아니다. remote scripting을 켜는 실행 방식도 배포 조건이다.

**채택:** 기능 범위, UID/리소스 모델, 값과 코드의 분리, 작업 결과 구조. **새로 작성:** 지속 플러그인 서비스, 도메인 모듈, 부분 실패/복구 진실성, UI-only 기능. MIT.

## 5. diffdaff — 작은 remote-scripting 래퍼

[고정 소스](https://github.com/diffdaff/substance-painter-mcp/tree/23a1e3726962421d2b7412343be851f536c99747)

`sp-mcp.py → lib_remote.RemotePainter → HTTP /run.json` 경로다. 프로젝트, fill, texture import, bake, export, arbitrary script를 10개 도구로 제공한다.

`lib_remote.py`는 python/js 요청마다 고정 30초 timeout을 사용한다. 상위 `_exec_python/_exec_js`의 timeout 인자는 해당 클라이언트까지 전달되지 않는다. 사용자 문자열이 스크립트에 직접 보간되는 곳이 있고, Python print를 반환 데이터처럼 사용하는 helper도 있다. 현재 API와 결과 envelope를 다시 설계해야 한다.

README와 실제 source behavior를 같은 증거로 취급하지 않는다. 작은 원격 엔드포인트 사용 예제로는 유용하지만 완성형의 기반으로 직접 확대하면 코드문자열·오류·비동기 관리의 부채가 커진다.

**채택:** 공식 HTTP/JS 연결 개념. **교체:** 값 직렬화, timeout 전달, typed 결과와 async job. MIT.

## 6. mdanuz — 코드 실행 중심 TCP 브리지

[고정 소스](https://github.com/mdanuz/SubstanceMcp/tree/b51f288b70902edbafafa478fb194104bd4d0cdd)

`substance_painter_mcp_server.py → _sp_eval/_send_to_sp → sp_socket_plugin.py → QTimer work queue → exec`다. null terminator로 Python 코드를 전달하고 stdout을 결과로 수집한다. 26개 도구에 Pydantic 입력 모델이 있다.

`_get_qtimer()`가 실패하면 socket thread에서 직접 실행하는 fallback이 있다. 이는 Adobe API의 main-thread 계약에 맞지 않는 구조다. 일부 도구는 현재 API에서 `Stack`에 있는 채널 메서드를 `TextureSet`에서 호출한다. 예를 들어 `sp_get_texture_set_info`의 `ts.all_channels()/ts.get_channel()`은 설치 소스 구조와 불일치한다. ‘2026 대상’ 표기만으로 현재 호환성을 보장할 수 없다.

**채택:** 작업 예시와 입력 요구만 참고. **재사용 보류:** 확보한 저장소에 LICENSE 파일이 없어 코드 복제 전 조건 확인이 필요하다. 신규 구현은 공식 API를 기준으로 독립 작성한다.

## 7. ora233-fantaea — API와 화면 조작을 함께 노출

[고정 소스](https://github.com/ora233-fantaea/SP-MCP/tree/d3ef3d601eacb5ace810faf84db21359c4fc8038)

`server/sp_mcp.py → client.call → HTTP bridge.py → QTimer queue → handlers.py`다. 94개에는 레이어·베이크·source·camera뿐 아니라 Iray, 화면 캡처, mouse/key, undo/redo 등도 포함된다. timeout 이전 취소, shutdown drain, HTTP body 제한을 별도로 다룬 점은 참고할 만하다.

하지만 [bridge.py](https://github.com/ora233-fantaea/SP-MCP/blob/d3ef3d601eacb5ace810faf84db21359c4fc8038/plugin/sp_bridge/bridge.py)는 `PySide2.QtCore.QTimer`를 직접 import한다. Iray와 history handler도 PySide2·특정 Qt objectName·widget class에 의존한다. 일부 함수만 PySide6 fallback을 갖는 것으로 전체 호환성이 해결되지 않는다. 로컬 12.1.5는 PySide6를 사용하므로 그대로 설치하는 계획은 부적절하다.

UI 도구가 존재하는 것은 ‘모든 UI 동작이 현재 Painter에서 검증됐다’는 뜻이 아니다. 브러시의 좌표·압력·결과 의미와 generic mouse event를 구분해야 한다.

**채택:** API 공백 및 UI 어댑터가 필요한 기능 목록. **코드 복제는 기본안에서 제외:** 저장소 LICENSE는 AGPL-3.0이다. 이번 계획은 해당 코드를 새 MIT 모듈로 가져오는 방식이 아니라 공식 API와 독립적인 현재 UI 계약으로 새 구현을 제안한다. 재사용을 원하면 배포 조건을 별도로 결정한다.

## 8. matthieuhuguet — 현재 설치 Designer 플러그인의 원본

[고정 소스](https://github.com/matthieuhuguet/substance-designer-mcp/tree/93565585d39eb5c87403a4ee8e605f3954fed045)

`server/sd_mcp_bridge.py → 4-byte length framing → plugin/__init__.py → Qt dispatch → command handler`다. `recipes.py`, `sd_node_recipes.py`, `sd_documentation.py`가 그래프 조합과 지식 데이터를 제공한다. 로컬 plugin `__init__.py`와 파일 해시가 일치한다.

그래프/노드 CRUD, 연결, 파라미터, 출력, 자동 배치, material/heightmap recipe가 강점이다. 연결 오류나 알 수 없는 노드가 앱에 미치는 영향을 고려한 코드도 있다. 다만 일부 캐시·주석·정의는 Designer 15.x 기반이다.

[create_batch_graph](https://github.com/matthieuhuguet/substance-designer-mcp/blob/93565585d39eb5c87403a4ee8e605f3954fed045/plugin/__init__.py#L1698)는 그래프를 먼저 만들고 실패한 노드/연결을 목록에 모은다. 자동 rollback 없이 부분 그래프가 남는다. 따라서 높은 수준의 재질 생성 도구가 성공/부분 성공을 명확히 분리해야 한다. 임의 포트 기본값과 고정 지원 타입을 완전 범용으로 취급하지 않는다.

**채택:** 레시피를 별도 데이터로 두는 방식, 기본 authoring 흐름. **교체:** 16.x 동적 카탈로그, 전체 값 타입, 안정 참조, 부분 실패 계약, 함수/FX-Map/출판 범위. MIT.

## 9. MikeLi-28 — 분리된 구조와 명시적 변경 계약

[고정 소스](https://github.com/MikeLi-28/Substance-3D-Designer-MCP/tree/69d7787c572320ec8981fa5512be9429b518b495)

`src/.../tools → bridge/client → plugin bridge/server → main_thread_dispatcher → commands/executor → services → compatibility/sd16.py` 구조다. 서비스, reference, validator, serializer, compatibility가 나뉘어 있어 신규 설계의 책임 경계에 가장 가까운 사례다.

세션 토큰·loopback·bounded request, 명시적 package/graph/node 참조, typed errors, additive patch preflight/보상 삭제, bitmap import, SBSAR publication이 있다. 문서는 16.0.3 baseline이며 1.1.0 authoring 확장은 아직 실기 검증 전이라고 밝힌다.

범위는 제한적이다. `SD16Adapter.to_sd_value`가 처리하는 타입과 설치된 `sdtype*/sdvalue*` 전체를 비교해 확장해야 한다. 함수/FX-Map·전체 프리셋·viewer·동적 작업까지 완성형은 아니다. `SessionFile`의 chmod 호출을 Windows ACL 보장으로 확대 해석하지 않는다. Dispatcher는 pending timeout 취소를 처리하지만 이미 시작된 작업의 결과 추적은 추가 설계가 필요하다.

**채택:** 모듈 경계, bridge contract, stable error/reference, 명시적 patch 처리. **확장:** 전체 API 타입, nested graphs, state/job recovery, 현재 16.0.7 호환. MIT.

## 10. yamahigashi — 가장 깊은 Designer 그래프 처리 사례

[고정 소스](https://github.com/yamahigashi/dcc-mcp-substancedesigner/tree/6cd0205116f582c3bbfb5085c326ff8695a6d853)

`server.py → dcc-mcp-core skill/tools.yaml → scripts → commands.py → bridge → plugin command mixins → graph/node/nested_graph/parameters/preview`로 이어진다. 공개 도구는 YAML 14개이며 내부 plugin command는 39개다. 노드 정의 JSON·함수 계약·런타임 probe 결과 데이터가 동반된다.

함수 graph와 property graph, FX-Map rebuild/patch, node input exposure, canonical graph, graph lineage, typed value serialization, output preview/export를 별도 모듈로 처리한다. SDF/Pixel Processor 등 문맥 의존적인 함수 그래프를 단순 노드 CRUD와 구분하는 점이 중요하다. 기존 후보 중 이 부분이 가장 상세하다.

`PropertyGraphRebuildError.partial_changes` 등 부분 변경 상태가 존재하며, replace/sync는 일반적인 atomic operation이 아니다. 정적 node definition JSON이 현재 설치 카탈로그와 같다고 가정해서는 안 된다. `execute_python`은 신뢰된 임의 코드 실행이므로 세션 인증과 mutation coordination을 따로 설계한다.

패키지는 Python ≥3.13, `dcc-mcp-core>=0.17.43,<1.0.0`에 의존하며 확보한 `uv.lock`은 **0.17.48**을 가리킨다. 이 조사에서 adapter-owned 코드와 core 호출 경계를 읽었고 외부 core 전체 구현/실행까지 검증하지 않았다. 새 제품에 core/gateway를 필수 의존성으로 가져오지 않는 안을 제안한다.

**채택:** nested graph 모델, 타입/값 구분, preview와 graph change의 구조. **검토:** `pyproject.toml`은 MIT로 표기하지만 저장소에 별도 LICENSE 파일은 확인되지 않았다. 그대로 복사하기 전에 권리 표시 조건을 명확히 하고, 기본 구현은 설치 API에서 독립 작성한다. 고정 허용 노드 목록이나 강제 ‘계획→검토’ UX는 제품 기능 지원을 제한하는 장치로 가져오지 않는다.

## 11. AI Forge — 3종 지원을 표방하지만 공개 구현 없음

[고정 저장소](https://github.com/HurtzDonutStudios/ai-forge-mcp/tree/10aea2dbd7ad3a636fc52b19b81112980589b12c)

확보한 tree에는 README/INSTALL/PIPELINE/CHANGELOG, screenshots, gitignore만 있다. 실행 가능한 ForgePainter/ForgeDesigner/ForgeSampler 서버나 plugin 소스는 없다. README의 34/32/8 도구 주장을 구현 수준으로 확인할 수 없었다.

따라서 ForgeSampler 코드를 읽은 것처럼 계획하지 않는다. **Sampler는 설치된 공식 API를 기준으로 신규 설계한다.** 상용 소스가 나중에 정당하게 제공되면 그때 별도 비교할 수 있지만, 현재 신규 개발의 필수 의존성으로 두지 않는다. 문서의 SAT CLI 연계를 Sampler UI 전체 제어와 동일시하지 않는다.

## 공통적으로 새로 해결할 문제

1. 등록된 도구·hasattr·README 기능 소개를 실제 동작과 구분.
2. 원본 작업이 적용된 뒤 통신이 끊겼을 때 자동 쓰기 재시도 금지.
3. 이름/index 대신 세션·문서·revision·객체 참조 사용.
4. 메인 스레드를 기다림으로 막지 않는 bake/export/compute job.
5. 모든 enum·채널·파라미터·노드 종류를 설치 카탈로그에서 처리.
6. 부분 변경/복구 실패를 숨기지 않는 응답.
7. UI 전용 기능을 독립 module로 포함하되 현재 버전 결과가 확인되기 전 지원 완료로 계산하지 않음.
8. public exec 도구가 실제 기능 구현·권한 분리·타입 검증을 대신하지 않음.

전체 파일/도구 목록과 full SHA는 동봉 CSV를 참조한다. 이 비교는 ‘10개를 합치면 완성’이 아니라 **각 코드의 유효한 부분과 현재 버전 공백을 분리해 새 구현의 범위를 정한 결과**다.
