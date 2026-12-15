# Substance MCP Next

<p align="center">
  <strong>If Substance MCP Next saves you time, consider supporting its continued development, testing, and maintenance.</strong>
</p>

<p align="center">
  <a href="https://ko-fi.com/muhwagwa0112">
    <img src="docs/assets/kofi-support-red.png"
         alt="Support Muhwagwa0112 on Ko-fi"
         width="420">
  </a>
</p>

Painter, Sampler, Designer 각각의 독립 stdio MCP 서버와 앱 내부 플러그인입니다. Adobe API는 해당 앱의 Python/Qt 메인 스레드에서 실행합니다. 외부 Python 환경과 앱 내장 Python 환경은 분리됩니다.

전체 범위는 [종합 개발 계획](docs/00-MASTER-PLAN.md)([초기 커밋 기준](https://github.com/muhwagwa0112/substance-mcp-development-plan/tree/254ba75dced1e0c677eaf028ec9b2cd210db6110))의 69개 기능군이며, 2026-11-15 검수된 [코드 수정 명세](docs/substance-implementation-ready.md)와 2026-12-14 감사 수정 및 최신 호스트(Painter 12.2.1 · Sampler 6.1.0.0 · Designer 16.1.0) 호환성 확장이 반영돼 있습니다. 도구 목록의 존재는 전체 계획의 완료를 뜻하지 않습니다. `capabilities`의 기능별 상태와 실제 실행 결과를 함께 확인하세요.

| 제품 | 실행 중 확인한 버전 | 외부 진입점 | 호스트 설치 위치 |
|---|---|---|---|
| Painter | 12.1.5 | `python -m painter_mcp.server` | Documents/Adobe/Adobe Substance 3D Painter/python/plugins |
| Sampler | 6.0.4.0 | `python -m sampler_mcp.server` | 네이티브 `pluginsPath`/MCPNext, 기본 Documents/Adobe/Adobe Substance 3D Sampler/plugins/MCPNext |
| Designer | 16.0.7 | `python -m designer_mcp.server` | Documents/Adobe/Adobe Substance 3D Designer/python/sduserplugins/substance_designer_mcp_next |

2026-10-26 실행 상태에서 설치된 Painter는 12.2.0을 보고했습니다. 위 12.1.5는 기존 UI 동작 확인 버전입니다. Warp·Iray·이력·레이어 UI 탐색/메뉴·WelcomeScreen·뷰포트 표시 선택 도구는 기존 12.1.5 제한을 `host_versions`에도 선언합니다. `painter_capabilities.operations[].host_compatibility`의 `unsupported_host_version`은 현재 버전에서 해당 경로가 거부됨을 뜻하며, `profile_version_match`도 개별 실행 성공을 뜻하지 않습니다. `not_declared`는 버전 호환 보증이 아닙니다. 선언된 버전이 다르면 편집 처리 전에 `ui_version_unprobed`, `changes_applied:false`로 거부합니다. 실제 12.2.0의 닫힌 문서 상태에서 뷰포트 표시 변경 요청이 리비전 0을 유지하며 이 결과로 거부되는 것을 확인했습니다. 12.2.0의 편집 기능 전체가 검증됐다는 의미는 아닙니다.

Sampler와 Designer를 소스에서 설치할 때는 다음 명령을 사용합니다. `--codex-config`는 지정한 파일에 해당 제품의 MCP 항목만 추가하며, 기존 항목은 보존합니다.

```powershell
uv sync --locked
uv run python -m sampler_mcp.install --codex-config "$env:USERPROFILE/.codex/config.toml"
uv run python -m designer_mcp.install --codex-config "$env:USERPROFILE/.codex/config.toml"
uv run python -m sampler_mcp.launch
uv run python -m designer_mcp.launch
```

제품별 배포 메타데이터는 `products/common`, `products/sampler`, `products/designer`에 있습니다. 배포 시 common wheel과 선택한 제품 wheel을 같은 환경에 설치합니다. 앱 호스트에는 MCP SDK를 설치하지 않습니다. 설치기는 자체 파일을 백업하며, `--uninstall <PLUGIN_ROOT>`는 설치 당시 해시와 일치하는 자체 파일만 제거합니다. `--restore-backup <PLUGIN_ROOT> <BACKUP>`으로 해당 플러그인 내부 파일을 복원할 수 있습니다. Codex 설정 백업은 자동으로 덮어쓰지 않습니다.

Sampler 설치·실행·활성화는 `userSettings.json`의 실제 존재하는 `pluginsPath`를 따릅니다. 백업 복원은 소유권이 그대로인 자체 네이티브 등록 항목도 복구하며 다른 플러그인 항목은 유지합니다. 복원 전 현재 파일을 다시 백업합니다. `pluginsPath`가 사라진 폴더를 가리켜 플러그인을 발견하지 못하면, Sampler를 정상 종료한 뒤 `python -m sampler_mcp.install --repair-plugin-path`를 사용할 수 있습니다. 기존 폴더가 실제로 없을 때만 해당 필드 하나를 설치된 Documents 경로로 바꾸며 원본 설정을 백업합니다. 존재하는 사용자 지정 경로는 보존합니다.

Sampler 시작은 노출된 GUI 창과 메인 이벤트 루프를 확인한 후 연결을 생성합니다. 홈 화면에서는 프로젝트 에셋을 조회하지 않습니다. `sampler-startup.log`는 고정된 초기화 단계와 네이티브 호출 이름만 기록하며, 세션 토큰이나 요청 인수는 기록하지 않습니다. 비활성화된 설치는 재설치해도 비활성 상태를 유지합니다. `python -m sampler_mcp.install --set-enabled true` 또는 `false`로 자체 등록만 변경하며, 적용 시점은 다음 네이티브 플러그인 로드입니다.

Sampler 6.0.4의 비활성 asset 해상도 getter는 편집 없이도 0·256·2048로 달라지는 값이 관찰됐습니다. 따라서 `document_resolution`은 화면에서 선택된 asset임이 확인될 때만 읽으며, 나머지는 `null`과 `resolution_state: unconfirmed_requires_selected_asset`로 반환합니다. 해상도가 필요하면 해당 asset을 선택한 뒤 다시 조회하세요. 비활성 asset의 불안정한 해상도 값은 문서 버전 비교에서 제외하지만, 이름·모델·레이어 구조 및 선택된 asset의 해상도 비교는 유지합니다. 플러그인 갱신 중 `plugins.json` 접근이 거부되면 저장 후 Sampler를 정상 종료한 상태에서 설치하세요. 등록 파일은 호스트 파일을 교체하기 전에 읽을 수 있는지 확인합니다.

`sampler_bridge_reload`와 `designer_bridge_reload`는 작업이 없는 상태에서 정해진 설치 모듈만 다시 불러옵니다. 네이티브 문서는 유지되지만 세션과 참조는 만료됩니다. 연결이 유실된 쓰기는 재전송하지 말고 `request_get`, 작업 상태 및 문서를 먼저 조회하세요. Sampler의 공개 API에서 dirty 상태를 확인할 수 없는 경우 `null`을 반환하며, 프로젝트 교체에는 명시적인 보존 선택이 필요합니다.

Sampler 6.0.4의 공개 `create_project`는 초기 재질이 없는 유효하지 않은 문서를 만든 뒤 네이티브 크래시가 발생한 사례가 있어 `sampler_project_create`와 헤더만으로 복구하는 경로를 입력 전에 거부합니다. 대신 실제 Custom Project 페이지의 이름·폴더를 설정한 뒤 관찰된 Create 버튼을 `sampler_ui_project_begin`에 전달합니다. 이 단계는 New Material 창 열기만 확인합니다. 기본 모델이 다르면 `sampler_ui_project_material_model`로 Adobe Standard Material을 선택하고, 실제 재질명과 Create 버튼을 `sampler_ui_project_finish`에 전달합니다. 마지막 단계는 활성 경로·안정된 비어 있지 않은 SSA 파일·프로젝트 헤더·초기 재질 한 개가 일치해야 성공합니다. 기존 문서는 먼저 저장하고 교체에 `discard_current:true`를 명시해야 합니다. 생성 중 브리지/앱을 재시작하면 소유 의도가 만료되므로 자동 재전송하지 않습니다. 2026-11-09 실제 MCP begin/finish로 `samples/output/sampler-project-mcp-native-20261109.ssa`를 생성·저장했고 기본 ASM 재질 한 개를 확인했습니다. 다른 문서를 거친 재열기는 활성 경로와 헤더까지 확인했지만 이후 get_project_assets가 반환되지 않아 재열기 후 자산 조회는 미확인입니다. Custom Project 탭의 QTest/posted Qt 클릭은 두 경로 모두 전환 직후 네이티브 충돌이 재현돼 6.0.4에서 입력 전에 거부합니다. 해당 탭은 실제 Windows UI로 선택해야 합니다.

`sampler_batch_resume`은 종료된 배치의 `not_started` 항목을 같은 세션·문서에서 새 배치로 이어서 실행합니다. `batch_id`와 선택적 `indices`를 받으며 생략하면 아직 재개하지 않은 미시작 항목을 선택합니다. 입력과 출력 경로를 다시 검사하고, 원본 항목의 `resumed_batch_id` 및 새 배치의 `resumed_from`으로 관계를 반환합니다. 성공·실패·취소된 개별 작업을 재실행하지 않으며, 원본 배치의 결과가 불명이거나 정리에 실패했으면 재개를 거부합니다. 플러그인 재시작·문서 교체 후에는 새 입력을 명시해야 합니다. Sampler 6.0.4에서 첫 항목의 이름 충돌 실패 후 미시작 두 번째 항목만 새 배치로 재개되는 것을 확인했습니다. 원본 실패 작업은 재실행되지 않았으며 부모·자식 배치 관계가 보존됐습니다.

`sampler_batch_photo_directory`는 절대 경로 `directory`의 사진을 파일명 순으로 읽어 사진 하나당 독립 재질을 만드는 기존 배치 실행기에 연결합니다. 하위 폴더는 탐색하지 않습니다. 기본 확장자는 `png`, `jpg`, `jpeg`이고 `extensions`로 지정할 수 있습니다. 기본 256장, 최대 1024장까지 `max_items`로 지정하며 초과하면 일부만 실행하지 않고 시작 전에 거부합니다. `template`에는 공통 생성 옵션·파라미터·레시피·채널·출력 옵션을 넣습니다. 재질명과 출력명은 각 파일명에서 확장자를 뺀 이름을 사용하므로 대소문자만 다른 이름이나 확장자만 다른 동명 사진도 시작 전에 거부합니다. `metadata.name`, `exports[].name` 및 개별 `save_path`는 이 폴더 도구에 넣지 않습니다. 각 배치 항목의 `source_image`로 원본 사진을 추적하며 미시작 항목은 위 재개 도구를 사용합니다. 확장자 일치만으로 네이티브 디코딩 지원을 보장하지 않습니다. Sampler 6.0.4에서 PNG 한 장을 B2M 방식의 독립 재질로 생성하고 PNG 6개 채널을 출력하는 경로를 확인했습니다. 다수 사진·모든 확장자·취소 경로 전체의 검증을 뜻하지 않습니다.

Sampler의 이름 편집은 `sampler_ui_layer_rename_open` 작업 결과의 `editor.ref`와 최신 `layer.ref`를 다음 `sampler_ui_layer_rename`에 전달합니다. 실행 취소·다시 실행은 `sampler_ui_history_state`로 현재 구조 또는 파라미터 값을 읽고, `sampler_ui_history_menu_open`이 반환한 전용 메뉴 항목 참조를 사용합니다. 일반 `ui_observe` 참조는 메뉴 소속 증거가 없어 이력 명령에 사용할 수 없습니다. `sampler_ui_history`에는 서로 다른 `witness.before`와 `witness.after`를 명시하며, 실제 네이티브 상태가 기대값과 일치해야 작업이 성공합니다. Sampler 6.0.4에서 이름 변경의 다시 실행과 실행 취소, 두 레이어 구조 복원을 확인했습니다. 이는 다른 이력 작업 전체의 검증을 뜻하지 않습니다.

Sampler 레이어 복제는 `sampler_ui_layer_menu_open` 결과의 `controls.Duplicate.ref`와 최신 `layer.ref`를 `sampler_ui_layer_duplicate`에 전달합니다. 메뉴 참조에는 호스트에서 확인한 원본 레이어 연결이 포함되므로 다른 레이어나 일반 관찰 참조로 대체할 수 없습니다. 선택적인 `independent_edit`는 복사본의 지정 파라미터만 한 번 변경하고 원본 값의 보존을 확인합니다. Image to Material (B2M) 복제에서 원본 `surface_size:100`, 복사본 `surface_size:125`를 확인했으며, 이 결과는 해당 파라미터의 독립성을 증명합니다. 전체 파라미터·렌더 결과의 독립성으로 확대 해석하지 않습니다.

Sampler의 ASM→OpenPBR 변환은 채널 설정의 모델 선택과 네이티브 경고 확인을 분리합니다. Sampler 6.0.4에서 작업용 빈 ASM 재질의 경고 확인 후 UI 모델·채널 변경은 관찰했지만, 직후 SDK `get_project_assets()` 호출이 반환되지 않았습니다. 확인 도구는 이 자동 SDK 조회를 수행하지 않고 경고가 닫힌 경우에도 `outcome_unknown`을 반환합니다. UI를 확인하고 앱에서 저장·재열기한 뒤 네이티브 모델을 조회해야 하며, 변환을 자동 재실행하면 안 됩니다. 작업용 빈 ASM 재질에서 경고 확인→네이티브 UI 저장→SSA 재열기 후 SDK `material_model:openpbr`를 확인했으며, 프로젝트의 자산 6개가 유지됐습니다. 기존 레이어의 채널 의미 보존은 아직 검증되지 않았습니다. 변환 직후 자산 조회는 `native_ui_edit_requires_reopen`으로 거부하며, 확인된 프로젝트 재열기·새 문서 생성 후 해제합니다. 플러그인 리로드만으로 이 보호 상태를 해제하지 않습니다.

Sampler의 `sampler_ui_layer_move`는 관찰된 평면 형제 레이어의 고정 공개 QML 신호로 순서를 바꿉니다. 직후 SDK 조회가 멈춘 사례 때문에 `outcome_unknown`으로 남기고, 네이티브 UI 저장→동일 파일 재열기→`sampler_ui_layer_move_verify`로 구조·파라미터·채널·프리셋·블렌드 모드를 비교합니다. 기대값은 소유 브리지 재로드에서는 유지되지만 앱 재시작에서는 유지되지 않습니다. B2M 두 필터의 아래로 이동 후 재열기에서는 전체 기대값과 100/125가 일치했습니다. 반대 방향 복원 후에는 이미지 입력의 적용 `opacity` 채널이 사라져 검증이 실패했고, 공식 채널 설정과 알파 파라미터 재설정도 이를 복구하지 못했습니다. 이동하지 않고 별도 저장·재열기만 한 대조 파일에서는 해당 채널이 유지됐습니다. 따라서 이미지 입력이 `opacity`를 적용하는 스택은 이동 전에 거부합니다. 검사 항목을 제거해 성공으로 처리하지 않으며, 일반 무손실 이동 완료를 주장하지 않습니다. `sampler_layer_channels`도 네이티브 반환값만으로 성공하지 않고 실제 적용 채널을 확인합니다.

Sampler/Designer 실행기는 브리지 세션이 없어도 같은 실행 파일의 기존 Windows 프로세스가 남아 있으면 새 인스턴스를 시작하지 않습니다. `already_running`, `pids`, `launch_requested:false`를 반환하며, 같은 이름의 프로세스 경로를 확인할 권한이 없으면 실행을 차단합니다. 종료 중 세션 파일만 사라진 상태도 중복 실행 사유로 사용하지 않습니다. 동시에 다른 프로세스가 실행되는 경쟁까지 원자적으로 방지하는 기능은 아닙니다.

Sampler/Designer의 기존 소유 설치에서 Python 모듈만 갱신하려면 `python -m sampler_mcp.install --code-only` 또는 Designer 대응 명령을 사용합니다. 기존 설치 manifest의 제품·경로를 확인하고 모듈을 백업·갱신하며, 네이티브 등록 파일·loader·활성화·Codex 설정은 변경하지 않습니다. 초기 설치나 등록 복구를 대신하지 않으며 결과에 `registration_checked:false`를 반환합니다. 갱신 후 브리지 재로드가 필요합니다. 실행 중 Sampler의 등록 파일 잠금 때문에 전체 설치가 중간 실패했던 경우에도 이 모드의 모듈 갱신은 실제 성공했습니다.

Sampler enum 검증은 설치 API의 `enum_values` 목록을 기준으로 합니다. Crop의 Filtering은 `Nearest=1`을 제공하면서 숫자 최대값은 0으로 보고하므로, enum에 별도 숫자 범위를 중복 적용하지 않습니다. 실제 `Nearest=1` 설정·읽기를 확인했습니다. 임의 enum 값의 허용을 뜻하지 않습니다.

텍스처 가져오기는 새 이미지 레이어를 실제 이름으로 식별한 뒤 `update_image_output_usage`로 요청한 usage를 연결합니다. 파일 stem이 중복되면 입력 전에 거부하고, 대상이 모호하거나 요청 usage가 실제 출력 집합에 없으면 부분 실패로 남깁니다. `texture_usage_binding`은 레이어 출력 집합 확인이며 다중 이미지의 독립 usage getter를 주장하지 않습니다. 6.0.4에서 네이티브 `import_textures`가 단일 `basecolor` 요청을 `scan1`로 연결하는 현상과 명시적 usage setter의 수정 효과를 확인했습니다. 자동 통합 경로의 실기에서는 매핑에 도달하기 전 `import_textures` 자체가 반환되지 않아 전체 경로는 아직 미검증입니다.

Sampler 6.0.4의 `sampler_ui_crop_add`는 관찰한 소스 레이어 행을 선택하고 네이티브 Crop 사이드 도구를 한 번 눌러 바로 위에 현재 Crop을 생성합니다. `sampler_ui_action(feature="crop_wizard")`도 같은 경로로 연결됩니다. `sampler_crop_get/set`은 좌상단 원점의 정규화 입력 사각형을 실제 matrix/offset으로 변환하며, 현재 사각형 일치·최소 폭/높이 1/8192·채널별 재정의 비활성을 요구합니다. 회전/기울임 사각형 편집은 지원하지 않습니다. 현재 Crop은 `output_resolution` 출력과 `advanced` 파라미터로 레거시 카탈로그 Crop과 구분합니다. 네이티브 gizmo는 matrix 값 약 2를 사용하지만 일반 파라미터 메타데이터는 최대 1로 보고하므로 전용 좌표 검증을 사용하고 일반 파라미터 범위 검증은 유지합니다. 실제 왼쪽 위 ¼ 영역 설정은 256×256 Base Color PNG의 45,969픽셀을 바꿨으며, 다른 문서를 거쳐 SSA를 다시 연 후 사각형과 디코딩 픽셀이 유지됐습니다. 각 편집 응답 자체는 파라미터 읽기 범위만 확인하며 출력·저장 검증을 대신하지 않습니다. 레거시 카탈로그 Crop의 별도 Scan1→Crop→B2M 경로는 변경 픽셀이 0개였으므로 같은 성공으로 취급하지 않습니다. `sampler_ui_definitions`의 고정 `authoring` 섹션은 설치된 crop/tiling/clone 편집기 소스를 읽기만 합니다.

레이어 삭제는 Sampler 6.0.4의 역방향 인덱스를 보정합니다. `Layer.position`과 `get_layers()`는 아래부터 세지만 `remove_layer`는 위부터 셉니다. 참조/스택을 확인한 후 삭제하고 남은 레이어의 이름·타입·프리셋·이미지 이름·순서를 확인합니다. 다른 버전은 입력 전에 거부하며, 불일치 시 자동 재시도/복구하지 않습니다. 다섯 레이어의 맨 위 Crop을 제거하고 입력 이미지 등 네 레이어가 보존되는 것을 실제 확인했습니다. 같은 SSA 경로를 다시 여는 요청은 네이티브 재로드가 되지 않아 `project_already_open`으로 거부합니다. 저장 지속성을 확인하려면 다른 문서를 연 뒤 저장본을 다시 열어야 합니다.

Sampler의 일반 SDK 호출을 작업 스레드로 옮기지 않습니다. [공식 autosave 예제](https://experienceleague.adobe.com/en/docs/substance-3d-sampler/using/scripting-and-development/create-a-plugin-with-python-and-qml)의 Timer 사용만으로 전체 API 스레드 안전성을 보장할 수 없습니다. 저장된 문서에서 별도 단일 읽기 실험은 접수됐지만 후속 응답과 worker 종료를 확인하지 못했고 앱 응답도 중지됐습니다. 해당 실험 도구와 실행 경로는 제거했습니다. 정상 API 실행 규칙은 유지하며, 이 결과를 모든 API의 공식 스레드 규칙이나 멈춤 원인의 확정으로 해석하지 않습니다.

Sampler의 프로젝트 열기는 파일 경로만 일치한다고 확정하지 않습니다. 복원·에셋 업데이트 대화상자 때문에 열기 작업이 `project_open_unconfirmed`로 끝났다면, UI 선택을 마친 뒤 `sampler_project_confirm_open(job_id)`으로 같은 문서·경로·가려지지 않은 프로젝트 헤더를 확인합니다. 다시 열기를 실행하지 않으며 임시 참조를 무효화합니다. 대기 중 자산 접근은 거부되고 `sampler_project_get`은 `assets:null`과 이유를 반환합니다. Crop 업데이트 경고가 남아 있는 실제 사례를 기준으로 보완했으며, 정상 재열기와 경로만 나타난 대기 상태 유지의 좁은 확인을 수행했습니다. 시간 초과 후 확인 도구의 실제 대화상자 경로는 아직 재실기되지 않았습니다.

일반 파라미터 경로를 Crop과 분리해 확인했습니다. Sampler 6.0.4의 기존 B2M 재질에서 `roughness_value`를 0.5→0.1→0.5로 설정했고 각 단계의 네이티브 export 완료 후 256×256 16비트 roughness PNG를 비교했습니다. 변경 단계에서는 65,536픽셀이 달랐으며 복원된 디코딩 픽셀은 최초 해시와 정확히 일치했습니다. 이 결과는 해당 B2M float 파라미터→실제 출력→복원 경로를 확인한 것이며 Crop wizard나 모든 파라미터 유형의 성공 증거는 아닙니다.

세 stdio 서버는 요청 ID, 상태, `changes_applied`, 오류와 작업 ID를 포함한 공통 `outputSchema`를 공개합니다. `accepted`는 작업 수락이며 완료가 아닙니다. CLI의 한글 이름 출력은 해당 프로세스에서 UTF-8을 사용합니다.

작업 결과의 `operation_state`는 정리 전 종료 상태이며 `cleanup_errors`는 해당 작업에서 발생한 정리 오류입니다. 편집·취소가 끝나도 소유한 입력·컨트롤러 등의 정리에 실패하면 작업 전체는 `failed`/`job_cleanup_failed`로 반환합니다. 기존 편집 결과는 `data`에 유지되므로 자동 재실행하지 말고 남은 상태를 확인하세요. 원래 작업이 실패했거나 결과를 알 수 없을 때는 그 원인을 정리 오류로 덮어쓰지 않습니다.

세 제품의 외부 서버는 `*_exchange_write`와 `*_exchange_import`를 제공합니다. 전달 파일마다 절대 경로·크기·SHA256을 기록하고, 재수신 전에 파일을 검증한 뒤 수신 앱의 리소스/텍스처 가져오기 API와 결과 조회를 실행합니다. 채널 usage, 색공간, 재질 모델, 물리 크기, 노멀 규약, 해상도, UV 타일의 미확인 값은 `null`로 남겨야 합니다. 파일 전달과 네이티브 가져오기는 재질 의미의 동등성이나 자동 색 변환을 보장하지 않습니다. 부분 가져오기 결과는 유지되며 자동 재실행하지 않습니다.

Sampler 수신은 기존 asset 참조와 usage→파일 매핑을 사용합니다. 생산자와 수신자의 식별자가 다르면 `channel_mapping`으로 명시하세요. 예를 들어 논리 이름 `baseColor`를 설치된 Sampler의 `basecolor`에 연결합니다. 여러 UDIM을 하나의 2D 텍스처로 합치지 않으며, `indices`로 전달할 파일을 선택합니다. Designer의 bitmap 가져오기는 실제 지원되는 `embed` 방식을 지정해야 합니다. 이 설치의 `BinaryEmbedded` factory 호출은 `NotSupported`를 반환했으며, 명시적인 `CopiedAndLinked` 가져오기와 결과 재조회는 성공했습니다.

Painter의 SBSAR 가져오기는 package와 그 안의 Substance 리소스를 구분합니다. `resource_get`의 `children`에서 실제 재질 URL을 골라 Fill의 `material:true` 소스로 연결합니다. `source_describe`에서 노출 파라미터와 실제 `image_outputs`를 읽고, 사용법 정보가 없는 출력은 `source_outputs_set`으로 채널에 명시적으로 연결할 수 있습니다. 자동 매핑에 없던 채널도 공개 `OutputMapping` setter를 통해 추가됩니다. `resource_get`의 내부 메타데이터는 기본적으로 조회하며, 식별 정보만 필요한 경우 `include_internal_metadata:false`로 명시적으로 생략할 수 있습니다. 일부 native resource에서 이 선택적 메타데이터 getter가 잘못된 JSON을 반환하는 오류는 별도로 남아 있습니다.

출력 매핑과 Fill의 채널 활성화는 별개입니다. 자동 usage가 없는 SBSAR를 지정하면 Fill의 `active_channels`가 비어 있을 수 있으므로, `source_channels_set`으로 실제 사용할 채널을 명시하고 다시 읽어야 합니다. 확장 샘플의 `MCP Blue` 프리셋과 `mcp_tint` Float4를 Painter에서 적용한 1001·1002 출력은 각각 중심 RGBA (46,107,178,255), (25,204,51,255)였습니다. CLI 렌더와 일부 8비트 성분이 1 차이나므로 전 제품의 바이트 동일성은 주장하지 않습니다.

Sampler의 네이티브 USD 출력은 `sampler_ui_export_open`으로 창을 열고, 관찰한 필드로 `sampler_ui_export_destination`·`sampler_ui_export_format`·`sampler_ui_export_subfolder`를 사용한 뒤 `sampler_ui_usd_export`로 제출합니다. `sampler_ui_export_settings`는 선택한 asset과 열린 출력 창 안의 최신 control 참조를 받아 숨겨진 설정 탭까지 이름·경로·형식·하위 폴더를 읽습니다. 이름과 경로는 Tab으로 확정하여 Enter 출력 단축키를 피합니다. 형식 선택은 실제로 강조된 Qt 옵션의 문구와 클릭 위치를 검사합니다. 설정 변경 뒤에는 참조를 다시 관찰하세요.

Sampler 6.0.4에서 이름 변경과 USDA·USD·USDZ 선택, 새 파일 출력까지 실제 MCP 실행을 확인했습니다. `samples/output/sampler-usd-20261026.usda`는 21,926바이트이며 `dependencies/`의 PNG 6개를 참조합니다. `sampler-usd-binary-20261026.usd`는 5,361바이트 USDC, `sampler-usdz-20261026.usdz`는 루트 USD와 텍스처를 포함한 7개 항목의 711,862바이트 패키지입니다. 완료 판정은 새 파일의 형식 서명, 열린 쓰기 핸들 부재, 2초간 안정된 크기를 확인합니다. 다른 렌더러의 재질 표현, 덮어쓰기와 UI 출력 취소까지 검증됐다는 뜻은 아닙니다. USD·USDZ 실행에서는 `sampler_ui_observe`의 실제 번역된 재질 설정 탭 참조를 `sampler_ui_activate`로 눌러 Computer Use 없이 진행했습니다. 기능 조회의 `verified_formats`는 현재 브리지 세션에서 파일 출력이 성공한 형식만 담으며 재로드 시 초기화됩니다.

Sampler의 Tiling 공통 설정은 `sampler_tiling_get/set`으로 읽고 변경합니다. 6.0.4에서는 SDK 값만 변경하면 렌더에는 반영돼도 저장본에서 사라지는 사례가 확인됐습니다. 선택한 Tiling의 Threshold 입력을 새로 관찰해 `sampler_ui_tiling_commit`으로 현재 문구를 확정하면 전체 예상 설정·선택·스택을 다시 확인하고 clean→dirty 전환을 검증합니다. 이미 dirty인 문서에서는 새 확정을 증명할 수 없으므로 성공으로 판정하지 않습니다. `sampler-tiling-tool-commit-20261109.ssa`를 다시 열어 행렬·오프셋·Threshold·Blur·Smoothness의 다섯 값이 유지됨을 확인했습니다. 별도 Threshold 0.3 저장본은 재열기 전후 6개 PNG 채널의 디코딩된 픽셀도 모두 같았습니다. 이는 공통 설정 경로이며 타일링 마법사의 수동 경계 페인팅까지 포함하지 않습니다.

Clone Stamp는 `sampler_clone_patch_get/set`으로 정규화된 source/target 위치, 배율·회전·반전·타일링 및 마스크 가장자리의 13개 공통 값을 다룹니다. 회전은 native turns 값입니다. 기본값 true인 토글도 SDK에서 max=0으로 보고하는 6.0.4 결함은 설치 그래프의 False/True 도메인으로 제한해 처리하며 범용 파라미터 검사를 완화하지 않습니다. `sampler-clone-settings-20261109.ssa`에서 13개 값을 변경·저장·재열기해 유지됨을 확인했습니다. 이 사례는 native Clone 편집기가 선택된 상태였으며 Tiling과 달리 별도 UI 확정이 필요하지 않았습니다. target mask와 실제 브러시 획은 별도이므로 숫자 읽기를 Clone 페인팅 성공으로 해석하지 않습니다.

Clone 브러시 입력용 `sampler_ui_clone_brush_observe/stroke`도 연결돼 있으나 MCP 입력 경로의 실기 검증은 아직 끝나지 않았습니다. 현재 관찰기는 포인터가 편집기 밖에 있을 때 마스크 오버레이의 opacity가 0이 되는 기본 상태를 거절합니다. 내장 UI로 만든 `sampler-clone-native-stroke-20261109.ssa`는 앱 재시작·재열기 후 PNG 출력에서 기존 Tiling 대비 Base Color RGB 6,111픽셀의 변화를 확인했습니다. 이 저장본의 결과를 MCP 브러시 도구 성공으로 대신하지 않습니다.

## Designer 사용

설치된 `substance_designer_mcp_next/__init__.py`가 `designer_mcp_host.initializeSDPlugin()`을 호출하고, 종료 시 `uninitializeSDPlugin()`으로 callback·작업·transport를 정리합니다. Designer Plugin Manager에서 플러그인을 로드하면 시작합니다. `python -m designer_mcp.launch`는 해당 프로세스에만 공식 `SBS_DESIGNER_PYTHON_PATH`를 추가하므로 이전 Documents 경로를 가리키는 전역 설정을 바꾸지 않습니다. 외부 연결은 `python -m designer_mcp.server`, 직접 호출은 `python -m designer_mcp.cli designer_status`를 사용합니다.

`designer_packages`에서 UID·경로가 맞는 package ref를 고른 뒤 `graphs`/`resources`/`catalog`에서 실제 graph·resource·definition·port를 조회합니다. 쓰기 뒤 참조는 반환값 또는 `designer_reference_refresh`로 갱신합니다. `package_dependencies`는 재귀 의존성과 실제 파일 상태를 읽습니다. `package_dependencies_update`는 저장된 원본과 의존성에 미저장 변경이 없을 때 native `loadUserPackage(updatePackages=True,reloadIfModified=True)`를 실행합니다. SDK에 없는 dependency 경로 setter나 강제 갱신을 가장하지 않으며 설치 library를 저장하지 않습니다.

함수·노출 입력은 `input_create`, `input_annotations`, `property_graph_create`, `graph_patch_apply`, `preset_write/apply`로 구성합니다. `property_create/delete`는 node/resource의 실제 동적 property API이며, owner가 지원하지 않으면 native 오류를 반환합니다. Designer가 요청한 이름을 `#이름` 같은 실제 port ID로 바꿀 수 있으므로 반환된 `id`를 사용하세요. 읽기 전용 동적 port도 구조상 복제·삭제할 수 있으며, 상수값 쓰기 가능 여부와 별개입니다. Snapshot/clone은 이런 동적 port 정의를 함께 보존합니다. Enum의 임시 value-local type ID는 안정적인 property descriptor와 숫자·member로 보존하고, 해당 property가 명시한 integer 쓰기 경로로 복원합니다. 일반 double은 `SDValueDouble`을 사용합니다.

`graph_render_settings(output_size:[256,256])`는 픽셀 크기를 native 로그2 지수로 바꾸고 `Absolute` 상속을 함께 설정합니다. `graph_edit(parent_size:...)`의 기본 부모 크기와 실제 출력 크기는 다르며, 최종 크기·buffer format은 compute/export 결과로 확인합니다. `mcp_scale_color` standalone 함수는 Float4 color와 Float gain을 받아 곱하고, `mcp_function_preview` Pixel Processor에서 참조합니다. 노출된 `mcp_gain`의 `Half`/`Full` preset을 적용한 [Half PNG](samples/output/designer-function-half.png)와 [Full PNG](samples/output/designer-function-full.png)는 실제 256²이며 중심 RGBA가 각각 (23,54,89,128), (46,107,178,255)입니다. Scalar 곱이 alpha에도 적용되는 native Float4 의미를 유지합니다. 현재 샘플은 Half 값으로 저장돼 있습니다.

SDF는 `sdf_catalog`로 설치 source library 안의 함수를 찾고 `library_load` 후 정확한 resource ref를 사용합니다. `sdf_instantiate`는 함수 문맥에 인스턴스를 만들고, `sdf_renderer_create`는 `3d_viewer.sbs` 같은 실제 합성 renderer의 정확한 scene property에 함수 graph를 만듭니다. `compute`/`export_outputs` 작업이 `succeeded`가 되어야 렌더 완료입니다. [샘플 SBS](samples/designer-material-demo.sbs)의 `mcp_sdf_render`는 구체 함수와 native raymarch renderer를 연결했으며 [normal AOV](samples/output/designer-sdf-sphere-normal.png)는 실제 1024²·16-bit RGBA입니다. [확장 SBSAR](samples/output/designer-material-extended.sbsar)는 그 이전 5개 graph와 `MCP Blue`/`mcp_tint`를 담은 별도 산출물이므로 이후 SDF renderer graph까지 포함한다고 해석하지 마세요.

URL metadata는 `metadata(resource_urls={key:resource_ref})` 또는 `resource_metadata_rebind`로 지정합니다. SDK getter는 URL과 같은 내용의 일반 문자열을 모두 `SDValueString`으로 읽으므로 `resource_dependents`는 후보만 반환합니다. 명시한 key에 native URL setter를 실행하고 실제 resource 해석을 재조회합니다. 일반 문자열을 삭제·재생성해 URL로 조용히 변환하지 않습니다. Bitmap뿐 아니라 native graph ref도 URL 재바인딩에 사용할 수 있습니다.

2D/3D viewer의 실제 메뉴는 `viewers` → `viewer_menu_populate` → `viewer_action`으로 사용합니다. 툴바는 발견된 `buttons`와 현재 `control_state_sha256`를 `viewer_button`에 전달합니다. 장면 브라우저 버튼을 연 뒤 `viewer_scene_tree`에서 실제 환경·카메라 항목의 `path`와 `state_sha256`를 읽어 `viewer_scene_select`로 선택할 수 있습니다. 빈 `path:[]`는 장면 선택 해제입니다. Camera/environment/renderer가 Properties를 여는 경우 `property_panels`에서 실제 제목·`property_key`·control을 확인한 뒤 `property_panel_control_set`에 그 `state_sha256`를 `expected_state`로 전달합니다. 네이티브 패널 구성은 지연될 수 있으므로 제목만 있고 control이 없으면 구성이 끝난 패널을 다시 읽으세요. Asset 버튼의 대화상자는 해당 작업의 `property_panel_dialog_*`로 처리합니다. 숫자 편집은 설치된 Designer SpinBoxEdit의 실제 commit 신호를 사용합니다. 이 경로는 관찰한 Qt 값 재조회이며 숨겨진 camera transform이나 렌더 효과를 추정하지 않습니다. GPU 화면은 공통 `designer_window_capture` WGC 경로를 사용하고, texture 내용은 별도의 native node output으로 확인하세요. Desktop 합성을 사용하는 `viewer_snapshot`은 전경·가림 검사를 그대로 적용합니다. 창 활성화·다른 앱 overlay 변경은 자동으로 수행하지 않습니다.

Designer 16.0.7/DPR 1에서 카메라 초점거리 35→50mm, 환경 노출 0→+1, Rasterizer 진단 None→Geometric normals를 실제 변경하고 WGC의 같은 625×330 캔버스 영역에서 각각 45,807·24,925·24,927픽셀 변화를 확인했습니다. 각 값을 복원한 캔버스는 변경 전과 정확히 일치했고 SBS는 clean 상태를 유지했습니다. PNG는 `samples/output/designer-camera-{before,50mm,restored}.png`, `designer-environment-{before,exposure-plus1,restored}.png`, `designer-renderer-{before,geometric-normals,restored}.png`입니다. 이 관찰은 모든 속성·카메라 행렬·환경 파일 교체나 다른 버전/DPI의 검증을 뜻하지 않습니다.

환경 회전은 별도의 `dome_rotation_angle`을 0→90→0°로 편집했습니다. `samples/output/designer-environment-rotation-{before,90deg,restored}.png`에서 24,927픽셀이 달랐고 복원 영역은 정확히 일치했습니다. Renderer 진단 모드와 환경 회전은 같은 큐브 영역을 바꾸므로 변화 마스크의 크기는 같지만 변경 픽셀 값과 캡처 파일은 서로 다릅니다.

HDR은 `library_ui` → `library_item_read`에서 native 모델·MIME의 실제 `studio_05.exr` 파일 URI를 확인하고, `viewer_drop_targets` → `viewer_environment_uri_drag`로 실제 마우스 제스처와 `QDrag.exec()`를 연결해 적용했습니다. 내부 모델의 `model_supported_drag_actions:[LinkAction]`과 제출 URI의 Copy/Link를 별도로 반환합니다. URI 경로에는 원본 모델의 불투명 `pathtoaccess` 데이터나 Move 동작을 넣지 않습니다. `samples/output/designer-environment-{original,studio05,restored}.sbsscn`은 native “현재 상태 저장”으로 저장한 실제 장면입니다. panorama/environment 양쪽 및 Environment entity texture가 `panorama_map.hdr` → `studio_05.exr` → `panorama_map.hdr`로 바뀐 것을 읽었습니다. `designer-hdr-uri-{before,studio05,restored}.png`의 동일한 625×315 캔버스 영역에서 24,778픽셀 변화와 복원 후 0픽셀 차이를 확인했습니다. Library 선택도 원래 항목으로 복원했고 SBS는 clean 상태입니다.

입력 전달·Qt 수락·환경 바인딩·GPU 효과는 별개입니다. Designer 16.0.7은 실제 바인딩을 변경한 Drop에도 `IgnoreAction`을 반환했습니다. 도구는 이를 `outcome_unknown`과 `changes_applied:unknown`으로 남기며 자동 재시도하지 않습니다. `viewer_scene_environment_read`는 명시한 `.sbsscn` v10의 네 가지 환경 바인딩을 읽고 `expected_source_path`와 비교합니다. 선택적인 `save_job_id`는 이 세션의 성공한 native 장면 저장 작업과 파일 수정 시각을 연결하며, native OS 대화상자의 파일명을 가로채거나 현재 live 환경 getter·GPU 확인을 대신하지 않습니다.

`viewer_environment_uri_drag`의 기본값은 normal UI gesture를 기다리는 수동 전달입니다. 선택적인 `automatic:true`는 관찰된 source/target 좌표를 공통 Windows `PointerDrag`로 전달하도록 구현했습니다. DPR 1에서 실제 Qt top-level과 own native GA_ROOT의 일치를 확인하고 공통 `_visible`의 OwnRoot·source·target 전경·가림 가드를 입력 전과 진행 중 그대로 적용합니다. 창 활성화나 managed overlay 변경·예외 허용은 하지 않습니다. 사용자 입력·가드 거절·`QDrag.exec()` 중 진행 정지가 발생하면 소유한 drag/button/hook만 취소·정리하고 결과를 남깁니다. 이 자동 경로는 소스 구현 상태이며 Designer 실기 확인은 아직 하지 않았습니다. 앞의 HDR 바인딩·GPU·복원 실기는 수동 제스처 전달 경로의 결과입니다.

`designer_viewer_scene_environment_prepare`는 기존 `.sbsscn` v10의 환경 연결 네 곳만 바꾼 별도 입력 파일을 생성합니다. `path`, 같은 폴더의 존재하지 않는 `output_path`, 실제 HDR/EXR `source_path`를 받습니다. 원본 파일을 수정하지 않으며, 다른 상대 참조의 의미를 유지하기 위해 출력 폴더를 제한합니다. 네 연결이 모호하거나 원본 파일을 해석할 수 없으면 거부합니다. 결과는 `prepared_not_applied`로, 이후 네이티브 “상태 파일 로드”와 실제 재저장·읽기가 필요합니다. 2026-10-26 Designer 16.0.7에서 생성 파일 로드 후 앱이 다시 저장한 네 연결 모두 `studio_05.exr`로 확인됐습니다. WGC의 654×340 3D 캔버스(하단 실행 통계 제외)는 변경 전과 24,927픽셀이 달랐고, 원래 저장본을 로드한 뒤 차이는 0픽셀이었습니다. 원본 장면 SHA256도 유지됐고 SBS는 clean 상태입니다. 이 경로의 파일 대화상자는 Computer Use로 처리했습니다. 단일 SDK 환경 setter나 자동 PointerDrag 성공으로 확대 해석하지 않습니다.

이하에는 기존 Painter 도구의 사용법과 실제 관찰한 제약을 설명합니다.

개발 기준: [Painter 개발 명세](https://github.com/muhwagwa0112/substance-mcp-development-plan/blob/main/docs/03-PAINTER.md). 제품 전체 기능 목표는 진행 중입니다. 독립 레이어 복제, 기존 UID를 유지하는 그룹화, 뷰포트 스트로크·압력 입력, 기본 카메라의 정사영·원근 메시 UV·3D 위치 입력과 메시 좌표 복제 원본점, 브러시·알파·재질·스텐실 리소스 적용, Polygon Fill 모드, 3D path 점 입력, 스텐실 상대 입력, skew 보정 맵 페인팅·네이티브 재베이킹 완료, 소유 일반·Path 스트로크 취소·재실행, Iray 렌더 완료·PNG 저장은 Painter 12.1.5 UI 어댑터로 구현했습니다. 자동 레이어 이동, 단독 인스턴스·외부 원본을 가진 그룹의 독립 복제, 2D UV 좌표 매핑·UDIM Mask/Skew 입력·개별 path 관리·스텐실 절대 변환·Reset 등의 확장 계약은 더 확보해야 합니다. 일반 Qt action 실행을 실제 편집 완료로 계산하지 않으며, `painter_capabilities`가 구현 경로와 현재 세션의 실행 관찰을 구분합니다. UDIM Content의 타일별 출력·메시 좌표 입력·취소/재실행도 연결했으며 합성 스택 채널을 근거로 사용합니다.

## 설치 및 실행

```powershell
uv sync --locked --python 3.13
.venv\Scripts\python.exe -m painter_mcp.install --codex-config "$env:USERPROFILE\.codex\config.toml"
```

설치기는 Windows Known Folder의 실제 Documents 위치를 사용합니다. 새 플러그인은 `python/modules/painter_mcp_host`, `python/modules/painter_mcp_contract`와 별도 startup/plugin 파일에 배치됩니다. 기존 대상 파일은 `python/mcp-next-backups`에 보관합니다. 기존 플러그인 자동시작 이전은 새 연결이 확인된 뒤 `--migrate-legacy`로 수행합니다. Painter를 실행하면 세션 파일과 임의 loopback 포트가 생성됩니다. Codex 서버 설정 적용에는 새 MCP 연결이 필요합니다.

서버 직접 실행:

```powershell
.venv\Scripts\python.exe -m painter_mcp.server
```

시작 화면이 모달로 남으면 `painter_ui_catalog`에서 `filter:"Welcome", widgets:true`로 관찰한 WelcomeScreen 참조를 `painter_ui_welcome_dismiss`의 `target`에 전달합니다. 다른 대화상자는 이 도구로 닫지 않습니다.

`painter_ui_inspect(model_data:true)`는 `roleNames()`와 표준 `UserRole`을 기준으로 최대 16개 역할을 읽습니다. 반환되는 `role_enumeration`, `unnamed_custom_roles_complete:false`, `named_role_selection_truncated`로 조회 범위를 구분합니다. `user:null`은 다른 사용자 정의 역할에 데이터가 없다는 뜻이 아닙니다. Painter 12.2.0의 실제 Path 목록에서 `경로 1` 행은 관찰됐지만, 모든 역할을 한꺼번에 읽는 `itemData()`를 추가한 진단 호출에서 응답 불능과 Painter 충돌 보고 창이 발생해 해당 호출은 제거했습니다. 개별 Path의 영구 ID나 정점 데이터가 확보됐다고 주장하지 않습니다.

`painter_ui_capture`는 Windows 화면에 실제로 표시된 Painter 클라이언트 영역을 PNG로 저장합니다. `viewport:"2d"|"3d"`로 뷰포트만 지정할 수 있습니다. Vulkan 영역을 놓칠 수 있는 `QWidget.grab()` 대신 OS 데스크톱 합성 픽셀을 읽으며, Painter 전경·다른 창의 가림·네이티브/Qt DPI와 위치를 확인합니다. 조건이 맞지 않으면 캡처하지 않으며 창을 자동으로 활성화하지 않습니다. 디스플레이 픽셀이므로 원본 텍스처 색공간이나 렌더 완료를 보증하지 않습니다.

세 서버의 `{product}_window_capture`는 외부 Python에서 Windows Graphics Capture로 연결된 앱의 자체 HWND만 캡처합니다. `{product}_window_target`이 반환한 PID·세션·문서·리비전·창 위치가 캡처 전후 같고 프레임 크기가 창 경계와 일치할 때만 PNG를 게시합니다. 다른 창의 겹침은 결과에 포함하지 않으며 OS 캡처 테두리와 접근 제한은 유지합니다. 파일 쓰기에는 `path`와 선택적 `overwrite`를 사용합니다. 실제 세 앱에서 `samples/output/{product}-window-wgc.png`에 Painter·Sampler 1920×1032, Designer 1922×1041 화면을 저장했고, 2D·3D GPU 내용과 PNG 재디코딩의 프레임 픽셀 일치를 확인했습니다. 색공간과 렌더 완료는 별도로 확인해야 합니다.

호스트 RPC가 응답하지 않을 때는 같은 도구에 `diagnostic:true`를 명시할 수 있습니다. 이 경우 발견 파일의 실행 파일·PID·프로세스 시작 시각을 확인한 뒤 해당 프로세스의 유일한 표시된 최상위 창만 OS에서 찾습니다. 창 핸들·제목을 호출자가 지정할 수 없으며, 창이 여럿이면 거절합니다. 네이티브 문서 조회를 하지 않으므로 결과의 문서·리비전은 `null`, `native_document_state_verified:false`입니다. 이 진단 화면은 문서 편집이나 작업 완료의 근거로 사용하지 않습니다. 기본 모드의 문서·리비전 검사는 유지됩니다.

`painter_viewport_display_status`는 지정한 2D/3D 뷰포트의 실제 재질·채널·메시 맵 선택 목록을 반환합니다. `painter_viewport_display_set`에는 그 목록의 `index`와 정확한 `expected_text`를 전달합니다. 비동기 작업은 선택 상태의 유지 여부를 읽어 확인하며, 레이어 패널의 채널 선택과 구분됩니다.

실제 Windows/DPR 1 환경에서 메인 영역 1920×1009, 2D 505×914, 3D 506×914 PNG를 저장·디코딩했습니다. 3D 재질 표시와 Base color 캡처의 캔버스 256,036픽셀이 달랐으며 원래 재질 표시로 복원했습니다. 2D 선택도 변경·복원했습니다. 이 관찰은 다른 DPI·가려진 창이나 모든 표시 모드의 검증을 포함하지 않습니다.

다중 Painter 세션은 `PAINTER_MCP_SESSION`으로 대상 세션을 명시합니다. 세션 토큰은 사용자 전용 Windows ACL로 보호하며 도구 결과에 노출하지 않습니다.

## 작업 흐름

`painter_status` → `painter_types` → `painter_project_create` → `painter_job_get` → `painter_texture_sets` → 대상 참조로 편집 → `painter_project_save` 순서로 사용합니다. 앱이 열기/베이크/저장을 수락한 상태는 `accepted`와 job ID이며, `succeeded`를 읽어야 완료입니다.

네이티브 enum은 현재 멤버 이름을 사용합니다. 중첩 설정 모델은 다음과 같이 전달합니다.

```json
{"mesh_path":"C:/path/to/substance-mcp/samples/plane.obj","settings":{"default_texture_resolution":512,"normal_map_format":{"$enum":"project.NormalMapFormat","value":"OpenGL"}}}
```

레이어·텍스처셋·stack 참조는 현재 세션/문서에서 발급한 값을 사용합니다. 쓰기 뒤 반환되는 참조는 새 revision을 가지며, 이전 참조는 `painter_reference_refresh`로 다시 확인합니다. 열기/닫기/재열기는 이전 참조를 무효화합니다. UI에서 발생하는 구조 변경은 쓰기 전에 비교합니다.

`painter_layer_selection_set`은 실제 선택 UID와 요청한 Content/Mask 등의 부분을 다시 읽어 확인합니다. Painter가 선택을 받아들이지 않으면 읽을 수 있는 실제 상태와 `selection_unconfirmed` 부분 실패를 반환합니다. 레이어·마스크 삭제는 없어질 대상을 선택에서 먼저 제외하고 확인한 뒤 진행합니다. 다른 선택 UID는 유지하며, 선택 해제를 확인하지 못하면 삭제하지 않습니다.

원본 연결이 깨진 네이티브 인스턴스의 조회는 `instance_source_unresolved`와 해당 인스턴스 UID·읽을 수 있는 상태를 반환합니다. 이를 원본이나 의존성이 없다는 뜻으로 처리하지 않으며, 독립 복제와 레시피 정리도 연결을 읽을 수 없으면 중단합니다.

닫기의 미저장 변경 폐기는 `discard_changes=true`, 파일 덮어쓰기는 `overwrite=true`로 명시합니다. 연결 유실은 `outcome_unknown`으로 반환하며 쓰기를 자동 재전송하지 않습니다. 재접속 후 작업/문서 상태를 읽으세요. 취소 요청은 이미 수행된 변경의 복원을 뜻하지 않습니다.

동일 브리지를 CLI에서도 사용할 수 있습니다.

```powershell
.venv\Scripts\python.exe -m painter_mcp.cli painter_status
.venv\Scripts\python.exe -m painter_mcp.cli painter_project_create --json '@D:/my-project/create.json' --wait
```

`samples/plane.obj`는 전용 UV 메시입니다. 기존 사용자 프로젝트를 기능 확인용으로 사용하지 않습니다.

## 독립 레이어 복제

`painter_layer_duplicate`에 현재 `node` 참조와 선택적인 `name`을 전달합니다. 실제 네이티브 레이어 메뉴의 복제 명령을 실행하고, 원본과 복사본의 노드·편집 가능한 소스 UID가 분리되었는지, 그룹 계층과 마스크가 유지되었는지 확인하는 비동기 작업입니다. 소스 UID 검사는 절차적 재질의 중첩 이미지 입력까지 따라갑니다. 반환된 job이 `succeeded`가 되어야 복제 완료입니다. 인스턴스가 없는 레이어는 Painter 12.1.5의 한국어 `레이어 복제`/`Ctrl+D` 명령을 사용합니다. 인스턴스가 포함된 그룹은 아래의 공식 직렬화 경로를 사용하며, 단독 인스턴스와 그룹 밖 원본을 가리키는 인스턴스는 변경 전에 거부합니다. 실제 전용 샘플에서 그룹 밖 Paint 원본을 참조한 인스턴스를 스마트 재질로 내보내고 다시 삽입하면 원본 연결을 잃었으므로 해당 경로를 독립 변환으로 제공하지 않습니다.

그룹 내 모든 인스턴스 원본이 같은 그룹의 하위 트리에 있으면, 공식 스마트 재질 내보내기 → 고유 이름의 Session 리소스 가져오기 → 원본 바로 위에 삽입하는 경로로 복제합니다. 원본·복사본의 노드와 중첩 소스 UID가 분리됐는지, 형제 순서·마스크·타입이 유지되는지 확인합니다. 인스턴스는 복사본 내부의 대응하는 새 원본을 가리키며 `uid_map`으로 대응 관계를 반환합니다. 내부 앵커는 대응하는 새 앵커를 가리켜야 하고 외부 앵커는 기존 대상을 유지해야 합니다. 결과의 `route`는 `python_smart_material_serialization`입니다. 클립보드와 사용자 shelf를 사용하지 않으며 생성된 리소스는 현재 Painter Session에 남습니다. 이 공식 작업에는 네이티브 취소 기능이 없습니다.

이 그룹 직렬화 경로는 절차 파라미터·중첩 이미지 입력·색공간·출력 매핑·혼합·투영·geometry mask와 원본 값 보존도 대조합니다. 직렬화가 리소스를 별도 Session 컨테이너로 옮겨 URL을 바꾸면, 양쪽 네이티브 리소스가 실제로 존재하고 이름·명시적 버전·타입·용도가 같을 때만 해당 바인딩을 허용하며 `resource_bindings`에 반환합니다. 버전 없는 다른 URL은 같은 리소스로 추정하지 않습니다. 이는 네이티브 버전 식별 근거이며 리소스 파일 바이트 비교나 래스터 픽셀 검증을 뜻하지 않습니다. SBSAR Fill·흰색 Mask·opacity 0.37·내부 인스턴스를 가진 임시 그룹에서 이 비교가 완료됐고, 복사본의 tint만 편집해도 원본 값은 정확히 유지됐습니다. 임시 원본·복사본만 정리했습니다.

표준 MCP 연결에서 Fill·Paint 원본과 각 내부 인스턴스를 포함한 그룹이 별개의 노드·소스 UID로 복제됐습니다. Paint에는 실제 Path 입력으로 6,661픽셀을 그렸으며, 복사본 PNG가 원본과 바이트 단위로 일치했습니다. SPP 저장·닫기·재열기 뒤에도 두 인스턴스의 새 원본 UID 연결과 Paint PNG가 유지됐습니다. 이 결과는 단독 인스턴스 변환이나 외부 원본을 참조하는 그룹을 포함하지 않습니다.

`painter_layer_instantiate`는 공식 Python API로 `source` 레이어와 명시적인 `position`에 연결된 인스턴스를 삽입합니다. 선택적인 `properties`는 이름·표시 여부·채널 혼합 값입니다. 결과의 `instance_source`는 실제 원본 참조이며, 원본 연결을 `ScopedModification` 종료 후 확인합니다. 자기 원본 내부에 삽입하는 직접 순환은 거부합니다. 네이티브 인스턴스를 `source`로 전달하려면 먼저 원본 참조를 사용하세요. 그룹 전체 복제의 내부 인스턴스 연결 보존과 단독 인스턴스를 일반 레이어로 변환하는 동작은 구분됩니다. 샘플에서 네이티브 Ctrl+D와 일반 Ctrl+C/Ctrl+V 모두 원본 UID를 유지하는 연결된 인스턴스를 만들었으므로 단독 인스턴스의 독립 변환을 제공하지 않습니다. 텍스처 세트 간 채널 호환성 및 순환 제약은 [Adobe 인스턴스 문서](https://experienceleague.adobe.com/en/docs/substance-3d-painter/using/interface/layer-stack/layer-instancing)를 따릅니다.

기존 UID를 유지해 레이어를 기존 부모/그룹으로 옮기는 자동 이동은 아직 실기 완료되지 않았습니다. 네이티브 잘라내기·붙여넣기는 지정 폴더를 따르지 않았고, 단순 Qt 드롭 이벤트와 Windows `QDrag` 실행도 자동 이동을 완료하지 못했습니다. `painter_layer_drag_observe`의 `start`/`read`/`stop`은 지정 UID의 실제 사용자 드래그에서 발신 위젯·MIME 객체·드롭 대상과 이동 전후 부모 UID를 기록합니다. 관찰 결과를 자동 이동 성공으로 취급하지 않습니다.

`painter_effect_move`는 레이어의 Content/Mask 안에 있는 기존 효과를 `direction:"up"|"down"|"top"|"bottom"`으로 재정렬합니다. 실제 효과 UID를 선택하고 Painter 12.1.5 한국어 패널의 관찰된 Alt+방향키 액션을 실행합니다. 완료하려면 요청한 순서와 기존 노드 UID·부모·Content/Mask 위치·소스 UID가 유지돼야 합니다. 이미 해당 경계에 있으면 액션 없이 `changed:false`를 반환합니다. 효과 순서에 따라 합성 결과는 바뀔 수 있고 선택은 변경됩니다. 이 도구는 레이어를 기존 그룹 안으로 옮기거나 효과를 다른 부모/Content/Mask로 보내지 않습니다. 일반 편집용 owned undo는 제공하지 않습니다.

전용 UDIM 샘플의 한 Paint 레이어에 임시 Paint 효과 두 개를 만들고 `bottom`을 실행해 정확한 형제 순서 변경과 UID·부모·소스 UID 보존을 확인했습니다. 임시 효과만 삭제하고 원래 Content 선택으로 돌아왔으며 기존 dirty 문서는 저장하지 않았습니다. 다른 효과 종류·Mask 및 나머지 방향의 개별 실행 관찰은 포함하지 않습니다.

## 기존 레이어 그룹화

`painter_layer_group`에 같은 스택·부모에 속한 레이어 참조 배열 `nodes`와 선택적인 폴더 `name`을 전달합니다. 현재 프로필은 Painter 12.1.5의 한국어 `레이어 그룹화`/`Ctrl+G` 명령입니다. Edition 모드의 보이고 활성화된 레이어 패널에서 정확한 UID들을 선택하고, 공개 액션 갱신 후 그 패널에 직접 붙은 명령을 실행합니다. `route:"native_attached_layer_action"`은 선택 행 좌표나 컨텍스트 메뉴에 의존하지 않습니다. Painter 모달/팝업은 없어야 합니다. 비동기 작업 결과에서 새 그룹과 실제 자식 UID를 읽으세요. 입력 배열 순서와 관계없이 원래 형제 순서를 확인하며, 기존 레이어 UID·하위 트리·편집 가능한 소스와 인스턴스 원본 UID를 유지하고 선택한 레이어의 부모만 새 그룹으로 바뀌었는지 검사합니다. 서로 다른 부모의 레이어와 중복 UID는 변경 전에 거부합니다.

그룹화는 새 폴더를 만드는 동작입니다. 기존 폴더로 이동하려면 아래의 별도 경로를 사용합니다. 작업 중 문서나 선택이 바뀌거나 사용자가 입력하면 중단하며, 실패·취소 전에 적용된 네이티브 변경은 남을 수 있습니다.

`painter_layer_move_into_group`는 같은 스택의 기존 그룹 맨 위로 실제 레이어 UID를 옮기는 Windows 경로입니다. 선택 UID와 화면 행의 이름을 대조하고, 해당 행의 Content 썸네일에서 드래그한 뒤 UID·부모·형제 순서·편집 값·소스·마스크 상태를 확인합니다. 네이티브 드래그가 그룹을 자동으로 펼치면 원래 접힘 상태를 복원합니다. 전경에 있고 가리지 않은 레이어 패널에서 두 행 이름이 모두 보여야 하며 드래그 시작을 위해 원본 행 아래에도 공간이 필요합니다. 자동 스크롤 추적은 같은 live 행·이름, 실제 보이는 위치, DPR 1·스택 안에서 유일한 목적지 이름에 한정합니다. OS 포인터가 움직이며 다른 마우스·키보드 입력은 중단 신호로 처리합니다. 실패나 취소는 이미 적용된 이동을 자동으로 되돌리지 않습니다. 다른 스택이나 형제 위·아래 위치는 제공하지 않습니다.

실제 Paint의 독립 복사본을 위쪽의 기존 그룹으로 옮긴 사례에서 UID·전체 편집 값·부모·순서 보존, 자동 스크롤 10px 추적과 원래 접힘 복원을 확인했습니다. 이동 전후 1001·1002 타일의 512px BaseColor RGBA는 각각 가시 픽셀 13개를 포함해 정확히 같았습니다. 임시 그룹과 복사본만 정리하고 원래 UID24 Content 선택을 복원했습니다. 도구 자체는 매 호출의 래스터를 출력·비교하지 않으므로 `raster_pixels_verified:false`를 반환하며 이 한 사례를 모든 채널·레이어 종류의 동등성으로 일반화하지 않습니다.

`painter_layer_cut_paste_above`는 네이티브 잘라내기·붙여넣기로 실제 레이어의 바로 위, 또는 해당 레이어가 속한 그룹 안에 붙여넣습니다. 이 동작은 노드·소스 UID를 바꾸므로 기존 UID 유지 이동과 별개입니다. 외부 인스턴스·anchor 의존성이 있으면 잘라내기 전에 거절하며, 완료 시 전체 문서의 설정·관계·배치를 비교하고 old→new UID 매핑과 새 참조를 반환합니다. 교체된 이전 참조는 무효화합니다. 클립보드는 캡처한 네이티브 잘라내기 내용이 그대로일 때만 원래 값으로 복원합니다. 임시 인스턴스가 실제 그룹 안에 붙여넣어졌고 원본 Paint UID24 링크·설정·클립보드 복원을 확인했습니다. 이 도구 자체는 래스터 바이트 동일성을 판정하지 않습니다.

SBSAR Fill의 별도 실기에서도 노드·소스 UID 변경을 반환했고, 지정한 `mcp_tint` Float4의 네이티브 값이 붙여넣기 전후 정확히 같았습니다. 비교에는 절차 파라미터·재귀 이미지 입력·색공간·resolution과 알려진 SourceEditor 출력 컨텍스트가 포함됩니다. 컨텍스트를 알 수 없는 Filter/Generator 출력 선택은 추정하지 않습니다. 외부 인스턴스가 가리키는 임시 원본의 잘라내기는 `cut_paste_external_dependents`로 거절됐고 트리는 바뀌지 않았습니다.

`painter_layer_flatten`은 실제 `FLATTEN_LAYER`/Ctrl+M 명령으로 지정한 레이어 또는 그룹의 보이는 채널을 비트맵 Fill로 병합합니다. 원본 트리는 삭제하지 않고 비활성 상태로 보존합니다. 완료 결과는 새 Fill의 위치와 비트맵 URL, 기존 UID·편집 소스 보존을 확인하며 픽셀 동등성 확인 여부는 별도 필드로 표시합니다. 네이티브 명령이 시작된 뒤에는 취소할 수 없습니다. 이 동작과 비트 깊이·비활성 채널·마스크의 의미는 [Adobe의 Flatten 설명](https://experienceleague.adobe.com/en/docs/substance-3d-painter/using/interface/layer-stack/flatten-layers)을 따릅니다.

전용 샘플에서 두 Fill의 혼합 그룹과 그룹 외부의 Paint를 참조하는 인스턴스 그룹을 각각 병합했습니다. 두 사례 모두 1001·1002 타일의 512px RGBA 출력이 전후 정확히 같았습니다. Paint 사례에는 타일마다 실제 표시 픽셀 13개가 있었습니다. 결과 비트맵을 읽은 뒤 임시 Fill·원본 그룹만 정리했고 기존 Paint UID와 선택을 유지했습니다. 이는 BaseColor의 8비트 출력 근거이며 HDR 채널 전체나 구조적 독립 복제의 동등성을 뜻하지 않습니다.

직접 패널 액션 경로도 전용 UDIM 샘플에서 완료됐습니다. 임시 Paint·Fill 형제 두 개를 역순 배열로 요청해 원래 형제 순서와 UID를 유지하는 새 그룹을 읽었으며, 원래 Paint 레이어의 부모는 유지됐습니다. 임시 그룹과 두 자식만 삭제하고 원래 Content 선택으로 돌아왔습니다. 이 사례의 Fill에는 편집 소스가 없었으므로 비어 있지 않은 소스 집합의 보존을 실기 확인한 사례로 계산하지 않습니다.

## Warp 격자 설정

`painter_warp_grid_status`와 `painter_warp_grid_settings`는 현재 선택된 Warp Fill 레이어·효과 UID를 대상으로 합니다. Edition 모드에서 Content를 선택하고 네이티브 Warp 설정 버튼을 사용할 수 있어야 합니다. 닫힌 메뉴에는 초기값이나 이전 선택의 값이 남을 수 있으므로 두 도구 모두 메뉴를 잠깐 열어 현재 값을 갱신하고 닫는 비동기 작업입니다. 반환된 job의 결과를 기다리세요.

두 도구 모두 Windows Painter 12.1.5의 실제 전경이 필요하며 활성화를 요청하지 않습니다. 작업 중에도 Painter 또는 해당 소유 Warp 메뉴가 전경이어야 합니다. 상태 도구도 메뉴·포커스를 바꾸므로 mutating으로 표시하며, 노드 참조와 revision을 현재 상태로 갱신해 호출합니다. `menu_open_requests`와 `view_changes_may_remain`은 메뉴 열기 시도와 남을 수 있는 UI 변화를 구분합니다. 이 새 전경 가드의 실기 확인은 아직 필요합니다.

설정 도구는 `rows`, `columns`, `linked`, `automatic_tangents`를 받습니다. 행·열 값은 [Adobe Warp 문서](https://experienceleague.adobe.com/en/docs/substance-3d-painter/using/painting/fill-projections/warp-projection#contextual-toolbar)의 격자 **분할 수**이며 제어점 개수가 아닙니다. 숫자 입력을 확정하고 네이티브 값을 다시 읽습니다. 관찰된 숫자 입력 범위는 1–16이며, 실제 컨트롤 범위와 활성 상태를 적용 전에 확인합니다. 연동 상태에서 서로 다른 행·열을 요청하려면 `linked:false`를 함께 지정하세요. Painter가 이미 변형된 격자의 분할 입력을 비활성화하면 변경을 거부하며 점이나 격자를 자동 재설정하지 않습니다. 실패·취소 뒤 이미 적용한 설정은 남을 수 있습니다.

```json
{
  "node": "현재 선택된 Warp Fill의 참조 객체",
  "rows": 4,
  "columns": 3,
  "linked": false
}
```

응답은 `before`, `requested`, `applied`, `after`와 UID를 반환합니다. 이는 UI에서 관찰한 분할·연동·자동 접선 설정이며, `control_point_readback_available:false` 및 `complete_warp_snapshot:false`로 개별 점의 ID·위치·접선과 전체 Warp 상태를 제공하지 못하는 범위를 표시합니다. 공식 Python의 `WarpProjectionParams`도 렌더 설정·전체 변환만 포함합니다.

전용 샘플의 `MCP_Warp_Grid` Fill에서 4행·3열 적용, 다른 Warp Fill의 기본 2행·2열과의 구분, 재선택 및 저장/재열기 후 4행·3열 보존을 확인했습니다. 자동 접선 설정은 원래 값으로 복원했으며 샘플의 Warp 레이어는 숨겨 저장했습니다. 개별 제어점 편집은 계속 UI 연구 항목입니다.

## 레이어 레시피

`painter_layer_recipe`는 레이어·효과·마스크·소스 편집을 최대 64단계까지 연결합니다. 각 단계의 `operation`과 `args`는 개별 도구와 같습니다. 이전 단계의 결과는 `{"$result":{"step":"fill","path":["nodes",0,"ref"]}}`로 참조합니다. 예를 들어 `fill` 단계에서 만든 레이어를 다음 단계의 `owner` 또는 `node`로 사용할 수 있습니다. 쓰기 전에 외부 참조를 확인하고, 레시피 내부의 변경에 맞춰 참조 revision을 갱신합니다.

`painter_layer_instantiate` 단계도 지원합니다. 인스턴스 생성 전에는 앞선 네이티브 변경 묶음을 종료하고, 인스턴스 자체의 묶음이 끝난 뒤 실제 원본 연결을 확인합니다. 이후 단계는 결과의 `nodes[0].instance_source`를 사용할 수 있습니다. 선택 변경·레이어 삭제·마스크 제거 단계도 앞선 묶음을 종료하여 선택 설정을 공식 API가 허용하는 `ScopedModification` 밖에서 실행합니다. 이러한 레시피는 여러 히스토리 묶음으로 나뉩니다. 전용 샘플에서 Content 선택 → 마스크 생성 → Mask 선택 → 마스크 제거 → Content 재선택 → 레이어 삭제의 6단계를 완료했으며, 이후 원래 Paint 레이어의 선택과 도구 활성 상태가 정상으로 유지됐습니다.

첫 실패에서 중단합니다. 기본 `on_failure:"cleanup_created"`는 식별된 신규 삽입 노드와 그 신규 자손만 정리하며, 기존 노드를 포함하거나 기존 노드의 앵커 참조·인스턴스 의존성이 있는 노드는 남깁니다. Fill의 채널·재질 소스와 생성기·필터 소스에서 중첩된 Substance 이미지 입력까지 앵커 참조를 따라갑니다. 소스를 읽을 수 없으면 의존성이 없다고 간주하지 않고 정리 오류를 반환합니다. `on_failure:"preserve"`는 적용된 신규 노드도 보존합니다. `completed`, `failed_step`, `created_nodes`, `cleanup`에 실제 삭제·생존 UID, 정리 생략 사유와 오류를 반환하고, `attempted_preexisting_edits`는 기존 노드·소스에 시도한 편집을 표시합니다. 부분 실패 중 결과 읽기가 실패해도 반환 가능한 신규 UID를 추적합니다. 히스토리 그룹은 롤백을 보장하지 않으며 기존 노드의 편집·삭제는 자동 복원하지 않습니다. 정리할 때 각 삭제는 영향을 받는 선택을 먼저 해제하고 자체 네이티브 히스토리 그룹에 기록됩니다.

전용 샘플에서 그룹 → Fill → 흰색 마스크 → 마스크 Levels 생성 뒤 실패했을 때 신규 트리가 정리되고 기존 트리가 유지됐습니다. 기존 Fill 또는 생성기의 Substance 이미지 입력이 신규 앵커를 참조하는 실패에서는 앵커와 상위 트리를 보존했고, 명시적인 `preserve` 정책도 신규 노드를 남겼습니다. 그룹 → Fill → 마스크 → 인스턴스 → 원본 참조를 이용한 이름 변경도 완료됐으며, 별도 실패에서는 신규 인스턴스와 그룹만 정리됐습니다. 마스크 Levels는 content 전용 `affected_channel` 속성을 조회하지 않습니다.

## 텍스처 출력

`painter_export_presets`에서 현재 프리셋 URL을 조회하고, `painter_export_textures_preview`로 예정 파일을 확인한 뒤 `painter_export_textures`에 같은 설정을 전달합니다. 기본 출력 설정 예시는 다음과 같습니다.

```json
{
  "exportShaderParams": false,
  "exportPath": "C:/path/to/substance-mcp/samples/output/textures",
  "defaultExportPreset": "현재 조회한 프리셋 URL",
  "exportList": [{"rootPath": "MCP_Sample"}],
  "exportParameters": [{"parameters": {
    "fileFormat": "png", "bitDepth": "8", "sizeLog2": 9,
    "paddingAlgorithm": "infinite"
  }}]
}
```

위 객체는 도구의 `config` 필드에 넣습니다. 이미 존재하는 파일을 교체하려면 도구 인수에 `overwrite:true`를 추가합니다. 프리셋이 요구하는 채널이 프로젝트에 없으면 Painter가 일부 파일만 쓸 수 있습니다. 브리지는 누락 파일을 포함한 부분 실패로 반환합니다.

`painter_layer_export`는 현재 레이어의 네이티브 채널을 UI에서 내보냅니다. `path`는 `.png` 이름 기준이며, 실제 출력에는 네이티브 채널 이름·UDIM과 원래 PNG 또는 EXR 확장자가 붙습니다. PNG/EXR를 섞어서 생성해도 형식을 변환하지 않습니다. 각 파일의 `format`, `has_alpha`, `pixels_decoded`, `validation`과 해시를 확인하세요. PNG는 실제 디코딩을 요구합니다. Qt가 EXR를 읽지 못하면 EXR 헤더·청크 경계·복사 무결성만 확인하고 `pixels_decoded:false`를 반환하며, 압축 픽셀의 검증 완료를 주장하지 않습니다. 빈 레이어가 파일을 만들지 않으면 실패하며 투명 이미지를 만들어 대신하지 않습니다.

`painter_map_catalog`는 `stack_path`를 생략하면 전체 채널 식별자를 반환하고, 지정하면 해당 스택의 채널을 반환합니다. Painter 12.1.5의 Qt 6 바인딩에서는 전체 목록 호출에도 명시적인 빈 StackPath를 전달합니다. `include_document_structure:true`는 실제 문서의 레이어 UID·선택·마스크 정보를 함께 읽습니다.

Painter 12.1.5에서 전용 샘플의 프로젝트 생성·채널 추가·저장/재열기, Fill/흰색 마스크와 색상 소스 설정, Normal 베이킹, PNG 6종 출력 경로를 실제로 실행했습니다. 그룹 생성 → Fill 생성 → 색상 소스 → 마스크의 4단계 레시피도 실행하고, Painter 재시작 후 저장된 노드를 읽었습니다. 별도 `samples/output/material-demo.spp`에는 Normal·Curvature·AO·WorldSpaceNormal·Position 베이킹 뒤 스마트 재질, 마스크 생성기, 앵커를 연결한 재질이 있습니다. 저장/재열기에서 생성기 값·UV 배율·실제 앵커 연결이 유지됐으며, PBR Metallic Roughness 프리셋의 PNG 6개가 모두 동일했습니다. 이 실행 결과는 다른 도구 전체의 검증을 뜻하지 않습니다. 샘플 SPP와 출력 PNG는 로컬 실행 결과이며 Git 추적 대상에서 제외됩니다.

## Iray 렌더

`painter_iray_render`는 Iray 모드 진입, 네이티브 설정 적용, 호스트의 완료 표시 확인, 실제 렌더 PNG 저장을 하나의 비동기 작업으로 연결합니다. `painter_iray_status`로 상태를 읽고, Iray 모드에서 `painter_iray_settings`로 설정만 변경할 수도 있습니다.

```json
{
  "path": "C:/path/to/substance-mcp/samples/output/painter-iray-demo.png",
  "settings": {
    "min_samples": 5, "max_samples": 16, "max_time_seconds": 10,
    "width": 512, "height": 512
  },
  "timeout_seconds": 120,
  "restore_ui": true
}
```

해상도를 지정하면 뷰포트 해상도 재정의를 활성화합니다. 시간 제한 또는 최대 샘플에 도달한 네이티브 완료 상태를 기다리고, PNG를 실제로 디코딩해 렌더 정보의 해상도와 비교합니다. 기존 파일 교체는 `overwrite:true`가 필요합니다. `restore_ui`의 기본값은 `true`이며 이전 모드·렌더 설정을 복원합니다. 취소는 렌더를 일시 중지하고 소유한 저장 대화상자를 닫습니다. 제한시간 초과와 저장 실패를 렌더 성공으로 반환하지 않습니다. 현재는 Painter 12.1.5 한국어 UI와 PNG만 지원합니다.

전용 샘플에서 16/16 샘플 완료 후 512×512 렌더 PNG를 실제로 저장했습니다. `samples/output/painter-iray-demo.png`는 로컬 결과물입니다.

## 페인팅

`painter_paint_status`는 현재 도구, 브러시 컨트롤의 값·네이티브 허용 범위와 알파·재질·스텐실 슬롯 표시를 읽습니다. `painter_paint_settings`로 `paint`, `eraser`, `smudge`, `clone_relative`, `clone_absolute`, `polygon_fill`, `projection` 도구를 선택하고, 브러시 크기·흐름·횟수 불투명도·간격과 크기/흐름 압력 바인딩을 설정합니다.

`painter_paint_resource`는 `slot:"brush"|"alpha"|"material"|"stencil"`과 검색 결과의 리소스 참조/URL을 받습니다. Paint 레이어의 Content, 레이어 Mask 또는 Paint 효과를 선택한 상태에서 사용합니다. 마스크에서는 브러시·알파·스텐실을 지원하며 다중 채널 재질 슬롯은 없습니다. 실제 Assets/스텐실 선택기 모델의 MIME URL이 정확히 일치하는 항목을 네이티브 마우스 이벤트로 적용합니다. 브러시는 네이티브 설정 변화, 다른 슬롯은 리소스 표시 이름으로 적용을 관찰합니다. 네이티브 적용 URL의 독립적인 재조회는 제공되지 않으며 응답의 `applied_url_readback_available:false`로 구분합니다. 브러시 설정 변화가 없는 재적용은 확인 불가로 실패할 수 있습니다. `resource:null`은 알파·재질·스텐실 슬롯을 네이티브 지우기 버튼으로 초기화하고 표시 변화를 확인합니다. 샘플에서 Basic Soft, Shape Brick 알파/스텐실, Clay Terracotta 재질 적용을 관찰했습니다.

`painter_paint_status(resource_slot_metadata:true)`는 해당 슬롯부터 알파·스텐실·재질 패널까지의 공개 Qt 메타데이터와 안전한 scalar/QUrl property만 읽습니다. 실제 12.1.5의 세 슬롯과 상위 `SourceSelector`에는 관련 URL property/getter가 없었고 `resourceSelected(WeakRef<AbstractResource>)` 등의 시그널만 있었습니다. 설치된 QML `AlgResourceWidget.url` 문서는 별도 QML 위젯의 API이므로 현재 QWidget 슬롯의 URL readback 근거로 사용하지 않습니다. 불투명 C++ 객체 변환이나 비공개 getter는 호출하지 않습니다.

`painter_stencil_input`는 선택된 Paint 레이어의 Content, 레이어 Mask 또는 Paint 효과와 로드된 스텐실에서 `operation:"translate"|"rotate"|"scale"` 및 정규화된 뷰포트 `points`를 받습니다. [공식 S+마우스 조작](https://experienceleague.adobe.com/en/docs/substance-3d-painter/using/painting/paint-tools/paint-brush)을 Painter 내부 Qt 입력으로 전달합니다. 키를 누른 뒤 이벤트 루프를 거쳐 버튼을 누르고, 버튼을 놓은 뒤 S를 해제합니다. 관찰한 2D/3D 프로필에서 크기 변경은 세로 드래그에 반응합니다. `snap90:true`는 회전에 Shift 입력을 추가합니다. 도구는 입력 전달, 지정 대상 픽셀 및 관찰 가능한 브러시·재질·회색 컨트롤의 보존을 확인합니다. 절대 위치·각도·배율의 재조회는 없어 `transform_readback_available:false`와 `result_state:"native_input_delivered_transform_requires_observation"`를 반환합니다. 실패·취소 뒤 변화가 남을 수 있습니다.

`painter_paint_stroke`의 `stencil_gestures:[{operation,points,snap90}]`는 같은 상대 입력을 획 전에 실행합니다. 준비 입력이 지정 채널에 그림을 그리거나 관찰된 브러시·재질 설정을 바꾸면 중단합니다. 이후 획의 성공은 기존과 같이 실제 출력 픽셀 변화로 판정하며, 그 사실만으로 절대 변환 값을 보증하지 않습니다. 2D 샘플에서 같은 획의 적용 범위 이동, 비대칭 스텐실의 방향 회전, 세로 크기 조절 후 출력 범위 변화를 관찰했습니다. 3D 샘플에서도 이동과 세로 크기 조절 후 범위가 바뀌었고, Shift 회전 입력은 비대칭 마스크의 출력 방향을 90도 바꿨습니다. `samples/stencil-quadrant.png`는 해당 비대칭 입력 리소스입니다. 절대 변환 설정·재조회와 네이티브 Reset 제어는 남아 있습니다.

`painter_skew_status`와 `painter_skew_settings`는 Baking 모드에서 선택된 텍스처셋을 네이티브 목록과 대조하고, skew 페인팅 토글·경계 보호·거리·대비 값을 읽고 변경합니다. 하이 폴리 메시, 거리 기반 케이지, 평균 노멀 등의 전제 조건은 `baking_conditions`로 반환합니다. 설정 도구는 베이킹 완료를 주장하지 않습니다. `painter_texture_sets`는 Baking 모드에 paintable stack이 없는 경우에도 목록을 반환하며 `active_stack:null`로 표시합니다. Skew 페인팅 중 실제 활성 스택이 있으면 그 참조를 반환합니다.

UDIM Skew의 opt-in `raster_evidence:"dedicated_skew_stack"` 소스는 실제 native `Skew map` 스택에 정확히 한 `skew_paint_layer`만 있고 Mask·효과가 없을 때만 허용합니다. 공개 JSON exporter의 `blendingMask` documentMap으로 모든 타일을 획 전에 실제 출력·디코딩해야 합니다. 범위는 `dedicated_skew_stack_channel`이며 레이어 Mask 출력과 구분합니다. 이 경로는 아직 Baking/UDIM 실기가 필요하고, 기본 UDIM 경로의 Skew 거절 및 소유 skew undo 미지원은 유지됩니다.

`painter_skew_stroke`는 skew 페인팅이 활성화된 정확한 텍스처셋에서 `tool:"paint"|"eraser"|"polygon_fill"`로 3D 뷰포트 입력을 보냅니다. 전용 `skew_paint_layer`의 `blendingMask` 출력 픽셀 변화를 확인합니다. 기본값 `require_rebake:true`에서는 입력 이후 독점적인 네이티브 베이킹 시작·성공 종료 이벤트와 출력 메시 맵 리소스 가용성까지 기다립니다. 대기 한도는 `rebake_timeout_ms`(기본 30000)입니다. `require_rebake:false`는 자동 재베이킹을 끈 경우의 픽셀 변화만으로 완료할 수 있으며, 응답의 `rebake.completion_established`는 실제 관찰 결과를 별도로 표시합니다. 실패·취소 뒤에도 입력한 변화가 남을 수 있습니다. Skew 작업의 소유 undo/redo는 아직 제공하지 않습니다. 평면 샘플에서 보정 맵의 7060개 픽셀 변화, 네이티브 재베이킹 Success 및 Normal 리소스를 관찰했습니다. 이 샘플은 복잡한 메시의 기울어짐 개선 효과를 입증하지 않습니다.

`painter_paint_stroke`는 명시한 Paint 레이어의 Content, 레이어 Mask 또는 Paint 효과에 네이티브 뷰포트 입력을 전달하고, 실제 출력 픽셀이 바뀌었는지 확인하는 비동기 작업입니다. 대상과 상위 그룹은 표시돼 있어야 합니다. 숨긴 Paint Content도 출력 픽셀 변화를 확인할 수 없었으므로 입력 전에 거부합니다.

Paint 효과는 효과 자체의 UID를 선택하며 `target`은 실제 Content/Mask 소속과 같아야 합니다. 효과와 상위 레이어·그룹은 표시돼 있어야 합니다. 픽셀 관찰은 부모 레이어의 합성 채널 또는 합성 마스크 출력이므로 응답의 `raster_uid`는 부모 UID, `raster_scope`는 `composed_layer_channel` 또는 `composed_layer_mask`입니다. 샘플에서 Content 효과는 5,188픽셀, 회색 값 0.5의 Mask 효과는 5,460픽셀을 바꿨고, 각각 소유 실행 취소·재실행이 이전·이후 출력 해시를 복원했습니다.

`target:"mask"`는 Fill·Paint·Group 등의 기존 마스크를 선택합니다. 레이어와 상위 그룹은 표시돼 있어야 하며 마스크를 자동 생성하거나 표시 상태를 바꾸지 않습니다. 마스크 출력 경로는 공식 `mask` 이름을 사용하므로 `channel_identifier`는 생략하거나 `"mask"`로 지정합니다. `mask_value:0.5`와 같은 선택적 값은 네이티브 회색 숫자 입력을 확정하고 읽어 확인합니다. `painter_paint_settings`에서도 마스크를 선택한 뒤 `mask_value`를 설정할 수 있습니다. 샘플의 흰색 획은 6,520픽셀을 바꿨고, 회색 값 0.5의 출력은 최대 밝기 127인 6,324픽셀이었습니다. Fill 색상 소스는 유지됐으며 마스크 획의 소유 실행 취소·재실행도 픽셀 상태를 복원했습니다.

```json
{
  "node": "painter_layer_tree가 반환한 현재 node 참조 객체",
  "viewport": "2d",
  "tool": "paint",
  "points": [[0.4, 0.5], [0.5, 0.5], [0.6, 0.5]],
  "pressures": [0.2, 0.6, 1.0],
  "brush_settings": {"size": 10, "spacing": 20, "size_pressure": true},
  "channel_identifier": "baseColor",
  "result_path": "C:/path/to/substance-mcp/samples/output/paint-stroke.png"
}
```

기본 `coordinate_space:"normalized_viewport"`의 원점은 뷰포트 왼쪽 위이며 각 성분은 0~1입니다. 화면 확대·이동에 영향을 받는 뷰포트 좌표입니다. `frame_view:true`는 선택한 뷰포트의 네이티브 전체 보기 명령을 사용합니다. 압력 배열을 생략하면 마우스 입력을 사용하고, 지정하면 각 점에 대응하는 Tablet 이벤트를 전달합니다. 클론 도구는 같은 좌표계의 `clone_source:[x,y]`가 필요합니다. Polygon Fill의 `polygon_mode`는 `triangle`, `polygon`, `mesh`, `uv_chunk`이며 설정 또는 스트로크 도구에서 지정합니다. 생략하면 현재 네이티브 채움 모드를 사용합니다.

`coordinate_space:"mesh_uv"`는 현재 문서의 메시를 공식 API로 임시 OBJ로 내보내고 대상 재질의 UV를 삼각형 무게중심 좌표로 실제 3D 위치에 대응시킵니다. 원본 메시 파일이 나중에 바뀌어도 열린 문서의 내보내기를 사용합니다. Painter 12.1.5 기본 카메라의 `Orthographic`·`Perspective` 투영을 지원합니다. SDK의 XYZ Euler 각은 `Rx*Ry*Rz`로 변환하며 반환되는 대체 Euler 표현도 처리합니다. 정사영에서는 배율과 장면 반지름, 원근에서는 점의 카메라 깊이와 세로 시야각을 이용합니다. 실제 3D 뷰포트 크기로 입력 위치를 계산하고, 입력 중 카메라 위치·회전·시야각·배율이 바뀌면 중단합니다. 일반 프로젝트의 UV는 0~1 타일이며, UDIM Content 입력은 선언된 타일을 포함한 절대 UV를 사용합니다. V는 아래에서 위로 증가합니다. `viewport`를 생략하면 3D를 사용합니다. 다른 가져온 카메라를 뷰포트에 선택한 경우 기본 카메라와의 일치 여부는 아직 확보되지 않았습니다.

예를 들어 샘플 평면에서는 카메라 `position:[0,20,0]`, `orthographic_height:3.2`를 설정한 뒤 `painter_paint_stroke`에 `coordinate_space:"mesh_uv"`, `points:[[0.75,0.7]]`을 전달합니다. 반환되는 `mesh_mapping`에는 실제 UV·면 인덱스·3D 위치·뷰포트 점·카메라·메시 스냅샷 해시가 있습니다. 겹친 UV 섬은 `mesh_face_indices`로 각 점의 내보낸 OBJ 면 인덱스를 지정해야 하며, 이 인덱스는 영구 Painter 면 ID가 아닙니다. 3D에서는 뒷면·가려진 면을 거부하며, 모든 메시 입력에서 화면 밖 점·변위/테셀레이션을 거부합니다. 크기와 삼각형-점 조회량에도 한도가 있습니다. 3D 메시 입력은 전체 보기를 함께 사용할 수 없고, 모든 메시 입력은 스텐실 변환 입력을 함께 사용할 수 없습니다. 점 사이의 선은 네이티브 뷰포트 보간이므로 여러 면을 가로지르는 연속 UV 선을 보장하지 않습니다.

`coordinate_space:"mesh_position"`에서는 `points:[[x,y,z],...]`로 실제 문서 메시의 내보낸 OBJ 좌표를 전달합니다. 음수도 허용하며, UI 화면 좌표나 원본 파일의 다른 단위로 변환하지 않습니다. 각 점은 대상 재질의 삼각형 표면에서 `max(1e-6,scene_radius*1e-6)` 이내여야 합니다. 이 허용 오차 안에서 면에 투영한 위치·UV·수직 거리·무게중심 좌표를 반환합니다. 멀리 떨어진 점을 가장 가까운 면으로 자동 이동하지 않습니다. 일치하는 표면이 없거나 UV가 없는 면·지원되지 않는 UV 타일이면 입력 전에 실패합니다. 정사영·원근 및 가림 검사는 UV 입력과 같습니다.

`tool:"clone_relative"|"clone_absolute"`의 `clone_source`는 스트로크와 같은 좌표계를 씁니다. 메시 UV에서는 두 숫자, 메시 위치에서는 세 숫자로 원본점을 지정합니다. 선택적으로 `clone_face_index`를 지정할 수 있습니다. 스트로크 점과 원본점은 같은 메시 내보내기·카메라 상태로 변환하고 원본점의 변환 결과는 `mesh_mapping.clone_source`에 반환합니다. 복제할 원본 픽셀이 없으면 입력이 전달돼도 픽셀 변화가 없어 실패할 수 있습니다.

면 인덱스는 기하 조회 대상을 지정하지만, 네이티브 뷰포트가 동일한 깊이의 다른 면을 고르도록 강제하지는 않습니다. 가장 가까운 교차 면 중 다른 재질·UV 표면이 있거나 명시한 면 밖의 경계 교차가 있으면 `mesh_target_pick_ambiguous`로 중단합니다. 이런 경우 겹침이나 이음새에서 떨어진 점을 지정해야 합니다.

전용 평면에서 카메라 위치와 배율을 바꿔 UV (0.2,0.3)의 짧은 획과 (0.75,0.7)의 단일 점을 그렸습니다. 512 PNG의 알파 가중 중심은 예상 위치에서 각각 0.02픽셀, 0.03픽셀 이내였고 실제 픽셀이 변했습니다. 단일 점은 표준 MCP 연결에서도 완료됐습니다. 결과는 `samples/output/mesh-uv/stamp-20-30-offset.png`와 `stamp-75-70-single.png`입니다. 2D 확대/이동은 아래의 현재 화면 4점 측정 경로로 연결하며 직접 카메라 getter는 제공하지 않습니다. 3D 위치 입력과 UDIM Content 입력은 아래의 별도 범위를 따릅니다.

2D 고정 프레임 경로는 `viewport:"2d", frame_view:true`로 연결했습니다. Windows Painter 12.1.5의 실제 `TextureViewer/SHOW_ENTIRE_MESH/F`, 505×914 논리 픽셀·DPR 1 프로필만 사용합니다. 실제 전경 창과 가림 여부, F의 단 한 번의 triggered 신호, 같은 뷰포트/액션, `hasPendingAnimation:false`, 100ms 이상 간격으로 동일한 U0/V0 축·V1 격자 픽셀을 확인해야 합니다. 이후에도 같은 위치의 엄격한 축/격자 색 분류가 유지돼야 하며, 표시 RGB 값의 완전한 동일성은 요구하지 않습니다. 크기나 격자만 일치한다고 임의 세션에서 좌표 입력을 허용하지 않습니다. `painter_uv_frame`의 성공은 이 프레임 관찰만 뜻합니다.

UV 메시 획은 자동으로 OS 전경을 가져오지 않습니다. 필요하면 먼저 `painter_uv_frame(request_activate:true)`로 보이는 Painter QWindow의 정상 `requestActivate()`를 한 번 요청할 수 있습니다. 이벤트 루프 뒤에도 실제 Windows 전경이 Painter가 아니면 F/그리기 입력 전에 `uv_viewport_not_foreground`, `manual_activation_required:true`로 중단하므로 사용자가 Painter를 직접 활성화해야 합니다. 이 요청이 거절된 실제 사례에서도 F와 그리기는 0건이었습니다. Windows foreground-lock 우회나 다른 앱 입력은 사용하지 않습니다.

일반 고정 프레임 메시 입력에는 현재 세션·문서·뷰포트·스택·내보낸 메시 SHA·정확한 타일 집합에 묶인 네이티브 래스터 보정도 필요합니다. 명시적인 `calibrate_uv_frame:true`는 Paint Content의 tile 1001 안 `[0.1,0.9]` 영역에 서로 떨어진 비공선 UV 점 3~8개를 별개의 작은 점으로 그립니다. 일반 마우스 paint·브러시 크기 1 이하·512px 근거를 요구하며, 모든 타일의 실제 출력 변화가 요청한 UV/타일과 2/512 UV 이내에서 유일하게 대응해야 보정을 등록합니다. 보정 점은 문서 편집이며, `history.available:true`로 반환된 경우에만 해당 소유 참조로 취소할 수 있습니다. reload/reopen은 보정을 잃습니다. 이 고정 경로는 tile 1001이 있는 UV-tile Content 프로젝트와 그 타일의 보이는 점만 지원하고 다른 타일은 거부합니다. 이 프로필로 임의 pan/zoom/회전, 다른 창 크기/DPI, 일반 단일 타일 프로젝트를 추론하지 않습니다. 2D 그림은 겹친 UV의 공유 텍스처 픽셀에 적용되며 한 3D 면만 분리하지 않습니다.

설치된 JS `alg.display`에서는 `state/get/set/getState/setState`가 모두 undefined였고, 공개 Qt 스크롤 값에서도 UV 카메라 변환을 얻지 못했습니다. 실제 Painter 전경을 사용자가 유지한 뒤 고정 경로의 UV 보정 3점이 각각 14픽셀을 바꾸고 요청 UV와 512px 기준 0.5픽셀 차이로 대응됐습니다. tile 1002는 바뀌지 않았으며 owned undo가 두 타일의 원래 decoded 해시를 정확히 복원했습니다. 전경 거절과 최초의 후속 RGB 동일성 가드 실패에서는 그리기 입력이 0건이었습니다. `painter_paint_status.uv_coordinate_mapping`은 직접 getter의 부재와 실제 측정된 세션 보정 상태를 구분합니다.

별도 `painter_uv_calibrate` 경로는 현재 2D 화면에서 실제로 관찰한 canvas 점 네 개를 `screen_points:[[x,y],...]`의 논리 픽셀로 받습니다. F나 예측 UV를 보내지 않습니다. 크기 1 이하의 현재 브러시를 사용하며 점들은 서로 64픽셀 이상 떨어져야 하고 첫 세 점은 뷰포트 면적의 1% 이상 double-area를 이뤄야 합니다. UV-tile Content 스택의 최상단에 고유한 임시 Paint 레이어를 만들고, 한 점씩 그린 뒤 모든 타일의 512px BaseColor 출력을 읽습니다. 매 점이 정확히 한 타일의 작은 연결 성분 하나로 측정돼야 하며, 첫 세 native UV 중심으로 affine을 맞추고 독립 네 번째 점의 오차가 2텍셀 이하여야 합니다.

그 결과만으로 좌표 입력을 승인하지 않습니다. 네 점 전체가 포함된 소유 native macro의 undo, 모든 원래 타일 해시의 정확한 복구, 임시 레이어만 삭제, 기존 노드/소스 및 선택/도구 복원을 확인한 뒤에만 승인합니다. 실패·취소도 소유 정리를 시도하고 남은 임시 UID를 반환하며, 사용자 편집·의존성이나 소유권 불확실성이 있으면 임의 undo/삭제를 하지 않습니다. 승인된 보정은 세션·문서·스택·메시 SHA·타일 집합·native 뷰포트·크기/DPR에 묶이며, 실제 Painter 입력·뷰포트 액션·뷰포트 변경으로 만료됩니다. `frame_view`를 생략한 2D `mesh_uv/mesh_position` 및 같은 좌표계 clone 원본점에서 측정 점들의 화면 convex hull 안만 사용합니다. 현재 뷰를 바꾼 뒤에는 다시 측정해야 하며, 일반 단일 타일 프로젝트와 측정 영역 밖을 지원한다고 주장하지 않습니다. 현재 F 프레임을 유지한 첫 실기에서 네 점은 각각 14픽셀로 측정됐고 독립 네 번째 오차는 0텍셀이었습니다. 보정 점 owned undo·임시 UID632 삭제 뒤 두 타일의 기존 decoded 해시가 정확히 복원됐습니다. 이어 frame_view 없이 UV (0.5,0.5)에 그린 획의 native PNG 중심도 정확히 (0.5,0.5)였고, 1001만 16픽셀 바뀐 뒤 owned undo가 두 타일의 해시를 정확히 복구했습니다. 후속 실기에서는 F 없이 pan과 zoom을 모두 바꿨고, 축 위치와 canvas 변화 및 두 타일 텍스처 해시 보존을 확인했습니다. 바뀐 뷰에서 새 네 점의 독립 네 번째 오차는 0.476텍셀이었으며, 보정 owned undo와 임시 UID886 삭제가 정확히 원래 두 타일을 복구했습니다. 이어 UV (0.5,0.5) 획은 실제 PNG 중심 오차 0.125텍셀, 1001의 17픽셀 변경·1002 불변으로 읽혔고 owned undo가 두 타일 원래 해시를 정확히 복원했습니다.

원점과 크기가 다른 `samples/uv-offset-plane.obj`에서도 UV (0.3,0.6)의 중심 오차가 0.03픽셀 이내였습니다. `samples/output/mesh-uv-offset-demo.spp` 저장·재열기 뒤 PNG의 알파와 8비트 premultiplied RGBA가 일치했습니다. PNG 파일 바이트와 원래 RGBA 일부 가장자리 RGB는 일치하지 않았으므로 파일 자체의 동일성을 주장하지 않습니다. 비교 출력은 `offset-rectangle.png`와 `offset-rectangle-reopened.png`입니다.

같은 직사각형 메시의 원근 카메라에서 위치를 옮기고 시야각 50도를 사용한 입력은 0.03픽셀 이내였습니다. 세 축을 `rotation:[-35,25,15]`로 회전하고 시야각을 65도로 바꾼 원근 입력도 0.10픽셀 이내였으며, 같은 회전의 정사영 입력은 0.03픽셀 이내였습니다. 각 점은 실제로 38·36·34픽셀을 바꿨습니다. 정사영 회전 입력은 표준 MCP 연결에서도 완료됐습니다. 해당 출력은 `perspective-top.png`, `perspective-oblique.png`, `orthographic-oblique.png`이며 샘플 문서는 `samples/output/mesh-uv-camera-demo.spp`입니다.

3D 위치 입력은 같은 메시에서 원근 `[1.4,2,0.2]`와 정사영 `[-0.2,2,-4.6]`을 사용해 각각 14·34픽셀을 바꿨고, 예상 UV 출력 중심과의 차이는 0.07·0.03픽셀 이내였습니다. 표면에서 0.01 떨어진 점은 `mesh_position_target_missing`, 삼각형 경계에서 한 면만 강제 지정한 점은 `mesh_target_pick_ambiguous`로 실패했으며 두 경우 모두 마우스 입력은 0건이었습니다. 같은 경계의 동일 UV·노멀을 가진 두 삼각형을 함께 허용한 입력은 36픽셀을 바꾸고 중심 오차 0.03픽셀 이내로 완료됐습니다.

원근의 메시 위치 상대 복제는 표준 MCP 연결에서 17픽셀, 정사영의 메시 UV 절대 복제는 34픽셀을 바꿨습니다. 새 픽셀의 예상 목적지 중심 오차는 각각 0.17·0.19픽셀 이내였으며 원본 영역의 가시 RGBA·알파는 그대로였습니다. 출력은 `samples/output/mesh-uv/position-oblique.png`, `position-orthographic.png`, `position-native-diagonal.png`, `position-clone-relative.png`, `uv-clone-absolute.png`에 있습니다. 두 새 Paint 레이어를 포함한 전용 문서는 `samples/output/mesh-position-demo.spp`로 저장했습니다.

`painter_uv_navigate`는 [공식 2D navigation](https://experienceleague.adobe.com/en/docs/substance-3d-painter/using/interface/viewport/viewport)의 Alt+중간 버튼 pan / Alt+오른쪽 버튼 zoom을 관찰한 canvas 논리 픽셀 경로로 전달합니다. F·전경 활성화·OS 마우스 주입을 하지 않으며 기존 크기 1 이하 브러시와 선택된 UV-tile Paint Content, Windows Painter 12.1.5/DPR 1 전경을 요구합니다. 타일 출력 뒤 두 native 화면이 안정되고 U0 또는 V0 축을 관찰할 수 있어야 입력합니다. 완료에는 축 위치/가시성과 canvas 픽셀 변화, 모든 타일 decoded 해시 및 관찰된 브러시·재질 값의 보존을 요구합니다. 이 입력은 보정을 만료시키며 새 affine 승인 전에는 UV mapping을 허용하지 않습니다. 실제 pan과 zoom은 F 없이 각각 canvas 54,461개·29,317개 픽셀과 native 축 위치를 바꿨고 두 타일의 decoded 텍스처 해시와 브러시·재질 값은 유지했습니다.

UDIM 프로젝트의 3D Content 입력에서는 `coordinate_space:"mesh_uv"`에 타일을 포함한 절대 UV를 지정합니다. 예를 들어 `[1.3,0.6]`은 1002 타일의 로컬 UV (0.3,0.6)입니다. `mesh_position`도 조회한 표면의 실제 UV 타일을 반환합니다. 선언되지 않은 타일, 공유 타일 경계의 모호한 점은 입력 전에 거부합니다. 2D는 정규화된 화면 좌표, 세션 보정이 완료된 tile 1001 고정 프레임 경로 또는 위의 native affine 보정이 승인된 현재 화면 영역을 사용합니다. 업데이트 전의 MCP 연결은 이전 입력 스키마를 캐시하므로 새 도구·인자를 사용하려면 MCP 서버를 재연결하세요. Painter 플러그인의 `painter_bridge_reload`만으로 기존 stdio 서버의 도구 스키마가 갱신되지는 않습니다.

UDIM 획의 근거는 공식 Python 텍스처 출력으로 읽은 `raster_scope:"composed_stack_channel"`입니다. 레이어 단독 픽셀과 구분하며, 대상 Paint 레이어/효과의 정확한 선택을 지키면서 해당 스택 채널의 모든 타일을 비교합니다. 빈 Paint 레이어도 합성 스택의 실제 출력을 baseline으로 읽습니다. `changed_tiles`는 각 타일의 변경 픽셀 수이며, 소유 undo/redo는 모든 타일의 디코딩된 해시를 함께 확인합니다. `result_path:".../stroke.png"`는 `stroke.1001.png`, `stroke.1002.png` 등의 이름 기준이고 실제 경로는 `files`에 반환합니다. 출력 해상도는 2의 거듭제곱이며 전체 16,777,216텍셀까지 읽습니다. UDIM Content의 상대 스텐실 입력도 같은 타일별 출력에 연결했습니다. 별도의 private baseline 파일을 쓰고 실제 Painter 전경을 유지해야 하며, 입력 중 모든 타일 해시와 관찰 가능한 브러시·재질 값이 그대로여야 합니다. 이 UDIM 스텐실 확장은 아직 별도 native 실기를 거치지 않았으며 절대 변환 값은 재조회하지 않습니다. 기본 합성 스택 경로는 Mask·Skew 근거로 사용하지 않습니다. 별도 native Mask 출력·async undo는 아래 범위에서 확인했으며 UDIM Skew는 아직 실기 미확인입니다.

`raster_evidence:"native_layer_export"`는 전후의 명시적 layer/mask UI 출력을 같은 paint job 안에서 비동기로 읽는 별도 경로입니다. 이미 Painter가 실제 전경이어야 하며, native 해상도가 요청한 `evidence_resolution`과 일치하는 모든 타일 PNG를 획 전에 디코딩해야 합니다. Content는 기존 `painter_layer_export`에서 관찰한 정확한 `native_channel_name`을 받고 `channel_identifier`는 생략합니다. SDK 채널 별칭을 추론하지 않습니다. Mask는 정확히 `파일로 마스크 내보내기` 액션을 사용하며 Content 합성 출력을 대신 쓰지 않습니다. 출력 없는 빈/제외 타일도 임의의 투명 이미지로 만들지 않습니다. 한국어 Painter 12.1.5의 Mask 저장창·PNG·UDIM 파일명은 아래 실제 사례로 확인했으며, 이 경로의 stencil·Baking Skew 연계는 남아 있습니다.

`painter_paint_raster`는 같은 native export를 획 없이 따로 읽는 경로입니다. 이미 선택된 정확한 대상/Content·Mask와 실제 Painter 전경이 필요합니다. 모든 native 타일 PNG가 실제 해상도로 출력·디코딩돼야 하며 효과는 owner 출력을 읽은 뒤 원래 효과 선택을 복원합니다. `result_path`를 생략하면 private 출력의 decoded 해시/타일 정보만 반환하며, 지정하면 native PNG 그대로 `.1001.png` 등의 파일로 복사합니다. Mask는 한국어 12.1.5의 `QFileDialog`/`채널 내보내기`/AcceptSave·AnyFile·PNG와 `node-<uid>_mask(.$udim).png` 이름 기준을 확인했습니다. 알 수 없는 프로필은 실패하며, 성공한 raster 읽기 자체가 페인팅이나 history 소유권을 뜻하지는 않습니다.

획·효과가 없는 임시 Black Mask는 native export가 두 타일을 처리하고도 파일을 만들지 않아 제한시간으로 실패했습니다. 로그의 `MaskState 1 ChannelState 0` 및 출력 생략은 [Adobe의 빈 채널/레이어 export 규칙](https://experienceleague.adobe.com/en/docs/substance-3d-painter/using/interface/layer-stack/flatten-layers)과 일치합니다. 자동으로 Fill 효과를 넣거나 누락 타일을 합성하지 않습니다. 소유 임시 레이어의 Mask에 실제 Raw 0.25 Fill 효과와 그 위 Paint 효과를 명시적으로 만든 경우에는 1001·1002의 512×512 native mask PNG가 모두 출력됐습니다. 정규화된 2D 입력 한 획은 1001의 960픽셀을 바꾸고 1002는 그대로였으며, 근거 범위는 부모 레이어의 `composed_layer_mask`입니다. 이후 소유 undo로 모든 타일 해시를 복원하고 임시 레이어·효과만 삭제했으며 원래 루트·Content 선택·dirty 문서를 유지했습니다. 개별 효과 단독 raster나 2D mesh UV Mask 입력의 성공으로 확대하지 않습니다.

새 `painter_uv_mask_calibrate(node, screen_points)`는 이 native Mask raster/async undo를 별도의 4점 보정 경로에 연결한 소스 구현이며 아직 설치·실기를 거치지 않았습니다. 이미 선택된 원래 Mask 또는 Mask Paint 효과의 실제 512px PNG를 모든 타일에서 먼저 읽습니다. 빈/상수 Mask가 파일을 내지 않으면 임시 보정 레이어를 만들기 전에 실패하며, 원래 Mask에 Fill이나 보정점을 넣지 않습니다. 이어 소유한 최상단 임시 Paint 레이어에 Black Mask, 명시적인 Raw 0.25 또는 0.75 Fill-mask, 그 위 Paint 효과를 만듭니다. 값은 현재 실제 paint grayscale과 다른 쪽을 고르며 현재 Mask 브러시 크기는 1 이하여야 합니다. 모든 점은 이 임시 Paint 효과에만 보냅니다. 타일별 native Mask PNG로 점마다 작은 연결 성분 하나를 읽고, 첫 세 점으로 affine을 측정한 뒤 독립 네 번째 점이 2텍셀 안에서 일치해야 합니다. Content 보정을 Mask에 재사용하지 않습니다.

새 Mask 경로의 승인은 동일 job 안의 native async owned undo와 모든 임시 Mask 타일 해시 복구, 임시 UID만 삭제, 원래 Mask의 모든 decoded 타일 바이트·해시 재일치, 원래 트리·전체 native source 값·선택·도구·브러시/재질 값 및 native view 복원을 모두 요구합니다. 두 번 안정된 원래 canvas 픽셀을 제한된 커서 영역 밖에서 정확히 대조하고, 원래 Mask와 임시 Mask의 U0/V0 축 및 측정 좌표의 V1 grid 위치가 같아야 합니다. V1 색 분류는 기존 12.1.5 관찰값을 재사용하며 확대율이나 좌표를 만들어내지 않습니다. 현재 DPR 1, 보이는 U0/V0·V1 격자, 최대 256개 스택 노드와 측정 hull 안으로 제한됩니다. 창 크기 하나로 다른 세션을 승인하지 않으며 F나 카메라/브러시 설정 변경도 하지 않습니다.

승인 결과는 원래 Mask/effect UID와 owner UID, 세션·문서·스택·메시·타일·뷰포트·크기/DPR 및 native 입력 수명에 별도로 묶입니다. `painter_paint_stroke`의 `target:"mask", viewport:"2d", coordinate_space:"mesh_uv", frame_view:false, raster_evidence:"native_layer_export"`에서만 사용하며, 고정 F 또는 Content 승인으로 진행하지 않습니다. 현재 상태는 `painter_paint_status.uv_coordinate_mapping.mask_affine_calibration`에서 읽습니다. 이 새 보정과 후속 실제 UV 획·owned undo의 통합 실기는 남아 있습니다. 취소는 다음 점을 막고 이미 수락된 export/owned undo가 끝난 뒤 소유 정리를 진행합니다. native slot 반환이 불명확하면 `outcome_unknown`으로 남기며 임시 UID와 native 출력 staging 디렉터리를 보존하고 승인하지 않습니다.

Mask baseline export 전과 각 보정점 입력 전에는 공통 Windows capture의 실제 native rectangle·DPI·전경·전체 뷰포트 Z-order 가드를 재사용합니다. 화면 읽기 전후와 후속 affine UV 획에도 같은 가드를 적용합니다. 다른 최상위 창이 일부라도 덮으면 `capture_occluded`로 거절하며 overlay를 바꾸거나 예외 처리하지 않습니다. 이 가드 연결 역시 아직 설치·실기 전 소스 상태입니다.

native layer/mask 획에서 정확히 하나의 완전한 소유 macro가 확인되면 별도 `native_raster_history` 참조를 반환합니다. `painter_paint_raster_history(action:"undo"|"redo", target:ref)`는 정확한 native 명령 객체·전체 자식 트리·index/count와 실제 문서 UUID·선택·타일/해상도·map 정체성을 지키고, 실행 전 같은 native layer/mask export가 소유 해시와 일치해야만 한 번 undo/redo합니다. 실행 뒤에도 같은 경로로 모든 타일의 정확한 복구를 확인합니다. 일반 history의 동기 합성 출력은 대신 사용하지 않습니다. 참조 갱신은 `painter_paint_raster_history_status`로 하며, 실행 후 실패·취소는 상태를 unknown으로 두고 임의 재시도하지 않습니다. 위 두 타일 Mask 사례의 async undo는 전체·개별 타일 baseline 해시를 정확히 복원했고 job cleanup 오류도 없었습니다. 이 별도 경로의 redo는 연결돼 있으나 아직 실기 미확인이고, Skew undo도 미지원입니다.

전용 `samples/udim-plane.obj`에서 UV (1.3,0.6)은 1002의 13픽셀, 메시 위치 (-1.5,0,-1)은 1001의 13픽셀을 바꾸고 각각 반대 타일은 유지했습니다. 알파 중심의 예상 위치 오차는 0.04픽셀 이내였고 두 획의 undo/redo는 각 획 전후의 전체 타일 해시를 정확히 복원했습니다. `samples/output/udim-current/udim-paint-demo-20261015.spp` 저장·재열기 뒤 두 타일의 알파는 같았습니다. 1001의 premultiplied RGBA는 같았지만 1002는 한 픽셀의 RGB가 8비트 값 1만큼 달라졌으므로 저장 전후의 정확한 픽셀/파일 동일성은 주장하지 않습니다.

픽셀 비교는 투명 영역의 숨은 RGB 변화를 제외합니다. 선택·도구·뷰포트 크기·편집 모드가 바뀌면 중단하며, 입력 수락만으로 성공을 반환하지 않습니다. 현재 브러시의 해당 채널이 꺼져 있거나 화면의 메시를 빗나가면 `stroke_pixels_unchanged`로 실패할 수 있습니다. 취소·실패 뒤 이미 그려진 내용은 남을 수 있습니다. 기존 결과 파일 교체는 `overwrite:true`가 필요합니다.

전용 샘플에서 압력 0.2와 1.0의 획 굵기가 달라졌으며, SPP 저장·닫기·재열기 뒤 출력 PNG가 저장 전 결과와 바이트 단위로 일치했습니다. Paint 레이어 독립 복제의 출력도 원본과 일치했습니다. 지우개·스머지·클론·Polygon Fill은 실제 픽셀 변화가 확인됐습니다. 로컬 결과는 `samples/output/paint-reopened.png` 및 `paint-clone_absolute.png` 등입니다. 다른 도구의 실행 관찰은 현재 세션 capability와 작업 결과를 확인하세요.

Path 입력은 `tool:"path_paint"|"path_fill"|"path_ribbon"|"path_eraser"|"path_smudge"`로 선택합니다. `viewport:"3d"`에서 최소 두 점을 개별 클릭하고 Enter로 네이티브 편집을 끝냅니다. 뷰포트를 생략하면 Path 도구는 3D를 사용합니다. 점은 메시가 보이는 화면 위치여야 합니다. 기존 path 위의 클릭은 그 path를 편집할 수 있으며, 현재 계약은 개별 path ID·삭제·복제·정점 좌표 설정을 제공하지 않습니다. 여러 자식 명령이 생겨도 브리지 소유 묶음 전체의 명령 트리를 식별하면 소유 히스토리 참조를 발급합니다. 전용 샘플의 3D Paint along path 입력에서 6,539픽셀 변화와 실제 곡선 PNG(`samples/output/paint-path.png`)를 확인했습니다. SPP 저장·닫기·재열기 뒤 출력 PNG(`paint-path-reopened.png`)도 저장 전과 바이트 단위로 일치했습니다. 다른 Path 종류의 개별 실행 결과는 별도 확인해야 합니다.

## 스트로크 실행 취소·재실행

기본 raster 경로의 `history.available:true`는 브리지 획 하나만 포함한 네이티브 히스토리 그룹을 식별했다는 뜻입니다. 그 `history.ref`를 `painter_history_undo`의 `target`으로 전달하고, 완료 결과의 갱신된 `target`을 `painter_history_redo`에 전달합니다. `painter_history_status`는 현재 네이티브 위치·명령과 실행 가능한 소유 참조를 읽습니다. `native_layer_export`는 별도 `native_raster_history` 참조와 `painter_paint_raster_history`를 사용하므로 일반 도구에 전달하지 않습니다. 늦게 발생한 문서 이벤트로 참조 revision이 달라지면 해당 history 상태 도구에서 참조를 갱신하세요.

네이티브 묶음과 모든 자식 명령의 정체성·병합 ID·트리 구조·히스토리 위치 및 대상 픽셀을 확인합니다. 응답의 `native_child_count`는 묶음의 직접 자식 수, `native_command_count`는 묶음을 포함한 전체 명령 수입니다. 다른 편집이 끼었거나 세션/문서가 바뀌면 동작을 거부합니다. 스트로크 진행 중 사용자 입력이 들어오면 입력을 중단하며 소유한 실행 취소 참조를 발급하지 않습니다. 취소·재실행 중에도 사용자 입력을 감시합니다. 성공은 취소 전/후 픽셀 해시가 해당 스트로크의 기록과 일치해야 합니다. 현재는 브리지 스트로크만 지원하며, 일반 레이어 편집의 실행 취소를 이 도구로 대신하지 않습니다.

전용 샘플에서 취소·재실행이 각각 획 전·후 픽셀로 복원됐고, 후속 레이어 생성·Polygon Fill이 있는 경우 이전 획의 취소 요청이 `history_changed`로 거부됐습니다. 표준 MCP 연결을 통한 5점 Path 스트로크는 네이티브 자식 명령 5개와 12,183픽셀 변화를 만들었으며, 묶음 전체의 취소·재실행이 각각 획 전·후의 정확한 픽셀 해시를 복원했습니다.

## 복원

`--uninstall`은 설치 기록의 해시와 일치하는 새 플러그인 파일만 제거합니다. 사용자가 수정한 파일은 보존합니다. `--restore-backup <절대 경로>`는 해당 Painter의 `python/mcp-next-backups` 안에 있는 백업만 복원합니다. `--migrate-legacy`는 식별된 기존 MCP startup과 `painter_plugin.py`를 백업으로 이동하며, 이미 실행 중인 기존 서버의 종료에는 Painter 재시작이 필요합니다.

## Support

Questions and bug reports: [issues](https://github.com/muhwagwa0112/substance-mcp-development-plan/issues).

If the project is useful to you, you can support its continued development on [Ko-fi](https://ko-fi.com/muhwagwa0112).

## License

[MIT](LICENSE). Adobe, Substance 3D Painter, Substance 3D Sampler, and Substance 3D Designer are trademarks of Adobe Inc.; this project is not affiliated with or endorsed by Adobe.
