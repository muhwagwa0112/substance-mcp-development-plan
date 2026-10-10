# Designer 16.0.7 MCP 개발 명세

목표: 합성 그래프에 한정하지 않고 함수 그래프, 노드별 property graph, FX-Map, Pixel Processor/SDF, 리소스·노출 파라미터·출력까지 포괄하는 독립 MCP를 만든다.

## 기준과 범위

설치된 `resources/python/sd`에서 공개 callable/accessor 458개를 목록화했다. `sd.api.sdtype*/sdvalue*`, package/resource/node/graph classes, `sbs` namespace, UI/interop manager를 포함한다. 이 수치는 사용자 기능 수가 아니다. 설치된 동적 노드·library resource의 개수는 앱에서 카탈로그를 읽기 전 확정하지 않는다.

MikeLi의 모듈 경계와 명시적인 reference/patch 설계, yamahigashi의 함수·FX-Map·타입·preview 설계, matthieuhuguet의 material recipe 구성을 참고한다. 현재 설치 plugin은 마지막 후보의 원본과 일치하지만 16.0.7 전체 기능을 제공하는 기반으로 그대로 확대하지 않는다.

MDL graph와 Iray는 Designer 16에서 제거됐다. Model graph도 과거 별도 종료 기능이므로 현재 합성/함수/SDF 범위에 섞지 않는다. [Adobe 공식 종료 안내](https://experienceleague.adobe.com/en/docs/substance-3d-designer/using/technical-issues/mdl-graph-iray-eol)

## D1. 앱·패키지·그래프·카탈로그

`host_service`, `package_service`, `graph_service`, `catalog_service`, `refs`부터 구현한다.

- package 생성/로드/언로드/저장/Save As/복사, modified 상태, dependency, metadata.
- compositing graph 생성/삭제/열기, graph type, input/output 식별자와 순서, default parent size, output-size/format/seed 관련 property.
- node definitions, loaded/standard library resource, module/graph definition manager를 읽어 실제 지원 카탈로그 구성.
- port/property의 ID, category, read-only, native type, enum values, default/annotation을 반환.
- package UID/URL, graph resource path, node ID, property category를 포함한 참조. `package_index=0`이나 graph 이름만으로 쓰기하지 않음.

그래프 종류는 이름만으로 분기하지 않고 class/definition/owner context로 결정한다. library node는 알고리즘 atomic definition ID와 같은 것으로 취급하지 않는다. `.sbsar` resource instance와 편집 가능한 `.sbs` 원본 graph를 구분한다.

첫 수직 경로는 ‘package 생성 → graph → uniform+output → 연결 → compute → 파일 출력 → SBS 저장/재열기’다. 기본 경로가 연결돼야 이후 함수/FX-Map을 같은 object/serialization 계약에 올린다.

## D2. 범용 노드·포트·값·노출 입력

핵심은 `parameter.set(float)` 하나가 아니라 native value의 의미를 유지하는 것이다.

| 유형 | 처리 원칙 |
|---|---|
| bool/int/float/double | bool을 int로 오인하지 않고 double을 float로 무조건 축소하지 않음 |
| int/float/double vector, color | 차원·필드 이름·색공간/alpha 의미 구분 |
| enum | native type ID와 value ID를 함께 사용 |
| matrix/array/struct | 구조·element type·크기·field 순서를 보존 |
| string/resource URL | 일반 문자열과 앱 리소스 참조를 구분 |
| usage | ID/name/components 등 실제 사용 의미 보존 |
| texture/custom/void | 직접 JSON 값을 가장하지 않음. output/resource handle 또는 capability 제한으로 표현 |

현재 MikeLi adapter는 `double`도 `SDValueFloat`로 만드는 분기가 있어 그대로 복사하지 않는다. 설치 `SDValueDouble` 계열을 포함한 codec을 새로 정의하고 round-trip 의미를 확인한다.

`node.create/delete/clone/move`, instance creation, connection create/remove/replace를 구현한다. 노드 복제는 값뿐 아니라 annotations, nested graph, resource reference, 필요하면 연결 재맵핑까지 계약으로 명시한다. 복제 가능한 범위를 숨기지 않는다.

포트 연결 전 source/target 존재·category·type을 읽는다. 알 수 없는 포트에 관습적인 `unique_filter_output/input1`을 넣지 않는다. 일반 합성 DAG의 cycle 검사와 함수 그래프의 iteration/loop semantics를 구분한다.

exposed inputs, input annotations(label/group/editor/range/default/enum), property inheritance, graph presets, user tags, output ordering을 지원한다. Frame/Comment/Pin과 node UI position은 논리 graph와 분리해서 저장한다. 레이아웃 변경은 연결을 건드리지 않는다.

## D3. 함수·FX-Map·Pixel Processor·SDF 및 선언적 편집

### GraphRef

```json
{
  "session": "...",
  "package": {"uid": "...", "url": "..."},
  "root_graph": "...",
  "path": [
    {"owner_node": "pixel_processor_1", "property_id": "runtime_property_id", "kind": "function"}
  ],
  "revision": 12
}
```

`property_id`는 예시 값이 아니라 runtime descriptor에서 받은 것을 사용한다. graph path를 재귀로 표현해 nested function을 전역 node ID와 혼동하지 않는다.

### 기능별 구현

- **Function:** standalone function graph, `newPropertyGraph/getPropertyGraph/deletePropertyGraph`, input/get variable, output node, typed arithmetic, 조건/iteration, referenced library function.
- **FX-Map:** owner node가 참조하는 FX graph, Quadrant/Switch/Iterate, node property function, parameter/connection/output. Python에 class가 있다는 사실만으로 단독 생성 factory가 있다고 가정하지 않는다. 실제 owner node 생성→참조 graph 접근 경로를 확인한다.
- **Pixel Processor:** 함수 입력 문맥, sampling source, 결과 타입/출력 설정. 일반 scalar function과 image output 문맥을 구분한다.
- **SDF:** 현재 설치 SDF 함수 library를 동적으로 조회하고 적법한 owner/property context에 구성한다. 미리 준비한 SDF recipe 몇 개가 전체 기능을 대체하지 않는다.
- **리소스:** bitmap/SVG/font/scene/custom/folder import/create, 링크/임베드, metadata, dependencies. source path 변경과 재로드를 명시한다.

### 선언적 GraphPatch

`validate/apply/snapshot/diff/replace`를 같은 정규화 모델에 연결한다. patch는 logical alias와 실제 native identifier를 매핑한다. 입력 검증은 서비스 내부에서 수행하며 사용자에게 강제 planning tool/approval token을 매번 요구하지 않는다.

additive patch는 생성한 node/property/connection을 추적하고 실패 시 역순 복구한다. 기존 node를 삭제/대체하거나 nested graph를 rebuild하면 before-state와 복구 가능 범위를 따로 다룬다. 복구 불가능/실패는 `partial_failure + changes_applied + recovery`로 반환한다. 성공한 일부 노드만 있는 불완전한 재질을 완료로 응답하지 않는다.

재질/heightmap/warp chain recipe는 이 primitive 서비스의 버전 있는 데이터로 구현한다. 노드 ID·포트·출력 usage를 사전에 검증한 뒤 실행한다. 라이브러리 버전이 다르면 대체 후보를 반환하며 조용히 다른 재질을 만들지 않는다.

## D4. 계산·미리보기·출판·CLI·교환

`render_service`: `SDSBSCompGraph.compute`, node output texture, `SDTexture`, graph thumbnail generator를 이용한다. compute가 동기 호출이면 API가 요구하는 thread에서 실행하고 외부에는 job을 반환한다. 이 때 호스트 자체가 잠시 막힐 수 있는 한계를 감추지 않는다. 중단 가능한 thumbnail과 중단 불가 compute를 구분한다.

`publish_service`: `SDSBSARExporter`를 이용해 saved package→SBSAR, compression, output size/pixel size/random seed 노출, icon 옵션을 제공한다. graph output usage와 metadata가 실제로 들어갔는지 확인한다. 출력 파일 존재만으로 재질 내용이 맞다고 단정하지 않는다.

`preset_service`: input preset CRUD, tags, values를 native graph와 output workflow에 연결한다. 성격이 다른 preset을 하나의 문자열 설정으로 합치지 않는다.

`color_service`: `SDColorManagementEngine`, `SDColorSpace`, material model description, graph/usage metadata를 반영한다. 파일 포맷과 bit depth, linear/data maps, normal convention, physical size를 외부 교환 계약에 포함한다.

### 선택적 CLI adapter

설치 폴더에는 `sbscooker.exe`, `sbsrender.exe`, `sbsupdater.exe`, `substance3d_baker.exe`가 존재한다. 이 사실만으로 독립 SAT 제품/API/라이선스 전체가 준비됐다고 간주하지 않는다.

구현 시 해당 배포의 공식 옵션/버전/실행 가능성을 확인한 뒤 기능별로 활성화한다. 입력은 argv 배열로 전달하고 command shell 문자열을 만들지 않는다. 종료코드·stderr·출력 파일·취소 가능성을 job과 연결한다. CLI가 unavailable이면 native graph 기능까지 꺼지지 않게 분리한다.

### Painter/Sampler 전달

`SDAppInteropMgr`의 send/resend/install/enabled/error 기능을 지원한다. host가 지원하지 않는 경우 SBS/SBSAR/texture 파일 전달 경로를 명시한다. ‘send API 호출 성공’과 수신 앱이 실제 import한 상태를 구분한다. 원본 패키지와 후속 업데이트의 관계를 추적한다.

## D5R. UI 전용 기능

`SDUIMgr`로 현재 graph editor, selected nodes, focus/open, callback, 도킹 창 등을 먼저 처리한다. 2D/3D viewer의 camera/environment/preview mesh/display mode와 dialog 기반 설정은 공식 API 가용 범위를 확인한 후 Qt action/control adapter를 구현한다.

SDF preview는 ‘그래프가 연결됨’과 ‘원하는 3D 결과가 보임’을 분리해서 관찰한다. 카메라/환경을 유지한 비교 가능한 snapshot을 제공한다. 화면 전체 screenshot만 반환하고 node output이 맞는지는 확인하지 않는 방식은 충분하지 않다.

Undo/history는 `SDHistoryUtils.newTransaction/commitTransaction`이 제공하는 묶음 의미와 UI undo/redo를 구분한다. native transaction에 rollback 메서드가 있다고 가정하지 않는다. UI undo를 복구 수단으로 쓸 때 다른 사용자의 편집이 섞이지 않았는지 revision으로 확인한다.

## 개발 순서와 완료 조건

| 단계 | 결과 |
|---|---|
| D1 | 독립 plugin/서버, package·graph·카탈로그, 기본 출력 그래프 저장 |
| D2 | 모든 확인된 native value 타입 codec, node/port CRUD, exposure/preset/frame |
| D3 | nested/function/FX-Map/Pixel Processor/SDF, resource, patch/recipe |
| D4 | compute/preview/output/SBSAR, color/material metadata, CLI 가능 범위, 3종 전달 |
| D5R | viewer·UI-only 기능과 현재 버전 lifecycle 공백 해결 |

대표 경로는 ‘새 SBS package → 합성 재질 → exposed parameter/preset → 중첩 함수/FX-Map → channel outputs → compute/preview → SBSAR → Painter/Sampler 수신’이다. 함수 타입, port, value, output usage가 잘못되면 요청 단계에서 설명 가능한 오류를 반환하고 그래프 변경 여부를 정확히 보고한다.

전체 지원 판정은 설치 카탈로그·공식 API·현재 UI 기능 목록과 대응한다. 설치된 표준 노드를 몇 가지로 제한하거나 임의 코드 실행 도구로 미구현을 덮지 않는다. 신규 노드/버전은 capability에서 발견하되 실제 미검증 상태를 유지한다.

이번 조사에서는 코드/API만 읽었고 앱 동작을 실행하지 않았다. 모든 실기 완료 조건은 향후 구현 단계에서 해당 기능을 완성하는 데 필요한 범위로 수행한다.
