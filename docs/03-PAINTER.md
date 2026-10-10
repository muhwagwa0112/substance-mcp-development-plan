# Painter 12.1.5 MCP 개발 명세

목표: 현재 Painter의 프로젝트 설정부터 레이어/재질 작성, 베이킹, 페인팅, 렌더, 납품까지 하나의 독립 MCP에서 처리한다. 공식 Python API 0.3.5를 주 경로로 사용하고, 문서화된 JS와 현재 버전 UI 어댑터로 나머지를 연결한다.

## 기준 자료와 재사용 방향

설치 경로는 `C:\Program Files\Adobe\Adobe Substance 3D Painter`다. `resources/python/modules/substance_painter`의 공개 callable/accessor 363개와 `resources/javascript-doc`의 문서 member 137개를 목록화했다. dataclass/enum 입력 모델도 별도 CSV에 있다. 이 값은 도구 개수를 뜻하지 않는다.

Navelol/파생본의 기능 범위, jwang의 Qt registry·async bake, elliezu의 UID·프로젝트·shelf·recipe 모델을 참고한다. ora의 UI 코드는 Qt5/SP10 가정이 섞여 있어 그대로 복사하지 않고 필요한 기능을 현재 Qt6 구조에서 새로 조사한다. MIT 소스의 일부를 실제 차용하면 저작권 표시를 유지하고, 그 외 코드는 기본적으로 독립 구현한다.

## P1. 세션·프로젝트·텍스처셋을 먼저 연결

구현 모듈: `project_service`, `mesh_service`, `texture_set_service`, `channel_service`, `object_registry`.

| 범위 | 기반 API | 구현 내용 |
|---|---|---|
| 상태/열기/닫기/저장 | `project.is_open/is_busy/needs_saving/open/close/save/save_as/save_as_copy` | dirty 상태·기존 경로·저장 모드·callback 결과 분리 |
| 생성 | `project.create`, `Settings` | normal convention, tangent, project workflow, resolution, camera, unit scale, mesh settings, auto UV |
| 메시 교체 | `reload_mesh`, `MeshReloadingSettings` | preserve_strokes, camera, USD variant/frame/subdivision, auto unwrap 설정, job 관리 |
| 텍스처셋 | `TextureSet`, `Stack`, `UVTile` | 다중 stack, 타일별 해상도, description, mesh-map resource, active stack |
| 채널 | `Stack` 채널 API, `ChannelType/ChannelFormat` | 채널 열거·추가·삭제·편집; user channel과 OpenPBR 이름 처리 |
| 프로젝트 부가 정보 | `Metadata`, UUID, bounding box, last mesh/version | 문서 변경 감지와 참조 유효성에 활용 |

`Settings`의 실제 필드를 스키마로 반영한다. 임의의 `material_model` 필드를 추가해서 native API가 받는 것처럼 전달하지 않는다. 모델/워크플로 지정은 `ProjectWorkflow`, 템플릿 또는 검증된 현재 경로로 해석한다.

첫 수직 경로는 ‘명시된 mesh로 생성 → texture-set/stack 읽기 → 해상도/채널 수정 → spp 저장 → 재열기’다. 비동기 생성/로드를 `success`로 조기에 반환하지 않는다. 요청에 asset이 없으면 구현 시 작은 전용 샘플을 쓰고 사용자 기존 프로젝트를 실험 대상으로 삼지 않는다.

## P2. 레이어 도메인 전체

구현 모듈: `layer_tree_service`, `layer_mutation_service`, `mask_service`, `effect_service`, `selection_service`.

- Fill/Paint/Group/Instance 생성과 삭제, 중첩 트리, 부모/형제, 선택 타입, group 접힘.
- 레이어/효과 이름·가시성·opacity·blending을 채널별로 처리.
- content stack, mask stack, group substack을 별도 주소로 표현.
- layer mask 배경/활성, geometry mask mesh/UV-tile inclusion/exclusion, 새 12.1 geometry-mask parameter 객체.
- Levels/CompareMask/Filter/Generator/ColorSelection/AnchorPoint 및 지원되는 Fill/Paint effect 편집.
- 앵커 참조는 노드 이름이 아니라 UID와 source channel을 사용. 삭제/프로젝트 교체 후 stale reference 오류.

예시 계약:

```json
{
  "tool": "painter_effect_insert",
  "arguments": {
    "target": {"session": "...", "project": "...", "node_uid": 123, "revision": 8},
    "stack": "mask",
    "kind": "generator",
    "resource": {"url": "resource://..."},
    "position": {"relation": "top"},
    "parameters": {"runtime_property_id": 0.5}
  }
}
```

예시 resource/property ID는 placeholder이며 구현 시 카탈로그에서 반환된 실제 ID만 사용한다. API 타입별로 적법한 삽입 위치를 확인한다. `ScopedModification`으로 사용자 undo 항목을 묶되 예외가 자동 복구된다고 가정하지 않는다.

### P2R. 이동·복제·그룹화의 API 공백

설치 공개 Python 소스에서 기존 후보가 찾는 `duplicate_node/clone_node/move_node`는 확인되지 않았다. `instantiate()`는 공유 source를 갖는 인스턴스화이므로 독립 복제로 대체할 수 없다. Fill layer를 다시 생성하는 것은 Paint layer의 실제 stroke 내용 보존을 해결하지 못한다.

구체적인 해결 순서는 다음과 같다.

1. 현재 호스트에서 문서화된 확장 API/공식 action을 확인한다. 설치 소스와 일치하는 것만 우선 채택한다.
2. 해당 경로가 없으면 선택 UID→현재 UI selection→Qt action/control→변경된 tree/내용 관찰 경로를 구현한다.
3. 복제는 paint 내용·mask·effect·anchor·nested group·instance 관계의 복제 의미를 명시한다. UI action이 만든 새 UID를 반환한다.
4. 이름이나 좌표 추측으로 실행하지 않는다. 중복 이름, 선택 손실, 대화상자, busy 상태를 처리한다.
5. 현재 버전에서 보존 가능한 경로가 없으면 기능을 `blocked`로 유지한다. 이 상태에서 Painter 전체 완성을 선언하지 않는다.

## P3. 재질·소스·베이킹·리소스

`source_service`는 `SourceUniformColor/Bitmap/Font/Vectorial/Substance/Reference`를 구분한다. 색공간이 있는 color와 단순 float 배열을 구분하고, image inputs/outputs·active/mask output·preset·procedural parameter를 runtime property descriptor에 연결한다. 폰트의 text/spacing/alignment, vector의 artboard/scope/crop/resolution도 범위에 포함한다.

`projection_service`는 설치 모델에 있는 UV, Triplanar, Planar, Warp, Spherical, Cylindrical, UVSetToUVSet 파라미터를 각기 스키마로 표현한다. physical-size scale, UV transform, projection3D, front/depth culling, Warp depth, Mirror/Radial symmetry를 누락하지 않는다. Warp control point 편집처럼 데이터 모델 밖의 기능은 별도 UI 연구 항목으로 유지한다.

`baking_service`는 `BakingParameters.common/baker`에서 값의 이름·타입·enum·제약을 읽는다. 현재 baker 목록을 enum으로 열거하여 high-poly/cage/mesh-match/AA/skew·tile selection·linked settings를 지원한다. `bake_async/bake_selected_textures_async`와 progress/end event, StopSource 기반 cancel을 사용한다. 프로젝트 전환과 이벤트 구독 해제도 함께 처리한다.

구식 `alg.baking.bake(textureSet, maps)`에 선택 맵 인자를 덧붙여 성공할 것으로 가정하지 않는다. 먼저 native baker enable 상태를 설정하고 그 결과를 읽는다. job 시작→progress→ended 결과를 별도 응답으로 돌려준다. bake 완료와 개별 출력 map의 사용 가능 상태를 함께 확인한다.

`resource_service`는 project/session/shelf resource를 구분한다. search, import, resource children, current/outdated resource, replacement, custom preview, shelf add/remove/refresh/crawling, async modified resource reload를 포함한다. resource name과 URL/version을 분리하고 같은 이름의 다른 shelf를 혼동하지 않는다.

스마트 재질/마스크의 insert/create/export와 구조화 레이어 recipe를 실제 layer/source 서비스의 조합으로 만든다. recipe가 생성한 UID 목록을 보관하고 실패 시 삭제 가능한 부분만 복구하며, 남은 변경을 명시한다.

## P4. 출력·관찰·JS 전용 기능

| 모듈 | 지원 범위 |
|---|---|
| `export_service` | export config/preset 탐색·출력 예정 목록·출력 실행·UDIM·채널 packing·비트 깊이/색공간·리소스 프리셋·mesh export |
| `map_service` | 문서화된 `alg.mapexport` channel/converted/mesh-map 저장과 project export options; Python과 중복되는 경로는 주 경로 하나로 정리 |
| `display_service` | camera position/rotation/FOV/focal length/focus/aperture/orthographic/projection, environment, LUT, tone mapping |
| `shader_service` | 설치 JS `alg.shaders` instance·material·parameter·setParameters·shader replacement |
| `settings_service` | `alg.project.settings`와 `alg.settings` 범위를 분리한 key/value 설정. 전체 설정 clear 같은 동작은 명시 입력 |
| `ui_service` | 공식 ui mode/layout/main window, plugin UI lifecycle, 앱 내부 캡처; 일반 뷰포트/렌더 캡처의 실제 결과 확인 |
| `event_service` | project/resource/bake 등 이벤트 구독과 캐시 무효화 |

공식 JS call은 문자열 템플릿에 사용자 값을 직접 삽입하지 않는다. 고정 operation wrapper와 JSON args를 사용한다. legacy fileIO/subprocess 기능은 필요한 파일/작업 서비스의 내부 구현 또는 신뢰된 진단 확장으로 연결하고 범용 OS 실행 도구를 기본 창작 인터페이스로 노출하지 않는다.

## P5R. 전체 제품 기능을 위한 UI 계층

다음은 ‘나중에 가능하면’ 수준의 선택 부가 기능이 아니라 **전체 기능 목표의 필수 해결 과제**다.

| 기능 | 조사/구현해야 하는 계약 | 완료 판정 |
|---|---|---|
| Brush/Eraser/Clone/Smudge/Polygon Fill | 도구 선택·brush/alpha/material·size/spacing/pressure·mesh/UV coordinate·stroke stream | 의도한 채널/레이어에 실제 paint가 생성되고 재열기 후 유지 |
| stencil/projection/path | 투영 위치/카메라·path/control point·선택 상태·변경 읽기 | 조작 대상과 결과를 재식별 가능 |
| Skew painting/auto rebake | baking mode·skew stroke/input·automatic trigger·job correlation | skew 수정과 해당 bake 결과의 관계 확인 |
| Iray | mode·render setting·start/stop·completion·이미지 저장 | Qt6 현재 UI에서 결과 파일과 종료 상태 확인 |
| undo/redo 및 화면 전용 작업 | 현재 history action·대화상자·selection guard·revision update | 다른 사용자의 편집을 대상으로 잘못 undo하지 않음 |

UI 경로를 먼저 ‘한 획/한 렌더/한 복제’ 단위로 확보한 뒤 전체 파라미터를 확장한다. 가상 입력만 성공하고 결과를 읽을 수 없다면 `implemented_unverified` 이상으로 올리지 않는다. private C++ 메모리/비공개 심볼 patch는 기본 계획에 포함하지 않는다.

## Painter 납품 단위와 완료 기준

1. **P1:** 프로젝트→mesh→texture-set/channel→저장까지 끝나는 설치 가능 서버.
2. **P2/P3:** 마스크/효과/source/projection→비동기 bake→smart assets까지 연결.
3. **P4:** 정확한 export·shader·camera·resource lifecycle과 버전별 capability.
4. **P2R/P5R:** 독립 복제·이동·페인팅·Iray 등 UI 공백 해결.

대표 통합 경로는 ‘mesh import → UDIM/settings → selected maps bake → smart material + mask generator + anchor → channel/projection 조정 → output preset export → spp 저장/재열기’다. 페인팅/렌더 기능은 별도 실제 결과 경로를 가진다. 전 기능 목록의 미해결 항목이 남으면 API 릴리스로만 표기한다.

이번 계획 단계에서는 위 동작을 실행하지 않았다. 구현 완료를 위해 필요한 실기 확인 항목을 정한 것이며, 전체 회귀 실행을 기본 요구로 추가한 것은 아니다.
