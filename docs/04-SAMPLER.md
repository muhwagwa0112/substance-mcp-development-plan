# Sampler 6.0.4 MCP 개발 명세

목표: 사진/텍스처 입력부터 OpenPBR/ASM 재질 생성, 레이어·필터·파라미터 편집, 실제 material/texture 출력까지 독립 MCP로 제공한다. 현재 제품의 UI 전용 기능도 최종 범위에 유지한다.

## 코드 기반과 제약

확인한 ForgeSampler 공개 저장소에는 서버 코드가 없다. 따라서 타사 구현을 포크하는 계획이 아니라 **설치된 공식 Python API를 기준으로 신규 작성**한다.

설치 문서는 `C:\Program Files\Adobe\Adobe Substance 3D Sampler\Resources\pythonapi-doc\html`에 있다. anchored entry 104개와 표에만 문서화된 member 30개를 정리했다. 합계 134개에는 클래스/enum/속성이 포함되며 ‘134개 기능’이 아니다. 내장 Python은 3.11이고 PySide6 파일이 설치돼 있다.

공식 plugin 가이드는 Python+QML 구성을 설명하지만 예제에는 구버전 PySide2 코드가 남아 있다. 실제 6.0.4 환경에 맞게 `run_in_main_thread`와 PySide6를 사용해 새로 작성한다. [Adobe plugin 구조 문서](https://experienceleague.adobe.com/en/docs/substance-3d-sampler/using/scripting-and-development/create-a-plugin-with-python-and-qml)

## S0. 현 버전 기능의 정확한 범위

- 3D Capture는 제거된 기능이다. 과거 `open_3d_capture`나 deprecated `AssetType.three_d_object` 이름이 보이더라도 현재 지원으로 노출하지 않는다.
- 생성형 AI 기능 제거와 `ImageImportOption.image_to_material_AI_powered`를 혼동하지 않는다. 후자는 설치 API에 문서화되어 있으므로 사진→재질 경로에 포함한다.
- environment-light asset type은 deprecated지만 일부 HDR import enum은 남아 있다. 이 불일치는 현재 실행 가능 여부를 확인하기 전 `legacy_unprobed`로 둔다.
- OpenPBR/ASM, predefined material templates, 채널별 filter targeting은 현재 기능의 핵심이다.

근거: [Sampler 변경 이력](https://experienceleague.adobe.com/en/docs/substance-3d-sampler/using/release-notes/all-changes), [6.0 기능/변경 사항](https://experienceleague.adobe.com/en/docs/substance-3d-sampler/using/release-notes/version-6-0), 설치된 AssetType/ImageImportOption/MaterialModel 문서.

## S1. 플러그인·프로젝트·에셋

구성: `SamplerBridge.py`, `SamplerBridge.qml`, icon/config, 내부 `bridge/services/adapters/jobs/refs` 패키지와 외부 `sampler-server`.

QML 패널에는 연결 상태·앱 버전·현재 작업·최근 오류·연결 활성/비활성만 둔다. 패널 visibility와 bridge lifetime을 결합하면 패널이 닫힐 때 작업이 끊길 수 있으므로 실제 lifecycle을 확인하고 별도 소유 객체로 분리한다. 앱 시작 시 로딩/사용자 enable 방식도 실제 Plugin 설정 동작에 맞춘다.

| 서비스 | API와 범위 |
|---|---|
| `project_service` | create/open/save/save_as/get_project_path, 프로젝트 교체 후 ref epoch 갱신 |
| `asset_service` | get_project_assets/get_selected_asset/select_asset/delete_asset, asset name/resolution |
| `material_service` | create_asset의 모델+usages, preset, model+PredefinedPreset overloads |
| `catalog_service` | get_filters/get_materials/get_texture_generators/get_preset/get_export_presets/import_resources |

`create_asset` overload를 하나의 상호배타적인 tagged input으로 표현한다. 사용자가 model+usages와 preset 방식을 섞으면 조용히 일부 옵션을 버리지 않는다. 기본 재질 외 Anisotropy/Coating/Fuzz/Subsurface/Transparent 등의 설치 predefined preset을 동적 enum으로 제공한다.

중요한 문서/쓰기 공백: 공개 문서에서 project close·dirty와 영속 object UID를 충분히 확인하지 못했다. 이들을 존재하는 API처럼 만들지 않는다. project 교체 전 현재 문서 보존은 확인된 저장/복사 방식 또는 명시한 UI 어댑터로 처리한다. 임시 파일 복사와 활성 문서 경로 변경의 의미도 구분한다.

## S2. 입력·레이어·동적 파라미터

### 입력

`Asset.import_images`는 B2M/AI-powered/multiangle/bitmap/as_channels 등 실제 ImageImportOption을 받는다. 문서상 현재 asset이 비어 있지 않으면 import option이 무시될 수 있으므로, 고수준 ‘사진→AI 재질 생성’ 도구는 빈 asset을 명시적으로 생성하고 실행한다.

`Asset.import_textures`는 `{usage: absolute_file_path}`를 받는다. `ImageResolutionOptions`의 document resolution, policy, crop, upscale와 physical-size 자동/수동 설정을 함께 표현한다. 색공간·normal convention은 asset/filter의 실제 제공 속성에서 설정 가능한지 확인하고 외부에서 있다고 가정하지 않는다.

### 레이어

`get_layers`, `insert_filter`, `insert_material`, `remove_layer`, `replace_by_filter/material`, `apply_preset/reset_default_values`를 연결한다. 레이어 position 0은 아래쪽이다. `insert_above`를 명시적으로 처리한다.

`Layer.name/position/blend_mode`는 설치 문서에서 getter로 표시된다. 직접 대입 방식의 rename/move/set-blend 도구를 native라고 가정하지 않는다. 이에 해당하는 UI 기능은 S4R에서 해결한다. 삭제 후 동일 index가 다른 layer가 되는 상황을 막기 위해 handle+stack revision을 사용한다.

### 파라미터와 채널

`Parameter`에 대해 identifier, label, type, min/max/default/value, widget_type, visible, enum_values/value_labels를 읽는다. bool/int/float/vector/color/enum/path/resource처럼 값의 의미를 나누고 타입/차원/범위를 검사한다. nested texture generator의 `texture_generator_parameters`도 재귀 모델로 표현한다.

`expose/unexpose/reset`와 Layer preset 적용을 지원한다. layer parameter와 blend parameter의 namespace를 분리한다. `applies_to`, `blend_applies_to`, `applied_channels`, `output_usages`, `update_image_output_usage`를 통해 6.x의 채널별 편집을 구현한다. 비재질 레이어의 blend 조작처럼 문서상 no-op인 호출은 요청이 수행됐다고 반환하지 않는다.

Metadata의 이름/author/category/tags/description/custom metadata/physical size와 asset channel activate/deactivate도 포함한다.

## S3. 계산·export·batch

Sampler의 핵심 기술 과제는 완료/취소 판정이다.

| 항목 | 확인한 API | 설계 |
|---|---|---|
| 계산 완료 | `wait_for_computation()` | blocking 함수의 안전한 호출 문맥과 UI 재진입을 작은 실기 경로로 확인. 무조건 background thread 호출하거나 main thread에서 기다리지 않음 |
| 캐시 | `clear_render_cache()` | 명시된 operation으로 제공; 일반 작업마다 캐시를 비우지 않음 |
| export 시작 | `Asset.export_material`/기존 `export` | current enum과 대상별 옵션을 타입화 |
| 완료/실패/취소 | `ExportController.on_finished/on_failed/on_canceled/cancel` | job별 controller를 보유하고 terminal callback까지 lifetime 유지 |
| 제한 시간 | `ExportController.wait_for` | 만료하면 취소한다는 문서 의미를 유지. polling용 사용 금지 |
| flatten | `Layer.flatten`, `Asset.flatten` | 파괴 범위 명시. native undo/rollback을 보장하지 않음 |

내보내기 옵션은 preset, channels, file format, material type(standard/decal/atlas), width/height, physical ratio, subfolder, overwrite를 포함한다. 설치 문서가 명시한 SBSAR/SBS/EXR/PNG/JPG/TGA/TIF를 기본 대상으로 한다. `export`와 `export_material`의 현재/deprecated 차이는 실제 signature와 경고에 따라 adapter로 정리한다.

고수준 `sampler_batch_materials`는 파일별 독립 asset/job/result를 만든다. 순차 생성→import→filter recipe→parameters→compute→export→save 흐름을 조합한다. 중간 실패하면 나머지 항목 처리 정책을 입력으로 받고, 이미 성공한 파일을 무조건 재처리하지 않는다.

예시 계약:

```json
{
  "tool": "sampler_material_from_images",
  "arguments": {
    "images": ["C:/assets/brick/photo.png"],
    "asset_name": "brick_A",
    "model": "openpbr",
    "import_mode": "image_to_material_AI_powered",
    "physical_size": {"width": 0.4, "height": 0.4, "unit": "m"},
    "resolution": {"width": 2048, "height": 2048}
  }
}
```

외부 계약의 단위를 m로 설정한 예시다. adapter는 설치 API가 기대하는 단위를 확인해 변환하며, 단위를 추측해서 그대로 전달하지 않는다. 결과는 `accepted + job_id`이며 완성된 material handle과 channels는 완료 후 반환한다.

## S4R. API 바깥의 현재 기능도 완성 범위에 포함

| 기능 | 해결 작업 | 완료 조건 |
|---|---|---|
| 이동·복제·이름·blend mode·모델 전환 | getter-only 문서와 실제 runtime 쓰기 가능성을 비교, 없으면 Qt/QML action adapter | 기존 레이어 정보와 결과를 손실 없이 보존 |
| USD/USDA/USDZ export | 6.x UI 기능과 API enum 간 차이 확인, 공식 경로 우선·없으면 export dialog adapter | 실제 출력과 참조 텍스처 경로 확인 |
| 2D/3D view·mesh·camera·light·snapshot | 앱 소유 QML/Qt control 관찰과 현재 상태 모델 확보 | target view/state와 생성 이미지 확인 |
| clone stamp·paint mask·crop/tiling wizard | 입력 좌표계·source/target layer·도구 상태 및 결과 읽기 | 조작 이벤트 전달을 넘어 asset 결과가 보존 |
| undo/redo·project close·dirty | 현재 UI action과 문서 상태 관찰 경로 | 미저장 작업 손실 없이 상태 전환 |
| HP Z Captis | 공식 integration/device API 또는 UI 경로 확인, 실제 장치 접근 확보 | capture/ROI/focus/calibration 결과를 material과 연결 |
| legacy HDR/environment | 6.0.4의 실제 가용성을 먼저 확인 | 제거/legacy/현재 기능을 정확히 구분 |

Captis 장치 및 UI 접근 경로는 현재 확보되지 않았다. 구형 `.ssa` 호환과 환경 자산 처리도 API enum 이름만으로 지원 완료를 판정하지 않는다. Adobe에서 제거한 cloud generation을 MCP가 되살릴 수 있다고 제안하지 않는다.

## 납품 순서

1. **S1:** 독립 bridge/plugin·project·catalog·OpenPBR asset 생성.
2. **S2:** image/texture import→filter/material→typed parameters→채널/메타데이터.
3. **S3:** completion/cancel이 정확한 export와 사진 일괄 처리, SSA 저장/재열기.
4. **S4R:** 현재 UI 기능 및 장치 연동 공백 해결.

대표 통합 경로는 ‘사진 입력 → AI-powered material → tiling/보정 필터 → 물리크기/채널 → SBS/SBSAR와 PBR texture → SSA 저장/재열기’다. SBS를 Designer에 넘겨 편집하는 경우 출력이 의도한 형태로 열리는지도 후행 단계에서 확인한다. 출력 SBSAR만으로 원본 레이어/절차 편집을 그대로 재현한다고 약속하지 않는다.

계획 단계에서는 이 경로를 실행하지 않았으며 실제 완료 상태는 모두 미검증이다.
