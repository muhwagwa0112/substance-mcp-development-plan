# Substance MCP 코드 수정 명세

기준일: 2026-11-15 UTC. 상태: **구현 준비 명세 PASS — 품질·자동화·안정성 독립 검수의 고정 범위에서 미해결 blocker 0건.** 실제 구현·앱 실행·테스트·배포 상태와 구분한다.

## 1 목적과 기준 소스

목표는 Painter·Sampler·Designer의 기존 구현을 유지하면서 고품질 재질의 생성·편집·베이크·출력·후행 앱 적용을 끝까지 자동화하는 것이다. 이 명세는 실제 변경할 함수, 내부 데이터 모델, 오류 분기, 작업 순서와 직접 확인할 반례를 정한다. 설계·검수 단계에서는 실행 코드·공개 계약·의존성을 변경하지 않았다. 이후 사용자 지시에 따라 이 수정 명세를 GitHub에 반영하며, 실행 코드 구현은 별도 단계다.

| 대상 | 고정 기준 | 용도 |
|---|---|---|
| `muhwagwa0112/substance-mcp-development-plan` | `codex/implementation-checkpoint`, `ca550f3efc82cfc111766e83f1bcf4fe436981bc` | 세 MCP, 공통 런타임, 호스트 플러그인 |
| 같은 저장소 `main` | `254ba75dced1e0c677eaf028ec9b2cd210db6110` | 원래 69개 기능군의 범위. 구현 완료 증거가 아님 |
| `muhwagwa0112/sp-ai-projector` | `main`, `4f47c14cb1a942839f0560a3cae90320a6b87a96` | AI 투영·PBR 채널·비동기 적용의 결합 대상 |

두 구현 기준의 HEAD는 이번 요청 시작 시 다시 확인했으며 앞선 검토와 같았다. 기존 Qt main-thread 실행, native job/cancel, 객체 참조, 부분 실패, Designer typed codec, Painter bake, Sampler batch를 재사용한다. API 존재·코드 구현·실기 성공·외관 적합은 별도의 상태다. 저장소 README의 과거 실기 기록을 이번 실행 결과로 사용하지 않는다.

이 명세의 새 함수·클래스·파일명은 **구현 제안**이다. Adobe 함수처럼 표시하지 않는다. native 호출은 현재 adapter와 확인된 공식 API만 사용한다. 제품 외부 MCP runtime에는 Adobe 객체를 import하지 않는다.

## 2 검수 범위와 완료 조건

이번 준비 단계의 합격 조건은 다음으로 고정한다.

1. 앞선 개선 항목마다 수정 파일·함수·알고리즘·입출력·직접 반례가 연결돼 있다.
2. 원본 데이터 손실, 중복 쓰기, 부분 결과의 거짓 성공을 유발하는 분기가 남지 않는다.
3. 품질 계약이 요청 영역·채널·정밀도·실제 파일·표시 재질을 연결한다.
4. 장시간 작업의 조회·취소·재개와 결과 불명 처리가 유한한 상태 전이로 정의된다.
5. 실제 앱에서만 확인할 수 있는 동작은 구현 준비 판정과 분리한다.
6. 무관한 리팩터링, 새 테스트 프레임워크·CI·반복 품질 게이트, 무제한 자동 재시도는 추가하지 않는다.

품질·자동화·안정성 검수역은 이 범위에 한해 반려한다. 반려된 설계와 그 직접 영향만 수정하고 재검토한다. 동일한 미해결 지적을 세 번 수정해도 해결하지 못하면 근거와 선택지를 남긴다. 실제 앱이 없는 상태에서 실기 완벽 판정은 발급하지 않는다.

## 3 변경 묶음과 의존 관계

| 묶음 | 내용 | 선행 |
|---|---|---|
| B1 | 요청 기록, 변경 결과, recipe 사전 검증, Designer 복원·순차 patch | 없음 |
| B2 | 출력 사양, 실제 산출물 확인, 파일 게시, baker 쓰기 범위 | B1의 결과 의미 |
| B3 | Painter 타일별 고해상도·정밀도·표면 경로 | B2의 파일·채널 모델 |
| B4 | Sampler timeout·파라미터 적용·저장·재시작 배치 | B1, B2 |
| B5 | 제품별 완성 workflow, semantic exchange, 외부 CLI runner | B1–B4 |
| B6 | 재질 recipe·실제 재질 preview·projector 수정과 결합 | B2, B3, B5 |
| B7 | 변경 범위 fingerprint·해싱·중복 export 비용 축소 | 해당 기능 수정과 함께 수행 |

처음부터 전체 구조를 교체하지 않는다. 새 공통 모듈은 여러 제품이 실제 공유하는 순수 데이터 처리에만 사용한다. 기본 구현은 표준 라이브러리와 기존 의존성을 사용한다. 새 의존성·공개 API/스키마·대규모 구조 변경이 필요한 적용은 이 설계에서 구체화한 변경 범위를 바탕으로 별도 구현 요청 때 결정한다.

## 4 공통 입력과 출력 모델

### 4.1 MaterialOutputSpec 제안

신규 순수 모듈 `substance_mcp_common/output_spec.py`에 내부 `MaterialOutputSpec`, `OutputEntry`, `ObservedArtifact`, `OutputComparison`을 둔다. dataclass와 명시적 validation을 사용하고 새 validation 패키지는 도입하지 않는다. 공개 JSON은 필요한 제품 계약에 선택적 입력으로 연결한다. legacy 단일 도구 호출은 native-operation 결과 의미를 유지하고, 고수준 final workflow는 명시된 출력 사양을 요구한다.

```python
# 제안 인터페이스. 구현되었거나 native API라는 뜻이 아니다.
def normalize_output_spec(value, catalog) -> MaterialOutputSpec: ...
def resolve_output_inventory(spec, native_inventory) -> tuple[OutputEntry, ...]: ...
def observe_artifact(path, expected, reader) -> ObservedArtifact: ...
def compare_output_set(spec, observed) -> OutputComparison: ...
```

각 OutputEntry는 다음을 갖는다.

| 필드 | 정확한 의미 |
|---|---|
| `key` | graph/asset + texture-set/stack + channel usage + UDIM + variant의 충돌 없는 논리 식별자 |
| `relative_path` | 작업 출력 루트 아래 정규화된 상대 경로. 절대 경로·상위 경로 탈출·대소문자 충돌 거부 |
| `required` | 요청한 최종 납품물인지. optional 출력 누락과 구분 |
| `width`, `height` | 픽셀 단위 양의 정수. 타일마다 다를 수 있음 |
| `sample_type`, `bit_depth`, `channels` | 예: uint16/16/1. 파일 컨테이너와 계산 정밀도는 별도 |
| `usage` | Base Color, Roughness, Normal 등 runtime catalog에 대응한 의미 |
| `color_role` | color/data/normal/height/coverage-mask 등. 채널 이름만으로 변환 완료를 추정하지 않음 |
| `color_space` | 선언한 공간·변환 원본/목표·실제 변환 여부와 출처 |
| `normal` | tangent/object/world space, convention, tangent basis, normalization policy |
| `height` | 실제 단위, zero point, scale/range. 단위 없는 상대 height는 그대로 명시 |
| `packing` | 출력 RGBA 성분별 source usage, swizzle, invert 규칙 |
| `alpha` | none/straight/premultiplied, 숨은 RGB를 보존해야 하는지 |
| `physical_size` | width/height와 m 기준 값. native 단위 변환은 adapter에서 수행 |

`observed`는 파일 header/pixel/native getter에서 읽은 값이다. `declared`, `observed`, `converted`, `unknown`을 구분한다. 색공간 문자열을 manifest에 적은 것만으로 픽셀 변환을 했다고 반환하지 않는다. normal/height/material-model 변환은 명시한 변환 연산과 before/after 의미를 기록한다. mapping이 없는 속성은 `unsupported_semantics`로 반환한다.

알 수 없는 metadata가 모든 작업을 차단하는 것은 아니다. 요청이 필수로 요구한 값이 unknown이면 `output_spec_unresolved`로 제작 전에 반환한다. optional unknown은 결과에 남기고 그 항목의 품질 충족을 주장하지 않는다. 전체 output spec의 필수 집합이 비어 있는 final 작업은 시작하지 않는다.

### 4.2 결과 상태

기존 최상위 `success`, `accepted`, `error`, `partial_failure`, `outcome_unknown`, `unsupported`를 유지한다. 결과 의미의 추가 정보는 `data` 안에 둔다.

```text
native_operation_completed: native 완료 신호/반환이 확인됨
output_spec_matched: 필수 파일·채널·규격이 실제 결과와 일치
receiver_import_verified: 수신 native 리소스/텍스처 import 확인
receiver_assignment_verified: 지정 재질/stack/graph에 실제 할당 확인
appearance_state: not_requested | not_evaluated | matched | mismatch
```

최종 workflow 성공은 요청한 단계 전부의 완료를 요구한다. export만 요청한 작업에 receiver assignment를 강제하지 않는다. 외관 검토가 요청된 작업에서 preview binding이 미확인이면 `not_evaluated`이며 외관 합격으로 계산하지 않는다. metadata 검사는 미적 만족의 대체가 아니다.

### 4.3 파일 게시와 의존성

신규 순수 모듈 `substance_mcp_common/artifacts.py`에 staging·소유 파일·게시 결과를 둔다. 기존 `CLIJobs.cli_stage/cli_publish`, Sampler export, common exchange가 필요한 부분만 재사용한다.

```python
def prepare_artifact_set(output_root, expected, overwrite=False) -> ArtifactSet: ...
def verify_staged_set(artifact_set, spec, native_report) -> OutputComparison: ...
def publish_artifact_set(artifact_set) -> PublishReceipt: ...
def reconcile_publication(receipt) -> PublicationState: ...
```

1. 작업 ID로 소유한 staging 디렉터리를 최종 출력과 같은 파일시스템에 만든다. caller 원본 파일·native plan은 수정하지 않는다.
2. native 생성 결과와 예상 출력 전체를 비교한 뒤 게시한다. unrelated file 변화·파일 한 개의 존재로 완료 판정하지 않는다.
3. 자동 배치는 기본적으로 실행별 고유 출력 디렉터리를 사용한다. 필수 파일을 게시한 뒤 마지막 completion manifest를 기록한다. 다중 파일 move 전체를 원자적이라고 설명하지 않는다.
4. `overwrite=false`는 게시 시점의 원자적 no-clobber 연산을 사용한다. 지원되는 동일-volume regular file에서는 hard-link 생성 후 소유 staging link 제거를 사용할 수 있다. 해당 파일시스템이 지원하지 않으면 조용히 `os.replace`로 대체하지 않고 `publish_no_clobber_unavailable`을 반환한다.
5. 기존 파일의 `overwrite=true`가 필요하면 플랫폼에서 대체 중 독점권을 확보하는 경로만 strict final workflow에 사용한다. 외부 writer를 배제하지 못하면 고유 출력 경로를 요구하고 `overwrite_exclusivity_unavailable`을 반환한다. 단순 exists/stat 검사와 advisory lock만으로 외부 경합까지 방지했다고 말하지 않는다.
6. 실패·취소·크래시 결과에는 staged/published/retained/backups를 나눠 반환한다. 복구는 소유 경로·식별자·digest가 맞는 파일만 대상으로 한다. 게시 이후 타 프로세스가 바꾼 파일은 덮거나 삭제하지 않는다.
7. SBS/USD/SSA에 외부 의존성이 있으면 상대 경로 구조와 의존성 파일을 함께 이동한다. 단일 본체 파일만 이동해서 깨진 재질을 완료로 반환하지 않는다. 재작성할 수 없는 절대 참조는 원본 의미와 제한을 그대로 반환한다.

## 5 공통 런타임 수정

### C01 요청 한도와 중복 쓰기

수정: `substance_mcp_common/runtime.py::Registry.dispatch/request_get`, `painter_mcp_host/registry.py::Registry.dispatch/request_get`, 양쪽 `jobs.py::Job.finish/cancel`, 필요하면 `protocol.py`의 상태 설명. 신규 `substance_mcp_common/request_ledger.py`는 두 registry가 공유하는 순수 코드다.

현재 두 registry는 읽기까지 포함한 응답 8192개 후 새 요청을 막는다. 공통 runtime은 한도 거부 응답도 계속 저장한다. Painter는 이 추가 누적 없이 즉시 반환한다. 둘 다 상태·취소·복구 호출이 막히는 문제는 있다. [C 런타임][src-runtime] [Painter registry][src-p-registry]

```python
class RequestLedger:
    def begin(self, session, request_id, digest, operation_kind): ...
    def bind_job(self, request_id, job_id): ...
    def finish(self, request_id, response): ...
    def finish_job(self, job_id, snapshot): ...
    def lookup(self, request_id): ...
```

- `begin()`은 첫 native 호출 전에 ID를 inflight로 예약한다. 동일 ID·동일 digest는 기존 결과/진행 상태만 반환한다. 동일 ID·다른 입력은 `request_id_reused`다. Qt 재진입에서도 동일 mutation을 두 번 시작하지 않는다.
- 읽기는 재실행 가능한 호출로 분리하고 영속 write ledger를 소비하지 않는다. 읽기 응답 캐시가 필요하면 유한 LRU이며 read replay가 편집을 수행하지 않는다.
- 일반 쓰기 기록은 세션 내 기존 8192 한도를 유지할 수 있으나 slim receipt로 저장한다. 오래된 ID를 조용히 eviction해 다시 새 쓰기로 만들지 않는다.
- `status`, `capabilities`, `job_get/list`, `request_get`, `diagnostics`, `job_cancel`, `bridge_reload`는 quota 때문에 차단하지 않는다. cancel은 이미 cancelling/terminal인 같은 job에 native cancel을 한 번만 제출한다. reload는 native active/fenced 작업이 없을 때만 허용한다.
- 한도 도달 시 새로운 일반 쓰기만 `session_write_limit`로 거부하고 이 거부를 write ledger에 추가하지 않는다. 작업 결과를 회수할 수 있다. 자동 workflow는 모든 이전 쓰기가 terminal이고 native lease가 해제된 단계 경계에서 기존 bridge_reload를 사용해 새 세션을 발견하고 참조를 재취득한다.
- accepted 요청은 terminal job 결과와 연결한다. Jobs의 256개 완료 이력에서 job이 빠져도 해당 요청의 compact terminal receipt는 회수된다. 결과 불명 기록은 성공이나 no-effect로 축약하지 않는다.
- ledger/session 초기화가 임의 native 작업 재실행의 근거가 되어서는 안 된다. 재시작된 workflow의 unknown intent는 C06 규칙을 따른다.

직접 반례: 읽기 8192회 이후 job 조회·취소 가능; write 한도 후 상태/복구 가능; 동일 ID 재진입에서 side effect 1회; 서로 다른 digest 거부; 완료 job pruning 이후 receipt 회수; 한도 거부 반복으로 ledger 증가 없음. 이 사례는 현재 실행하지 않는다.

### C02 변경 결과와 revision

수정: Painter `Registry.dispatch`, `recipe.py::layer_recipe`, common `Registry.dispatch`의 결과 정규화와 양쪽 Job terminal 결과 연결.

handler가 확인한 `changes_applied=false/true/pending/unknown`을 유지한다. error envelope가 단순히 mutates 도구라는 이유로 true가 되지 않는다. begun 전에 실패한 입력 검증은 false다. native 진입 후 일부 연산 결과를 모르면 unknown이다. `unsupported`/제거된 기능은 native 변경이 없는 경우 false다. actual revision은 의미 있는 변경·관측한 외부 변경 때만 갱신하고, no-effect 검증 실패만으로 결과 참조를 불필요하게 만료시키지 않는다. UI 선택 변경과 문서 내용 변경은 결과의 세부 scope로 구분한다. legacy response 스키마를 깨는 최상위 status 추가는 하지 않는다.

`changes_applied=unknown`이면 이전 expected_revision/객체 ref가 유효하다고 유지하지 않는다. 대상 generation/ref를 보수적으로 무효화하고 native resync가 완료돼 새 revision을 관측할 때까지 관련 mutation을 막는다. 진행 중 native lease가 있으면 먼저 terminal 확인을 기다린다. 입력 검증에서 확정한 no-effect와 native 변경 후 결과 유실을 분리한다. 직접 반례: native가 layer를 변경한 뒤 예외가 발생해 응답만 없는 경우 stale ref 쓰기가 거부된다.

직접 반례: 첫 recipe step의 필수 인자 누락은 false; 앞 단계 기존 레이어 변경 뒤 다음 단계 실패는 partial/true 또는 unknown이며 남은 기존 변경을 반환; 취소 요청 수락을 cancelled로 오인하지 않음.

### C03 최종 출력 사양 연결

수정: 세 제품 `output.py`, `designer_mcp_host/cli_jobs.py`, 해당 contract 파일. section 4의 spec과 실제 native inventory를 연결한다. requested output이 있는데 native가 0개를 반환하면 `output_missing`이다. expected/reported/file-system 세 집합을 비교하고 missing/unexpected/collision/spec_mismatch를 구체적으로 반환한다. warnings가 있는 native 완료는 경고를 보존하며 필수 사양 위반이 있으면 high-level success로 올리지 않는다.

형식 지원은 실제 reader가 읽는 범위로 제한한다. PNG header만으로 읽은 width/depth는 observed metadata이지만 픽셀 완결성까지 증명하지 않는다. JPEG/PNG/TIFF/EXR/USD 등을 지원 목록에 쓰려면 현재 사용 가능한 reader/native 결과가 무엇을 확인하는지 함께 선언한다. 지원 reader 없이 확장자만 보고 pass시키지 않는다.

### C04 의미를 보존하는 교환과 적용

수정: `exchange.py::validate_manifest/read_manifest/write_manifest`, `exchange_tools.py::tools/call`; 제품별 수신 service는 기존 layer/source/resource/package/asset 함수로 조합한다. [교환 구현][src-exchange]

- 기존 `substance-material-exchange/1`의 의미는 바꾸지 않는다. 새 고수준 전달은 `/2`에 output spec·export receipt·의존성·변환 기록을 포함한다. v1 reader는 유지하고 v1 import는 integrity/import 확인까지만 주장한다.
- `editable_source`의 Designer SBS package load 경로를 추가한다. SBSAR를 editable graph 원본으로 취급하지 않는다.
- `exchange_import` 기존 동작은 resource/texture import 의미로 보존한다. 신규 고수준 `material_apply` 단계에서 요청 target의 fill/layer/material/model을 실제 배치하고 getter/readback으로 확인한다.
- Painter: 지정 Texture Set/stack에 소유 group/fill을 만들고 usage별 source·projection·scale·mask를 적용한다. Sampler: 명시한 model/usages로 빈 asset을 만들거나 지정 asset의 의도한 layer에 적용한다. Designer: SBS source는 native package, texture는 지정 resource 저장 모드로 import하고 지정 graph input/output usage와 연결한다.
- 모델/normal/height/color mapping이 없으면 자동 근사로 성공시키지 않는다. 변환을 요청한 입력의 metadata와 실제 실행 변환을 각각 기록한다. 수신 앱의 성공이 송신 앱의 결과를 소급해 완성시키지 않는다.

### C05 반복 파일 검증 비용

수정: `exchange_tools.py::call`의 파일별 import loop. 최초 manifest 전체를 한 번 검증하고 각 파일의 import 직전에 그 파일만 다시 hash한다. stat/mtime만으로 변경 불가능을 단정하지 않는다. importer가 파일을 나중에 읽는 비동기 경로면 소유 immutable staging 사본을 사용하거나 import 완료 때 해당 사본 digest를 확인한다. stream hash를 재사용하되 caller 파일 변경을 놓치는 전역 무기한 cache는 두지 않는다.

## 6 Painter 수정 명세

### P01 타일별 해상도와 작업 메모리

수정: `painter_mcp_contract/paint.py`의 evidence 입력, `services/paint_layer_raster.py::prerequisites`, `services/paint_raster.py::capture/_decode`, `services/paint_layer_history.py`. 현재 evidence_resolution의 2048 상한, 단일 해상도 일치 요구, 전체 16,777,216 texel 상한은 **해당 raster·Mask stroke 경로**의 제약이다. 일반 Painter texture export 전체가 4K를 지원하지 않는다는 뜻은 아니다. [Paint 계약][src-p-contract] [Layer raster][src-p-raster]

`RasterTileSpec(tile_id, width, height, sample_type, channels, color_role, alpha)`를 타일별로 얻는다. 타일 크기는 native inventory/header와 대조하며 전역 scalar로 축소하지 않는다. 저해상도 evidence가 필요하면 별도 preview이고 원본 비교·history·최종 판정에는 사용하지 않는다. 높은 해상도를 허용한다는 이유로 여러 UDIM의 before/after 배열을 한꺼번에 메모리에 올리지 않는다.

```python
# 새 내부 인터페이스. 실제 decoder 기능을 탐지해 구현한다.
def capture_tiles(target, tile_specs, owned_dir) -> RasterCapture: ...
def open_pixel_reader(path, tile_spec, capabilities) -> PixelReader: ...
def compare_tiles(before, after, quality_contract, budget) -> RasterComparison: ...
```

before는 작업 소유 디스크 snapshot으로 보존하고, after는 tile 단위로 순회한다. reader가 실제 scanline/region decode를 제공할 때만 행 단위 streaming을 주장한다. Qt 전체 decode를 행별로 읽는 구현은 whole-tile allocation으로 계산한다. 8,192×8,192×RGBA×16bit 한 장은 512 MiB이고 before/after 두 장은 복사본 없이도 1 GiB다. decoder 내부 복사·변환·비교 scratch까지 합한 보수적 예산을 preflight한다. 예산 초과 시 더 적은 타일 동시 처리 또는 검증된 streaming reader를 선택하고, 둘 다 불가능하면 native 입력 전 `raster_memory_budget_exceeded`로 끝낸다. 원본 downsample로 통과시키지 않는다. timeout·취소 확인은 타일/청크 경계에 둔다.

직접 반례: 4K 단일 타일; 2K+4K 혼합 UDIM; 8K RGBA16 메모리 한도; 일부 타일 누락; 단일 타일 검증 후 다음 타일 취소. 해상도 상향만으로 이 경로가 실제 Painter에서 성공했다고 판정하지 않는다.

### P02 export·decode·history 전체의 정밀도

수정: `services/paint_raster.py::capture/_decode`와 위 P01/history 경로. 현재 single-map capture의 `map_info.bitDepth=8`, UDIM preset의 `bitDepth:"8"`, `_decode`의 RGBA8 premultiplied 변환을 함께 바꾼다. native layer export가 원래 파일 bytes를 복사하는 경로와 그 뒤 저정밀 decode를 구분한다. [Raster capture][src-p-capture]

- 요청 channel의 native 정밀도와 사양으로 export 설정을 정한다. 지원되지 않는 정밀도는 만들었다고 주장하지 않는다.
- 기존 `services/layer_export_image_headers.py`의 PNG/EXR 검사기를 재사용한다. 이 parser의 header·chunk envelope 확인은 float pixel decode 증거가 아니다. `pixel_payload_verified=False`는 그대로 유지한다.
- `PixelReader` capability는 실제 runtime에서 가능한 dtype·alpha·color transform 여부를 반환한다. 원본 sample을 보존하는 8/16bit/float reader만 정확 비교에 사용한다. 원본이 float인데 reader가 RGBA8만 반환하면 `pixel_precision_reader_unavailable`이다. 필요한 reader 도입이 새 의존성을 요구하면 해당 변경을 별도로 결정한다.
- history의 정확 복원은 dtype·dimensions·channel order·alpha 의미가 같은 원본 sample의 canonical bytes로 비교한다. 행 padding은 hash에서 제외하고 implicit gamma, premultiply, rescale은 금지한다. 파일 digest는 파일 무결성용이며 재export 때 metadata가 달라질 수 있는 파일 전체 hash를 pixel equality와 혼동하지 않는다.
- 원본 보존의 exact 비교와 작업 목표의 허용오차는 별도다. 16bit 한 단계 차이를 8bit quantization이나 appearance tolerance로 없애지 않는다. 숨은 RGB까지 필요한 material 채널에서는 alpha=0 RGB도 보존한다.
- native export가 상수/빈 Mask 또는 일부 tile을 생략하면 missing baseline이다. 임의 0 buffer를 합성하지 않는다. recipe가 명시적으로 만든 Fill-mask+Paint effect의 검증 가능한 초기 상태와 기존 Mask를 읽지 못한 상태를 구분한다.

직접 반례: uint16의 1000→1001 변화, premultiply로 바뀌는 반투명 sample, float/HALF header만 통과한 파일, 원본 채널과 다른 export depth, native 빈 Mask export. 확정한 정밀도만 결과에 적는다.

### P03 스트로크 완료와 보호 영역

수정: `services/paint.py`의 stroke job 완료 판정, `paint_layer_raster.py` 비교, `paint_targets.py`와 좌표 mapping의 target identity. 현재 changed_pixels>0만으로 끝나는 경로를 실제 목표와 연결한다. [Stroke 실행][src-p-paint]

제안 `StrokeQualityContract`는 target document/stack/layer/effect UID, channel usages, UV/tile allowed region, protected region, brush footprint, 목표 coverage/허용 누출량, 색/값 허용오차, `allow_noop`를 가진다. native brush의 support를 알 수 없으면 지정 footprint를 검증됐다고 반환하지 않는다. 사용자 입력의 desired region과 실제 변화 map은 같은 tile coordinate에서 비교한다.

채널별 목표는 expected value/range, target map 또는 명시적 pixel predicate 중 하나로 표현한다. desired region D, allowed region A, protected region P를 정규화하고 D가 A 안에 있는지 확인한다. `changed_mask`는 canonical 원본 sample의 exact before/after 차이고, `goal_satisfied_mask`는 actual after sample에 목표 predicate와 요청 tolerance를 적용한 결과다. `goal_coverage = count(D ∩ goal_satisfied_mask) / count(D)`, `leakage = count(changed_mask ∩ (P ∪ complement(A)))`를 별도로 반환한다. D가 비거나 목표 predicate가 없으면 영향 관측만 제공하고 목표 품질 통과를 주장하지 않는다. observation set은 요청 channel뿐 아니라 보호 대상으로 지정한 channel도 포함한다. 보호 channel을 읽을 수 없으면 그 보호가 검증됐다고 표시하지 않고 필수 보호 조건은 preflight에서 차단한다. 목표와 전혀 다른 값으로 D 전체가 바뀌어 changed coverage가 100%여도 goal coverage는 실패할 수 있다.

1. 기존 native owned undo guard와 정확 target binding을 유지한다. 작업 전 baseline을 확보하지 못하면 입력하지 않는다.
2. 점/선 중심의 geometry 적합성과 실제 brush footprint 범위는 별도로 확인한다. after−before로 채널별 변화·보호 영역 누출·목표 영역 coverage를 측정한다.
3. 원본 불변 요구는 exact comparison을 사용한다. 목표 변화에는 contract에 명시한 tolerance를 사용한다. 작은 고정밀 변화가 history 판정에서 사라지지 않는다.
4. 목표값이 이미 만족된 경우만 `no_op_validated`로 성공할 수 있다. 어떤 픽셀도 바뀌지 않았다는 사실만으로 성공하거나 같은 stroke를 자동 반복하지 않는다.
5. native 완료는 됐지만 목표가 틀리면 `stroke_quality_mismatch`와 관측치를 반환한다. 소유 undo가 입증된 작업만 되돌리며 기존 내용의 잔여 변경은 숨기지 않는다.

직접 반례: 다른 타일의 픽셀만 변화; requested region 밖 얇은 누출; roughness만 요청했는데 Base Color 변화; 동일 목표에 대한 유효 no-op; stroke 일부만 실행 후 취소.

### P04 표면 좌표의 비용과 연속성

수정: `services/mesh_coordinates.py`, `obj_geometry.py::parse_obj/ray_hits`, `paint.py`의 경로 생성. 현재 매 mapping의 mesh snapshot 및 전체 triangle scan, triangle×point 제한은 dense mesh·긴 스트로크를 제한한다. 중심점 ray hit만으로 stroke segment/brush footprint가 보호 영역 안에 있다고 보장할 수 없다. [Mesh 좌표][src-p-mesh] [OBJ geometry][src-p-geometry]

`MeshGeometryIndex`는 native exported mesh digest + document/stack + topology/UV + 좌표계/mesh map 조건에 묶는다. cached source가 바뀌면 폐기한다. 같은 작업에서 같은 mesh를 반복 export하지 않는다. 위치 triangle AABB용 BVH와 UV island/triangle lookup을 표준 Python 구조로 만든다. parse size·index memory·작업 deadline의 실제 예산은 유지하며 cap만 올리지 않는다.

경로는 triangle adjacency를 따라 분할하고 seam, 다른 island, backface, 보호 polygon 경계를 넘는 segment를 clip 또는 분리한다. brush footprint와 UV에서 요구한 오차로 adaptive sampling을 정하되 sampling 자체를 native footprint의 증명으로 쓰지 않는다. P03의 native after 검증을 최종 근거로 삼는다. 결과의 최악 비용이 예산을 넘으면 입력 전에 적정 경로 범위를 반환한다. 청크 사이에 cancel을 확인한다.

직접 반례: 100k triangle+20점 경계; concave island 사이의 직선; mirrored UV; seam을 횡단하는 짧은 stroke; cache 후 mesh/UV 변경. geometry index는 viewport image 대신 native mesh에서 만든다.

### P05 recipe의 실행 전 검증과 소유 범위

수정: `services/recipe.py::layer_recipe` 및 해당 사전 검증, `recipe_cleanup.py`, `painter_mcp_contract/recipe.py`. 기존 단계 ID/operation 참조 확인에 더해 정적으로 판정 가능한 schema 오류를 모든 step 실행 전에 잡는다. [Recipe][src-p-recipe]

```python
def compile_recipe(recipe, operation_catalog, resource_catalog) -> CompiledRecipe: ...
def bind_step_arguments(compiled_step, prior_results) -> dict: ...
def validate_bound_arguments(descriptor, arguments) -> None: ...
```

compiler는 required fields, literal type/enum/bounds, literal resource existence, step uniqueness/forward reference, 참조 가능한 결과 경로를 확인한다. `$result` placeholder인 **그 필드만** deferred로 표시한다. 나머지 잘못된 필드를 placeholder가 있다는 이유로 통째로 미룬다거나, 미래 native 결과를 임의 값으로 채워 schema를 통과시키지 않는다. 실행 때 reference를 bind한 후 같은 실제 descriptor schema로 전체 인자를 검증한다. 동적으로만 알 수 있는 layer type/결과 경로는 명확한 deferred 항목이다.

신규 material recipe는 소유 top-level group 아래 작성해 그 소유분을 정리할 수 있게 한다. 기존 layer를 변경하는 recipe의 full rollback은 native owned undo가 보장할 때만 제공한다. 첫 step 전에 실패하면 `changes_applied=false`, 중간 실패는 완료 step·남은 변경·cleanup 결과를 반환한다.

직접 반례: 세 번째 literal 인자의 enum 오류가 첫 변경 전에 발견됨; `$result` 옆 literal 오류; 앞 단계 실행 결과의 필수 field 부재; 중간 native 실패 때 caller 소유 레이어 보존.

### P06 UI 실행 경로와 미지원 기능

수정: `host_versions.py`, `services/ui.py`, `uv_coordinates.py`, `uv_affine.py`, `uv_calibration.py`, `uv_mask_calibration.py`, `paint_controls.py`의 capability와 profile 검사. [Host profile][src-p-versions]

UI route의 preflight key는 앱 빌드·OS·Qt/DPI·창/viewport 크기·foreground/가림·mode·선택 stack·dialog 상태다. 설치 API 버전과 UI profile 버전은 별도다. affine calibration은 측정 hull 안에서만 사용하고 session/document/stack/mesh/tile/viewport 변화에 맞춰 만료시킨다. Content calibration을 Mask 입력 허가로 쓰지 않는다. 고정 505×914 profile과 관측 affine 경로를 서로 대체 가능한 것으로 취급하지 않는다.

지원되지 않는 profile은 native side effect 전에 `unsupported_ui_profile`이다. 동일 결과를 내는 확인된 native/CLI route가 있을 때만 전환한다. 임의 click·반복 calibration·다른 viewport의 이전 좌표 재사용은 하지 않는다. 원래 69개 기능군의 move/path/warp 등 부분 구현은 runtime capability에 그대로 남기며, 이 명세가 모든 native 편집 도구의 구현 완료를 뜻하지 않는다.

### P07 완성 재질 recipe와 Painter pipeline

신규 `painter_mcp/workflows.py`의 순수 orchestration과 기존 project/assets/layers/output/recipe service를 연결한다. 제안 단계: input/spec preflight → project create/open → resource import → 필요 mesh-map bake → owned material recipe → 결과 관측 → output export/검증/게시 → 요청한 native save. 기존 asynchronous bake·StopSource·resource readback을 보존한다. 전체 단계의 durable 상태는 C06을 사용한다.

recipe template는 style/palette, 실제 scale, macro/meso/micro 변동, roughness/normal/height 범위, 방향성, wear/edge/dirt 마스크, texture-set/UDIM을 입력으로 가진다. catalog에서 확인된 generator/filter/smart material/resource만 선택한다. 없는 resource 이름을 만들어내거나 사진 한 장을 PBR 전 채널의 의미 검증으로 삼지 않는다. seed·resource ID/version·선택된 native parameters를 receipt에 남겨 재현한다. editable source, final maps, 요청된 preview는 서로 다른 출력이다. 미적 적합은 실제 재질이 연결된 관측과 사용자가 지정한 목표가 있을 때만 평가한다.

## 7 Designer 수정 명세

### D01 정확한 graph 복원

수정: `designer_mcp_host/patch.py::clear_graph/restore_graph` 및 patch/replace 실패 처리, `base.py::failure`. 현재 snapshot에 없는 새 user input/metadata가 남을 수 있는데 예외가 없었다는 이유로 rolled_back=true를 줄 수 있다. [Graph patch][src-d-patch]

`restore_graph(snapshot, mode="exact")`를 제안한다. snapshot 범위는 nodes, connections, user-defined inputs, 관련 metadata/annotations, presets, node layout/order, graph identifiers와 수정 대상 출력 속성이다. 기존 merge-like restore 용도와 구분한다. built-in/read-only properties는 삭제하지 않는다. 기존 codec을 써 supported typed values를 복원하며 unsupported 값을 mutation 전에 잡는다.

exact restore는 현재 state와 snapshot의 user-defined set 차이를 계산해 이번 실패로 새로 생긴 input/metadata를 제거하고, snapshot에 존재하던 값을 복원한다. native 객체 재생성 후 opaque ID는 바뀔 수 있으므로 새 reference table을 만들고 기존 ref 만료를 알린다. restored snapshot을 해당 graph의 같은 의미 범위로 canonicalize해 대조한다. 참조 ID 자체를 제외한 내용 차이가 남거나 비교할 수 없으면 `rolled_back=false/unknown`과 잔여 차이를 반환한다. 기존 dirty graph 전체를 저장된 파일로 reload해 caller 변경을 잃는 우회는 사용하지 않는다.

직접 반례: user input 추가 후 실패; metadata 추가/삭제 후 실패; 기존 입력 수정 후 복원; node recreate로 reference 교체; built-in input 보존. 전체 package audit로 범위를 넓히지 않는다.

### D02 순서대로 적용되는 patch 검증

수정: `patch.py::validate_patch/check_connection` 호출부. [Graph patch][src-d-patch]

```python
def compile_patch(snapshot, operations, descriptors) -> ValidatedPatch: ...
# 내부 ShadowGraph: nodes, edges, user_inputs, aliases, properties
```

각 op를 현재 native graph에 독립 대입하지 않고 shadow에 순서대로 적용한다. disconnect는 shadow edge를 먼저 제거한다. connect는 그 시점의 edge 집합에서 cycle·port/type·single-input 조건을 확인한다. input create/remove/rename과 node alias도 즉시 갱신한다. 같은 patch의 중복 input ID, 삭제된 node 연결, 미래 alias 사용은 오류다. 아직 native node 생성 뒤에만 알 수 있는 dynamic property/port descriptor는 deferred로 표시하고 해당 native op 직전 검증한다. dynamic 부분을 제외한 schema 오류는 처음 mutation 전에 끝낸다.

직접 반례: A→B disconnect 후 B→A connect; input create 후 set; 같은 ID 두 번 create; 제거된 port로 연결; dynamic descriptor 실패 때 D01 정확 복원.

### D03 baker가 실제로 쓰는 파일 전체

수정: `cli_jobs.py::op_cli_baker_run` 및 stage/publish. 현재 caller `expected_outputs` 확인과 실제 native plan의 write set이 다를 수 있다. [CLI jobs][src-d-cli]

실제 설치 SAT 버전의 plan schema를 읽는 `resolve_baker_write_set(plan, version)`를 제안한다. caller expected list는 검증 조건이지 sandbox 경계가 아니다. plan의 모든 출력, filename templates, UDIM/texture-set expansion, sidecar를 resolve하고 staging 사본의 **출력 경로만** 재작성한다. source mesh/input 참조는 원본 기준으로 정규화해 보존한다. native 지원 wildcard/schema를 resolve할 수 없으면 실행 전에 `unresolved_baker_write_set`이다. 원래 plan은 변경하지 않는다.

시작 전 충돌·경로 탈출·디렉터리/파일 타입·심볼릭 링크와 supported write-set completeness를 확인한다. 실행 후 실제 stage inventory도 대조한다. SAT가 plan 밖 경로를 쓸 수 있는 구성은 strict workflow에서 지원하지 않는다. 사후 inventory만으로 이미 발생한 외부 overwrite를 안전하게 만들었다고 주장하지 않는다. 게시에는 section 4.3을 사용한다.

직접 반례: expected A이나 plan에 A+B; 두 output이 같은 filename; relative output과 input이 섞인 plan; source plan 원본 무변경; no-clobber 경합. 설치 버전 schema는 구현 시 설치본으로 확인하며 이 문서에서 field 이름을 추정하지 않는다.

### D04 출력별 색공간·정밀도

수정: `cli_jobs.py::op_cli_render`의 argv builder와 `designer_mcp_contract/domain.py`의 해당 선택 입력. native graph 계산 format과 파일 encoder depth를 나눠 기록한다. 입력별 color interpretation과 output별 bit depth/colorspace/format을 output spec에서 resolve한다. 실제 SAT `sbsrender` 옵션 목록에서 지원을 확인한 per-entry/per-output 옵션만 사용하며 caller 문자열을 shell에 합치지 않는다. argv 배열로 실행한다. [SAT render 공식 옵션][doc-sbsrender]

source color/data 의미가 unknown이면 임의 OCIO 변환을 추가하지 않는다. 요청된 변환은 실행된 operator/OCIO config digest와 연결한다. 정상 process exit만으로 출력 사양 일치를 선언하지 않고 C03을 통과해야 한다.

### D05 native texture/SBSAR의 실제 내용

수정: `output.py::save_texture/op_export_outputs/op_publish_sbsar` 및 `cli_info` inventory 해석. [Designer 출력][src-d-output]

모든 선택 graph/output의 최종 path를 먼저 계산해 graph 간 filename collision을 막는다. native texture save는 width/height/encoder/type를 실제 파일과 대조한다. SBSAR는 기존 CLI info 및 실제 archive output metadata로 graph/input/output inventory와 사용 의미를 비교한다. archive가 비어 있지 않다는 사실만으로 `archive_content_verified=True`로 바꾸지 않는다. reader가 확인하지 못하는 항목은 unknown이다. editable SBS와 delivery SBSAR를 각각 보관한다.

직접 반례: 두 graph의 같은 output label; native encoder가 요청 depth를 낮춤; process success이나 output 누락; SBSAR의 material usage 미확인.

### D06 실제 재질이 연결된 preview

수정: `viewer.py::op_viewer_snapshot`와 실제 viewer assignment 경로, output receipt 연결. 현재 snapshot과 node/output 식별자가 함께 있다는 사실만으로 화면 재질 연결이 확인되는 것은 아니다. [Designer viewer][src-d-viewer]

`PreviewReceipt`는 source graph/asset digest, 최종 texture/export digest, 실제 viewer material binding, model/UV/tangent basis, camera/light/environment/exposure/tone/color-display profile, render size를 기록한다. native에서 읽을 수 없는 항목은 unknown이다. 지원되는 setter/getter가 있는 설정만 재현 가능한 profile로 약속한다. 요청 graph/material 연결을 native에서 확인하지 못하면 이미지가 있어도 `appearance_state=not_evaluated`다. 실제 viewport/native render를 사용하며 생성 이미지로 검수를 대체하지 않는다. screenshot file 자체의 무결성과 재질 외관 적합도 별도다.

`preview_source=live_graph|exported_material`을 분리하고 실제 bound resource의 channel mapping·파일/content digest를 저장한다. final 납품 재질의 외관 평가는 bound maps/mapping/normal convention/color interpretation이 해당 export receipt와 일치할 때만 허용한다. live graph preview는 graph의 외관만 평가하며 exported-map 외관 확인으로 승격하지 않는다. export 뒤 파일 교체, swizzle 오류, 과거 texture binding은 `preview_source_mismatch`다. digest를 receipt에 적었지만 viewer가 읽은 리소스를 확인하지 못한 경우도 미평가다.

### D07 요청별 fingerprint 비용

수정: `adapter.py`/`base.py`의 fingerprint와 `substance_mcp_common/runtime.py::Context.sync_document` 호출 경계. 현재 매 비 busy-safe 요청에서 source graphs·nested properties/layout/presets까지 읽는 비용을 대상 범위와 일치시킨다. [Common runtime][src-runtime]

공식 native change event가 확인된 항목은 dirty target만 invalidation한다. 그런 event가 없는 속성은 변하지 않았다고 cache하지 않는다. 조회는 필요한 graph snapshot을 공유하고 mutation 직전에는 관련 graph/version/conflict 조건을 다시 확인한다. full graph scan 제거 때문에 외부 UI 변경을 놓치거나 stale reference로 쓰면 안 된다. 기존 의미 검증을 유지하는 범위에서만 비용을 줄인다.

### D08 Designer와 분리된 SAT 실행

수정: 기존 `cli_jobs.py`에서 순수 argv/plan/artifact 처리만 `substance_mcp_common/sat.py`로 분리하고, 신규 `designer_mcp/sat_runner.py`에 외부 runner를 둔다. 기존 host QProcess adapter는 계속 지원한다. 외부 runner는 Designer ctx·Qt event loop·native main window를 요구하지 않는다. [CLI jobs][src-d-cli]

```python
def build_sat_command(kind, resolved_spec, capabilities) -> SatCommand: ...
def run_sat(command, cancellation, deadline, artifact_set) -> SatReceipt: ...
```

기존 설치된 executable·버전·필요 실행 권한/라이선스를 발견해 preflight하고 standard-library subprocess로 argv를 실행한다. stdout/stderr는 용량 제한을 두고 파일로 수집한다. timeout/cancel은 자신이 만든 child process만 대상으로 하며 terminate 후 유한 grace와 필요 kill을 적용한다. 완료 exit code·stage artifacts·publish receipt를 함께 확인한다. parent Adobe 앱을 종료하는 cancel은 하지 않는다. Qt native graph edit/compute 자체가 headless 또는 강제 중단 가능해진다고 주장하지 않는다.

## 8 Sampler 수정 명세

### S01 export의 정확한 완료 집합

수정: `sampler_mcp_host/output.py::ExportService.prepare_options/prepare/finish/export`. 현재 변경된 같은 확장자의 비어 있지 않은 파일이 있다는 관측만으로 requested maps 전체를 증명할 수 없다. [Sampler export][src-s-output]

선택 model/preset의 native usage catalog와 output spec으로 expected inventory를 실행 전에 만든다. preset에서 비활성화된 map은 요청 필수 여부와 맞춰 판단한다. 비활성 map이 자동 출력된다고 가정하지 않는다. export는 작업별 staging으로 보내고 native terminal 후 정확 filename/count/channel/dimensions/depth 및 image/archive integrity를 확인한다. unrelated file, 이전 실행의 파일, 일부 map만 존재하는 경우는 실패 또는 부분 결과다. 결과가 unknown이면 파일이 있다는 이유로 stage를 게시하지 않는다. naming rule을 native version에서 resolve할 수 없으면 final workflow preflight에서 해결되지 않은 항목을 반환한다.

직접 반례: requested 5 maps 중 1개만 생성; 다른 asset의 PNG 변화; 같은 이름의 이전 파일; 비활성 Normal을 required로 요청; JPG 확장자에 실제 다른 포맷.

### S02 유한 timeout과 native 작업 소유권

수정: `ExportService.launch/cancel/deliver_unknown/finish/release/barrier`, common jobs와 Sampler adapter의 busy check. 현재 timeout 이후 cancel 호출도 native callback이 없으면 대기를 끝내지 못할 수 있다. 기존 `operations`/controller retention을 버리지 않고 보강한다. [Sampler export][src-s-output]

request deadline, native execution timeout, cancel grace를 분리한다. high-level workflow는 모두 유한 값을 정한다. 초기 제안 기본값은 export 1,800초, compute barrier 600초, cancel callback grace 15초이고 입력별로 명시적으로 조정할 수 있다. 이 수치는 성능 실측값이 아니며 correctness는 특정 값이 아니라 유한 종결과 lease 보존에 의존한다. 기존 save 관측 timeout은 S05에서 별도 취급한다.

```text
native start → active(native_operation_id, controller, host_lease)
deadline/cancel → cancel_requested (native cancel은 한 번)
terminal callback → 결과 확인 → release controller/host_lease
grace 만료 → caller job outcome_unknown, controller/host_lease 유지
늦은 terminal callback → 동일 operation을 reconcile → 안전한 정리/lease 해제
```

job이 terminal unknown이 됐다는 이유로 `Jobs.active()`만 보고 다음 host mutation을 허용하면 안 된다. native operation fence를 별도로 검사한다. late callback에는 key뿐 아니라 operation identity/generation을 대조해 새 작업의 파일/lease를 해제하지 못하게 한다. polling/status/read-only diagnostics는 계속 가능하다. native stop 확인 전 controller·staging·temporary assets를 파괴하지 않는다. cancel 예외 또는 callback 실패도 유한 시간 뒤 unknown으로 반환하고 fence를 유지한다.

callback을 영구히 받지 못한 경우 자동 재실행·강제 project close를 하지 않는다. native operation이 종료됐다는 확인 가능한 근거 또는 이전 process 종료 후 문서/산출물 reconciliation이 있어야 lease를 해제한다. 이 제한을 full automation 지원 범위에 공개한다. 앱 재시작으로 기존 작업 성공을 추정하지 않는다.

Qt main-thread/native 호출 자체가 정지하면 host QTimer의 timeout과 cancel grace도 실행되지 않을 수 있다. 따라서 caller의 유한 반환 책임은 **host와 별도인 MCP/orchestrator process**에 둔다. `workflows.py::execute_ready_stage/resume_run`은 monotonic stage/run deadline을 관리하고 모든 BridgeClient 조회·취소의 연결/send/receive timeout 및 polling backoff를 남은 시간 안에 제한한다. 현재 `BridgeClient.call`의 120초 상한과 socket의 추가 2초 여유를 단순 전달하지 않고, 제안 내부 `deadline_monotonic`으로 매 I/O의 실제 잔여 시간을 계산한다. frame을 여러 번 읽는 wire 경로도 같은 전체 deadline을 공유한다. 외부 timeout wrapper만 끝내고 worker socket을 무기한 남겨두지 않는다.

host가 응답하지 않은 채 external deadline이 만료되면 caller에 `outcome_unknown`/workflow `blocked_unknown`을 유한 반환하고 durable journal과 native fence는 유지한다. 취소 요청도 응답하지 않으면 이를 취소 완료로 바꾸지 않는다. host 강제 종료, lease 해제, mutation 재전송을 하지 않는다. main-thread가 멈춰 poll/cancel 응답이 모두 없는 경우가 이 분기의 직접 반례다. host가 나중에 살아나면 기존 attempt/operation identity로만 reconcile한다.

직접 반례: cancel callback 없음; on_finished가 cancel grace 뒤 도착; release 뒤 같은 key의 새 operation; start 예외 이전/이후 side effect 불명; timeout 후 상태 조회와 후속 mutation 차단.

### S03 실제 적용값·해상도·물리 크기

수정: `parameters.py::assign/set`, `workflows.py::build`의 parameter loop, `native.py` native options. [Sampler parameters][src-s-parameters] [Sampler native][src-s-native]

parameter write 후 getter의 actual value를 요청과 타입별로 비교한다. float tolerance는 native quantization/step에서 설명할 수 있는 범위로 정하고, enum/int/bool은 exact match다. native가 clamp/ignore한 값을 의도와 같다고 처리하지 않는다. recipe는 set의 반환값을 소비하고 mismatch의 parameter/expected/actual을 반환한다. 일부 parameter가 write-only라면 `applied_unverified`이고 필수 final parameter는 성공 요건을 충족하지 못한다.

기본 2K×2K 및 upscale=false를 모든 final 작업에 강제하는 경로를 output spec 기반으로 바꾼다. draft/final 선택, 원본 aspect ratio, 실제 scale, native 지원 dimensions, 요청한 출력 정밀도를 함께 resolve한다. 무조건 8K 업스케일이 품질 개선이라는 규칙은 두지 않는다. physical size는 입력 단위를 보존하면서 공통 m 모델로 normalize하고 native가 요구하는 cm로 변환한다. 단위 불명 입력에 임의 크기를 부여하지 않는다.

직접 반례: set가 조용히 clamp; 정상 getter value를 workflow가 무시; 직사각형 source를 정사각형으로 변형; mm/cm/in 변환; 모델에서 지원하지 않는 channel parameter.

### S04 재시작 가능한 batch

수정: `WorkflowService.__init__/batch_*`의 in-memory `batches/batch_inputs`, 기존 `batch_resume`. stage orchestration은 section 9의 durable store를 사용하고 기존 같은-session not_started resume를 호환 경로로 유지한다. [Sampler workflow][src-s-workflow]

batch 입력마다 normalized source paths+hash, spec+recipe digest, semantic asset locator, stage/attempt/request ID, native session/job ID, output receipt를 저장한다. source native object/wrapper를 SQLite에 직렬화하지 않는다. 앱/bridge 재시작 뒤 document+asset identity를 다시 확인하고 새로운 native refs를 얻는다. source hash/spec가 바뀌면 이전 완료 단계 재사용을 거부한다. 중복 stem 이름은 기존 folder input 정규화와 충돌 검사를 재사용한다. unknown intent를 not_started로 바꿔 전체 batch를 재실행하지 않는다.

직접 반례: native 제출 직후 MCP process 종료; 같은 이름의 다른 asset; batch 두 번째 항목 실패 뒤 첫 번째 중복 export 방지; input file 변경; receipt만 남고 native ref는 만료.

### S05 저장 완료의 관측 수준

수정: `project.py::save_observed/save_current` 및 save를 연결하는 workflows. 현재 코드에 비동기 poll, monotonic timeout, 활성 경로/파일 변화/연속 안정성 확인은 있다. 이를 “아무 완료 확인도 없다”라고 취급하지 않는다. 남은 문제는 stat 안정성과 native 저장 완료/내구성이 같은 보증이 아니라는 점이다. [Sampler project][src-s-project]

`SaveObservation`은 active project identity, requested path, before/after stat/signature, observed file stability, 가능한 native completion/dirty state, format 검증 수준을 나눠 가진다. 지원 버전의 공식 completion signal 또는 신뢰할 수 있는 dirty-cleared 관측이 있으면 그 근거를 사용한다. 없으면 `file_stable_observed`, `native_save_completed=unknown`, `durability=unknown`으로 반환한다. native가 정상 no-op save를 수행한 경우 before!=after가 없다는 이유만으로 실패로 확정하지 않는다.

timeout은 “저장되지 않았다”는 증거가 아니다. 기존 saved:false를 그대로 재시도 허가로 사용하는 high-level caller를 수정하고 `outcome_unknown`과 관측 수준을 함께 반환한다. 완료가 불명인 save 뒤 close/replace/exit 등 충돌 가능한 후속 동작은 fence가 걸린다. 읽기·상태 조회는 막지 않는다. 실제 format 구조를 모른 채 SSA header 검증을 만들어내지 않는다. 저장한 dedicated artifact의 reopen 검증이 요청 단계에 포함돼 있고 native save 종료가 확인되는 환경에서만 별도 안전한 open 경로로 확인한다. 현재 작업 중인 caller 문서를 검사용으로 강제 닫지 않는다.

직접 반례: 잠시 멈췄다가 다시 쓰는 save; 정상 no-op save; timeout 직후 완료; 활성 project가 바뀜; dirty 상태 getter 없음. 알려진 방식으로 증명되지 않은 durable save를 보장하지 않는다.

### S06 UI export의 OS 지원

수정: `ui_export.py::closed_for_writing/submit`과 capability descriptor. 현재 non-Windows에서 완료 확인 함수가 false를 반환하는 경로라면 실제 export UI를 클릭한 뒤 미지원이 드러나게 하지 않는다. [Sampler UI export][src-s-ui-export]

OS별 확인 경로가 있는 profile만 preflight에서 선택한다. Windows 파일 handle 검사도 native completion 전체를 대체하지 않으므로 S01/S02와 함께 사용한다. 다른 OS에 동등한 completion 증거가 구현되기 전에는 이 UI route를 `unsupported_ui_profile`로 입력 전에 거부한다. 확인된 native export route가 같은 output contract를 충족할 때는 그 경로를 선택한다.

### S07 compute barrier와 final export의 중복

수정: `WorkflowService`의 PNG barrier 후 실제 export 경로와 `ExportService.barrier`. final export의 native terminal이 graph compute 완료까지 보장하는 지원 버전에서는 final export가 barrier를 겸한다. export 없이 compute만 요청하거나 final export route가 해당 보증이 없는 경우 기존 barrier를 유지한다. 이름만 바꿔 이중 export를 숨기지 않는다. 비용 개선은 중간 파일 I/O·관측 호출 감소로 설명하며 cache 상태를 확인하지 않고 render 시간이 반으로 준다고 주장하지 않는다.

직접 반례: compute-only; final export 실패; native export가 비동기로 시작만 수락; 일부 usage가 compute되지 않은 파일 집합.

### S08 native/UI 한계가 있는 편집의 자동화 경계

수정: `ui_project_creation.py`, `ui_layer_move.py`, workflows의 route selection 및 capability. 알려진 project creation·model conversion·layer move 경로의 crash/hang/opacity 손실 조건을 runtime 지원 조건으로 반영한다. SDK method가 존재한다는 사실만으로 안전한 등가 route가 있다고 처리하지 않는다. 요청 편집을 보존하는 경로가 없으면 해당 단계 시작 전 미지원과 필요한 환경을 반환한다. 재시작으로 적용이 확인되지 않은 편집을 성공으로 바꾸지 않는다.

Sampler pipeline은 input/hash/spec → supported project/asset creation → layer/material generation → parameter actual-value confirmation → final compute/export → output verification/publish → 요청한 save/semantic handoff 순으로 구성한다. 모델·UI에 따라 지원하는 단계 조합만 capability에 표시한다.

## 9 C06 영속 workflow와 복구

### 9.1 구현 위치와 인터페이스

신규 `substance_mcp_common/workflow_store.py`는 표준 라이브러리 sqlite3를 이용한 host-independent 저장소다. 신규 `substance_mcp_common/workflows.py`는 순수 stage state machine이고 제품 MCP의 workflows가 adapter를 제공한다. 기존 common server/job/host와 Sampler batch를 교체하지 않고 orchestration 연결부를 추가한다. 새 외부 서비스나 queue 의존성은 도입하지 않는다.

```python
class WorkflowStore:
    def prepare_run(self, normalized_inputs, spec_digest, plan): ...
    def claim_stage(self, run_id, stage_id, owner, preconditions): ...
    def record_intent(self, attempt, request_id, payload_digest, target): ...
    def record_receipt(self, attempt, native_receipt): ...
    def record_observation(self, attempt, evidence): ...
    def reconcile(self, attempt, observed_state): ...

def execute_ready_stage(store, product_adapter, stage) -> StageResult: ...
def resume_run(store, product_adapter, run_id) -> RunResult: ...
```

영속 필드는 run/stage/attempt/request IDs, normalized input/spec/recipe digests, semantic document/asset locator, native session/job/operation ID, mutation intent, submitted/terminal receipt, output inventory/digests/publish receipt, observed change/revision, owner lease, 오류·불확실성 이유다. 입력에 credential이나 native Python 객체를 저장하지 않는다. session ID만으로 문서 내용 동일성을 증명하지 않는다.

### 9.2 제출과 receipt의 순서

SQLite transaction은 stage의 유일한 active attempt와 host target lease를 확보한다. mutation intent는 native 호출 **전에** durable commit한다. journal DB는 local supported filesystem을 사용하고 필요한 write-ahead 기록/동기화를 명시한다. 제안은 WAL+`synchronous=FULL`이며 해당 filesystem에서 durable write를 제공할 수 없으면 durable-resume capability를 끈다. journal 성공 반환 이전에 native side effect를 호출하지 않는다. 여러 orchestrator가 같은 journal을 사용해 같은 stage를 동시에 제출하지 못하도록 unique constraint와 transactional compare-and-set을 사용한다. host도 session/target mutation fence를 적용한다.

```text
prepare → claim → validate/rebind → durable intent commit → native submit
      → accepted receipt commit → poll/reconcile → terminal receipt commit
      → output/assignment 확인 → stage complete → 다음 stage
```

intent commit 직후 실제 send 전에 crash가 나면, 저장소만 보고 send 여부를 알 수 없다. terminal receipt 없는 intent는 `possibly_submitted/outcome_unknown`이다. 자동으로 not_started로 돌리지 않는다. 반대로 claim까지만 있고 intent가 전혀 없는 stage는 이전 owner 종료와 lease 상태를 확인한 후 안전하게 다시 준비할 수 있다. lease 만료는 native 작업 종료 증거가 아니다.

### 9.3 재시작 분기

| 관측 상태 | 허용 동작 |
|---|---|
| intent 없음, 다른 active owner/native lease 없음 | precondition 재확인 후 새 attempt 시작 |
| 같은 native session의 request/job 진행 중 | 원래 ID 조회. 새 mutation 전송 금지 |
| request terminal receipt 있음 | 실제 결과/출력과 reconcile하고 단계 확정 |
| request_get 미발견·오류 또는 job 이력 pruning | no-effect 증거 아님. retained receipt/문서/산출물로 reconcile, 불가하면 blocked_unknown |
| session이 바뀌었고 이전 native refs 만료 | 저장 문서·source digest·유일한 asset locator 확인 후 refs 재발급. 재실행 여부는 별도로 결정 |
| native cancel grace 만료 | caller 결과 unknown, native fence 유지. S02 적용 |
| stage output 일부만 게시됨 | publish receipt와 소유 digest를 대조해 완료/부분 게시 상태 복원 |
| input/spec/recipe 변경 | 기존 단계 재사용 금지. 새로운 run 또는 명시한 수정 계획 필요 |

`request_not_observed`는 기존 Painter 코드에서도 “no effect의 증거가 아님”이다. absence를 idempotency 키 재사용 또는 자동 재전송의 허가로 해석하지 않는다. 파일 존재는 export stage의 한 관측일 뿐 project edit/material assignment 완료의 증거가 아니다. native document identity는 path+저장 source/hash+asset의 유일한 의미 식별 근거를 사용하고 이름만 같은 대상에 바인딩하지 않는다. 유일성을 확보하지 못하면 `target_identity_ambiguous`로 멈춘다.

### 9.4 단계별 성공과 재시도

단계는 preflight, import/create, native edit/compute, export, output contract check, publish, receiver import, receiver assignment, save/preview처럼 실패 효과가 다른 경계로 나눈다. export·게시·import·할당을 하나의 성공 bool로 합치지 않는다. downstream digest가 바뀌면 의존 단계만 무효화한다. 이미 완료된 다른 batch input은 재작업하지 않는다.

재시도는 read-only transient 조회와 **side effect가 발생하지 않았다는 증거가 있는** 준비 실패에 한정한다. 동일 operation 자동 submit retry는 없고, 재실행 필요 시 새 attempt와 명시한 reconciliation 근거가 있어야 한다. read-only 조회도 caller deadline과 유한 backoff 횟수 내에서 끝난다. terminal unknown은 실패/취소 확정이 아니며 지원한 복구가 해결하지 못하면 `blocked_unknown`을 반환한다. 영구 대기 또는 완료될 때까지 무제한 재시도하는 job은 만들지 않는다.

유한 stage/run deadline은 S02의 외부 MCP/orchestrator clock이 소유한다. native Qt timer가 멈춰도 외부 polling/BridgeClient I/O와 backoff는 그 deadline으로 끝난다. stage timeout은 native stage를 실패 확정으로 바꾸는 신호가 아니며 durable intent와 미해결 lease를 남긴다. 파일 hash·tile 비교의 긴 루프도 기존 청크 경계에서 남은 deadline/cancel을 확인한다.

고수준 공개 tool 제안은 각 제품의 `workflow_plan`, `workflow_run`, `workflow_get`, `workflow_cancel`, `workflow_resume`다. 정확한 도구명·선택 인자·exchange /2 스키마는 아래 변경 계약 목록에 묶어 실제 적용 전 결정한다. 기존 low-level tools와 top-level result schema는 보존한다.

직접 반례: intent 후 전송 전 crash; native 제출 후 응답 전 crash; receipt commit 실패; 같은 stage에 두 orchestrator; 256 job 이력 pruning; bridge/session reload; 파일만 생성되고 assignment 미실행; unknown job 뒤 두 번째 쓰기; 늦은 terminal callback. 이 사례는 해당 함수의 최소 직접 검증으로만 다루며 전체 E2E 반복 gate로 만들지 않는다.

## 10 sp-ai-projector 수정 명세

공통 output spec/receipt와 결합하기 전에 아래 기존 결함을 해당 repository에서 최소 diff로 수정한다. 생성 모델의 출력 자체에 대한 미적 보장은 하지 않는다. 실제 native 적용·scope·PBR 의미·비동기 target 정합성을 완료 조건으로 삼는다.

### X01 Texture Set와 UDIM의 일관된 fallback

수정: `sp_ai_projector/projection/pipeline.py::prepare/material_of/textures_for_render`. single texture-set 판정에 unique TS 이름과 target 개수가 혼용된다. [Projection pipeline][src-x-pipeline]

`resolve_texture_set_mapping(targets)`의 한 결과를 세 경로가 공유한다. logical TS 수와 UDIM tile 수를 별도로 가진다. single TS+복수 UDIM에서도 같은 fallback material을 선택하며 없는 tile을 다른 tile로 대체하지 않는다. ambiguous multi-TS fallback은 명시적 mapping을 요구한다.

직접 반례: TS 하나+1001/1002; 서로 다른 TS가 같은 tile ID; 명시 mapping과 fallback 우선순위.

### X02 부분 투영의 최종 보호 범위

수정: `pipeline.py::export_layers/export_flat`. whole UV island base/mask 대신 request scope와 실제 accepted coverage를 최종 composite에도 적용한다. [Projection pipeline][src-x-pipeline]

`effective_mask = requested_scope ∩ visible/valid_projection ∩ accepted_coverage ∩ layer_mask`를 base/color와 모든 PBR 채널에서 공유한다. feather/opacity는 정의한 합성 규칙의 가중치이며 protected region을 다시 활성화하지 않는다. scope 밖 결과는 원본 source sample 또는 변경하지 않는 native layer/mask로 보존한다. layer export와 flat export가 같은 의미를 가져야 한다.

직접 반례: island의 작은 patch만 요청; hole/occluded region; soft edge; scope 밖 original base/roughness 정확 보존.

### X03 실제 합성 기여도를 반영한 provenance

수정: `pipeline.py`의 mask argmax 기반 provenance 및 실제 blend 경로. source-over 방식의 normal blend인 경우 각 layer의 실효 alpha와 위 layer를 포함해 `w_i = alpha_i × product(1 - alpha_j for j above i)`를 사용하고 기존 base의 잔여 기여도도 포함한다. 독립 mask의 최대값을 최종 결과의 주된 source로 오인하지 않는다.

다른 blend mode·confidence blend는 실제 forward 합성식의 contribution 정의를 사용한다. 음수/비선형 기여가 있어 단일 source attribution이 정확하지 않으면 `attribution_approximate`와 방법을 기록한다. 외관이 다르게 합성됐는데 normal-over 식을 무조건 적용하지 않는다. provenance는 품질 원인 추적용이며 잘못된 mask 판정을 덮는 도구가 아니다.

직접 반례: 하위 alpha .9와 상위 .8에서 실제 기여 .18/.8; base residual; additive/nonlinear blend.

### X04 모든 채널의 같은 projection context

수정: `projection/channels.py::project_image/normal_detail_pass/ChannelGenerator.run`과 pipeline의 context 전달. scope/accept mask/requested/opacity/cutaway 정보의 일부가 채널 생성 경로에서 빠지는 부분을 연결한다. [Projection channels][src-x-channels]

`ProjectionContext` 제안 필드: document/session generation, mesh/UV/tile identity, camera, cutaway, request scope, accepted mask, render opacity, occlusion/depth bounds, color/data role, tangent/normal convention, output spec. Base Color/normal/scalar 채널은 같은 immutable context를 사용한다. 오래된 caller가 일부 정보를 주지 않으면 추정 default로 보호 영역을 넓히지 않고 필수 정보 부재를 반환한다. normal-detail pass에서도 render opacity·accept mask를 동일하게 반영한다.

직접 반례: Base Color는 잘린 scope, Roughness는 전체 scope; cutaway view에서 normal backprojection; opacity=0인 부분의 scalar 변화; stale context와 새 session.

### X05 normal tangent와 seam

수정: `projection/channels.py::corner_tangents/texel_tangent_frames/normal_detail_pass` 및 normal projection/packing. tangent grouping key에 position/UV뿐 아니라 normal split·handedness 조건을 반영한다. 이 수정만으로 MikkTSpace/목표 renderer와 일치했다고 주장하지 않는다. [Projection tangent][src-x-channels]

목표 basis를 OutputSpec에 명시한다. native exported tangent 또는 실제 지원하는 검증된 basis provider를 선택하고 mirrored UV·hard edge·degenerate UV·normal index split을 보존한다. 지원하지 않는 basis는 `tangent_basis_unavailable`로 명시하며 임의 근사와 Y flip을 정확한 등가물로 취급하지 않는다. 새 basis library가 필요하면 의존성 도입 항목으로 따로 결정한다. normal은 data role로 처리하고 transform 뒤 요구된 convention/normalization과 실제 renderer의 같은 기준을 연결한다.

직접 반례: 같은 position/UV의 다른 normal index; mirrored UV handedness; hard edge; 0-area UV triangle; 동일 texture를 목표 basis에서 표시한 seam. 마지막 외관 검증은 native 환경 필요 항목이다.

### X06 비동기 작업의 target 고정

수정: `ui/material_tab.py::_start/_apply`, project change handler; `ui/panel.py`의 기존 project generation guard를 재사용한다. [Material UI][src-x-ui] [Panel generation][src-x-panel]

job 시작 시 document/session generation·target Texture Set·stack/layer·입력 digest를 캡처한다. 완료 callback과 Apply는 시작 context가 현재와 같은지 검증한다. 작업 도중 사용자가 선택한 다른 target을 조용히 적용 대상으로 쓰지 않는다. project change는 결과를 stale로 표시하고 실행 중 작업에 supported cancel을 요청한다. stale 결과 파일은 사용자 선택 없이 다른 project에 적용하지 않는다. UI destroyed 이후 callback도 generation/weak-lifetime guard로 종료한다.

제안 `MaterialApplyContext`는 위 identity뿐 아니라 시작 시점의 **실제 uv_scale 값**을 가진 immutable 구조다. `_start`에서 만들고 `_apply(layer_name, maps, context)`에 전달해 자동 적용은 frozen scale/target을 사용한다. `_apply` 시점에 `self.uv_scale.value()`를 다시 읽어 자동 결과의 물리적 scale을 바꾸지 않는다. 사용자가 수동 Apply로 다른 scale/target을 의도한 경우에만 새 explicit apply context를 만들고 그 target/spec를 다시 확인한다. 실제 native scale 적용 성공은 X07에서 검증한다.

직접 반례: 생성 중 project 교체; Texture Set만 교체; 작업 A보다 B가 먼저 완료; 닫힌 tab callback; stale file은 보존되지만 native apply 없음.

추가 직접 반례: 다운로드 시작 scale=1 → 실행 중 UI scale=8 → auto apply는 원래 1을 사용하거나 stale로 반환하며 조용히 8을 적용하지 않는다.

### X07 native 필수 설정의 실패를 숨기지 않기

수정: `sp_bridge/api.py::_set_mask_source/_set_uv_projection`, `sp_bridge/material.py`의 uv_scale 설정. Raw/Data 역할·UV projection/wrap·scale의 필수값을 setter 뒤 가능한 native getter로 확인한다. [Painter bridge][src-x-bridge] [Material bridge][src-x-material]

필수 설정이 실패했는데 sRGB/default projection으로 계속 성공시키지 않는다. 적용 전 capability로 잡을 수 있으면 native mutation 전에 중단한다. 일부 layer 생성 뒤 실패하면 소유분 정리와 잔여 변경을 반환한다. 명시적으로 허용한 preview degradation만 `degraded`로 반환하며 final contract 충족과 구분한다. caller가 required로 지정한 값은 warning만으로 통과할 수 없다.

### X08 Sampler export signature 적응

수정: `sampler_plugin/spaip_sampler_bridge/spaip_sampler_bridge.py` export 호출. generic TypeError를 잡아 export_dir만 다시 호출하는 fallback을 제거한다. [Projector Sampler bridge][src-x-sampler]

설치 버전/관측 signature에 맞는 adapter를 **호출 전에** 선택하고 필요한 filename/format/bit depth 옵션을 그 adapter에 매핑한다. Python signature introspection이 안 되는 binding은 확인된 version catalog의 경로만 사용한다. 실행 중 TypeError는 side effect 이전이라는 증거가 아니므로 옵션을 버리고 재시도하지 않는다. export outcome 불명은 native 상태/산출물과 reconcile한다. 지원하지 않는 signature는 입력 전에 오류다.

직접 반례: native 내부 TypeError가 일부 파일 생성 후 발생; legacy API가 format 인자 미지원; caller filename/quality 옵션 손실; 빈 export 후 kwargs 제거 재시도 방지.

## 11 변경 대응표와 실제 적용 단위

앞선 소스 검토에서 이 작업 목표와 직접 관련된 개선을 38개 수정 단위로 묶었다. 같은 근본 원인의 세부 증상은 해당 단위의 직접 반례에 포함했다. 항목 수는 구현 완료 수나 모든 버전의 결함 총수가 아니다.

| ID | 수정 단위 | 본문 / 묶음 |
|---|---|---|
| C01 | 요청 한도, inflight dedup, 복구 도구, terminal receipt | 5 / B1 |
| C02 | changes_applied, unknown revision/ref 처리 | 5 / B1 |
| C03 | 출력 사양과 실제 파일·의미 비교 | 4.1–4.2, 5 / B2 |
| C04 | 교환 v1 호환, v2 의미, 실제 receiver assignment | 5 / B5 |
| C05 | 파일 교환 N² hashing과 async immutable input | 5 / B7 |
| C06 | durable stage, crash ambiguity, reconciliation | 9 / B5 |
| C07 | staging, no-clobber, 게시 소유권, dependent files | 4.3 / B2 |
| P01 | 타일별 해상도·실제 메모리 예산 | 6 / B3 |
| P02 | capture export·decoder·history 정밀도 | 6 / B3 |
| P03 | 목표 충족·변화·보호 영역·유효 no-op | 6 / B3 |
| P04 | mesh index·연속 경로·sampling/cancel | 6 / B3 |
| P05 | recipe 정적 compile·deferred field·소유 cleanup | 6 / B1 |
| P06 | UI profile·calibration lifetime·미지원 capability | 6 / B5 |
| P07 | editable recipe·bake·output·save 전체 pipeline | 6 / B6 |
| D01 | user inputs/metadata를 포함한 exact restore | 7 / B1 |
| D02 | shadow graph의 순차 patch validation | 7 / B1 |
| D03 | baker plan 실제 write set와 staging rewrite | 7 / B2 |
| D04 | input/output별 색공간·encoder 정밀도 | 7 / B2 |
| D05 | texture/SBSAR inventory와 충돌·완료 검증 | 7 / B2 |
| D06 | 실제 final maps와 결합한 native preview | 7 / B6 |
| D07 | fingerprint 비용과 외부 native 변경 감지 | 7 / B7 |
| D08 | Qt/Designer에 의존하지 않는 SAT runner | 7 / B5 |
| S01 | 정확 output set·channel·depth 확인 | 8 / B2 |
| S02 | finite timeout/cancel grace와 native lease | 8 / B4 |
| S03 | parameter actual-value·target dimensions·physical size | 8 / B4 |
| S04 | batch 재시작·입력 digest·semantic ref 재취득 | 8–9 / B4 |
| S05 | 저장 관측 수준·no-op·unknown 후 위험 동작 차단 | 8 / B4 |
| S06 | UI export OS/profile 사전 선택 | 8 / B4 |
| S07 | final export와 compute barrier 중복 제거 조건 | 8 / B7 |
| S08 | crash/hang/opacity-loss 편집의 지원 경계 | 8 / B5 |
| X01 | single-TS/multi-UDIM mapping 일관성 | 10 / B6 |
| X02 | layer/flat export의 요청 범위 보존 | 10 / B6 |
| X03 | 실제 합성식 기반 contribution/provenance | 10 / B6 |
| X04 | PBR 전 채널의 공통 projection context | 10 / B6 |
| X05 | normal split·handedness·목표 tangent basis | 10 / B6 |
| X06 | 비동기 project/target generation guard | 10 / B6 |
| X07 | 필수 Raw/Data·projection·scale 실패 처리 | 10 / B6 |
| X08 | export signature 사전 선택과 unsafe retry 제거 | 10 / B6 |

### 11.1 새 내부 코드와 공개 계약 변경 후보

| 구분 | 제안 파일/계약 | 적용 목적 |
|---|---|---|
| 내부 공통 코드 | `substance_mcp_common/request_ledger.py` | 공유 요청 receipt·dedup. native 객체 없음 |
| 내부 공통 코드 | `substance_mcp_common/output_spec.py`, `artifacts.py` | spec·observed artifact·게시 receipt |
| 내부 공통 코드 | `substance_mcp_common/workflow_store.py`, `workflows.py` | SQLite durable state와 stage 실행 |
| 내부 공통 코드 | `substance_mcp_common/sat.py` | 설치 capability·typed argv·staging 재사용 |
| 제품 외부 runtime | `painter_mcp/workflows.py`, `designer_mcp/sat_runner.py`, 제품별 workflow adapter | 기존 low-level 도구를 순서 있게 연결 |
| 기존 contract 확장 후보 | `painter_mcp_contract/paint.py`, `recipe.py`, `output.py`; `designer_mcp_contract/domain.py`; `sampler_mcp_contract/output.py`, `workflows.py` | 선택적 spec·품질/시간 제한·고수준 workflow 입력 |
| 공개 도구 후보 | 제품별 workflow plan/run/get/cancel/resume, material_apply | 기존 tool를 유지한 고수준 작업 |
| 교환 스키마 후보 | `substance-material-exchange/2` | output 의미·assignment·dependency·conversion receipt |
| 아직 도입하지 않는 의존성 | 원본 정밀도 reader, 목표 tangent basis provider가 기존 runtime에 없을 때만 | 실제 필요/호환성 확인 후 별도 선택 |

새 common 파일은 기존 wheel force-include와 host installer의 package-directory 복사 범위 안에 있다. 이 이유로 전체 packaging 구조를 바꾸지 않는다. source import가 Adobe/Qt를 요구하는 모듈은 host 경로에 유지하고, 외부 SAT/workflow가 host-only module을 우회 import하지 않게 한다. 설치 확인은 새 파일의 포함·import 경로에 한정한다. [공통 패키지][src-common-package] [Painter installer][src-p-install]

### 11.2 실제 수정 순서

1. 두 repository에서 각각 고정 SHA를 기준으로 분리된 작업 브랜치/작업 사본을 준비한다. 다른 진행 중 변경을 섞거나 docs-only main에 구현 경로가 있다고 가정하지 않는다.
2. B1의 상태·복구·사전 검증을 먼저 고쳐 이후 실패가 정확하게 보고되도록 한다.
3. B2에서 사양·산출물·게시·실제 write set을 연결한다. 이 공통 모델 없이 제품별 임의 success flag를 늘리지 않는다.
4. B3/B4는 독립 제품 범위에서 병행할 수 있다. C02/C03/S02의 공유 계약 변경은 먼저 합의해 같은 결과가 제품별로 다르게 해석되지 않게 한다.
5. B5는 알려진 low-level 결과만 조합한다. 미지원 UI/native 단계가 있는 계획은 실행 전에 반환한다.
6. B6는 native editable 결과와 final maps를 연결하고 projector의 scope/채널/target 결함을 수정한다. B7은 해당 경로를 고칠 때만 함께 반영한다.

이는 커밋/PR/배포 실행 지시가 아니다. 현재 명세에는 새 의존성 설치, 공개 계약 실제 변경, 파일 삭제, push가 포함되지 않는다. 실제 적용 시 변경할 계약과 근거를 이 목록으로 구체적으로 검토할 수 있다.

## 12 구현 후 확인 범위

현재는 설계 요청이므로 아래 명령이나 native 시나리오를 실행하지 않았다. 수정이 시작되면 **변경 지점의 직접 반례**를 가장 낮은 충분한 단계로 확인한다. 같은 조건의 통과 명령 재실행, 전체 regression/E2E/coverage/benchmark/CI를 묶은 상시 gate는 만들지 않는다.

| 변경 | 최소 확인 대상 | 증명하지 않는 것 |
|---|---|---|
| Python 함수·schema | 변경 파일의 compile/type/lint 중 기존 환경에서 적용 가능한 L1 | native 앱 호환·외관 |
| ledger/recipe/shadow graph/store | 본문의 해당 직접 반례를 기존 테스트에 필터링하거나 버그 재현에 필요한 최소 case로 L2 확인 | 전체 제품의 동작 |
| 공유 공개 결과/데이터 모델 | 변경 package의 관련 계약 소비 경로에 한해 L3 | 전체 workspace |
| no-clobber/rollback/unknown fence | 실제 위험 분기의 동시 쓰기·부분 실패·late callback 직접 case | 무관한 보안 전수 감사 |
| decoder/export/preview/native UI | 대상 앱·설정·입력의 변경 경로를 제한해 실제 관측해야 함 | 다른 버전·다른 UI profile |

후속 검증의 예시는 선택한 테스트 파일/노드가 실제 존재할 때의 `pytest path::case -q` 또는 해당 프로젝트 기존 runner의 필터다. 존재하지 않는 테스트 명령을 완료 증거로 적지 않는다. full E2E와 전체 suite는 별도 명시 요청 없이 실행하지 않는다. 실제 위험을 확인할 native 장비가 없으면 소스 수정 완료와 실기 미검증을 나눠 반환한다.

제품별 실제 앱 관측은 다음 쟁점을 해결할 때만 필요하다.

- Painter: supported UI profile, 4K/혼합 UDIM·16bit native capture/undo, 목표/보호 영역, mesh 기반 입력과 실제 brush footprint.
- Designer: installed SAT plan/option schema, 정확 graph restore의 native input/metadata API, 실제 exported-material viewer binding, 해당 format encoder 결과.
- Sampler: installed model/usage naming·parameter getter·cancel callback, 실제 save completion/dirty observation, 지원 UI route의 known hang 조건.
- Projector: 목표 renderer tangent basis와 seam, 공통 PBR scope가 실제 Painter에서 보존되는지, project 전환 callback이 native apply를 막는지.

기준 저장소의 외부 MCP는 Python >=3.11 및 `mcp>=1.25,<2`를 선언한다. 이는 이 작업에서 실제 설치·실행한 dependency 버전이라는 뜻이 아니다. Adobe native Python/Qt 및 SAT는 제품 설치본의 버전·기능을 확인해 경로를 선택한다. [기준 pyproject][src-package]

## 13 독립 검수 결과

검수 대상은 이 문서의 구현 준비 계약이다. 실제 구현 성능·native 앱 실행·예술적 결과에 대한 무조건 합격 판정이 아니다.

| 검수역 | 고정 검수 범위 | 현재 판정 |
|---|---|---|
| 품질 | 해상도/정밀도, 목표·보호 영역, 출력 의미, final-material preview, PBR scope/tangent | PASS. Q1–Q6 범위 미해결 blocker 0건 |
| 자동화 | durable intent/receipt, 안전한 재개, 유한 timeout, 실제 assignment, UI 경로, 독립 SAT | PASS. A1–A6 범위 미해결 blocker 0건 |
| 안정성 | 중복/한도, 변경 상태, 정확 rollback, 순차 patch, 게시 경합, native lease/save | PASS. 고정 안정성·복구 범위 미해결 blocker 0건 |

최종 판정 전에 반려된 다음 다섯 계약을 수정했고, 해당 검수역이 변경분을 재확인해 해소 판정했다. 검수 기준을 추가해 전체 검토를 반복하지 않았다.

| 지적 | 수정된 계약 | 판정 |
|---|---|---|
| Q-B01 | P03 changed/goal mask, 목표 predicate, 보호 channel observation 분리 | 해소 |
| Q-B02 | D06 live-graph/납품 map preview와 actual bound digest/mapping 분리 | 해소 |
| Q-B03 | X06 MaterialApplyContext에 시작 uv_scale 고정, manual Apply만 새 context | 해소 |
| STAB-01 | C02 unknown 시 generation/ref 무효화, resync 전 mutation 차단 | 해소 |
| AUTO-B1 / 안정성 공동 | S02/C06 host 외부 deadline, 전체 I/O 제한, hang 시 unknown+fence 유지 | 해소 |

세 판정은 현재 문서의 구체 계약에 대한 것이며, 실행 코드나 제품을 “완벽”하다고 인증한 것이 아니다. native 실기 미확인 항목은 12절대로 남는다.

## 14 근거와 확인 한계

아래 소스 링크는 모두 위 표의 고정 commit을 사용한다. 사실은 해당 코드와 확인한 공식 문서에, 새 알고리즘·파일·오류 code는 이 문서의 제안에 해당한다. 기본 timeout과 메모리 정책은 설계 선택이며 실측된 성능 수치가 아니다. 8K 메모리 산식은 픽셀 수×채널 수×채널 bytes이며 native/decoder 추가 overhead를 포함한 총 peak 수치가 아니다.

설계·검수 단계에서 수행한 것은 GitHub 고정 source/HEAD 확인, 지정 호출 경로 읽기, 독립 설계 검수, 명세 작성이다. 실행 코드 변경, compile/lint/typecheck/test/build, L4, Adobe 앱/native render, dependency 설치, PR/배포는 수행하지 않았다. 이후 사용자 지시에 따라 명세와 README 안내를 문서 커밋으로 GitHub에 반영한다. 문서의 직접 반례는 향후 해당 변경 검증용 설계이며 현재 test pass 기록이 아니다.

[src-package]: https://github.com/muhwagwa0112/substance-mcp-development-plan/blob/ca550f3efc82cfc111766e83f1bcf4fe436981bc/pyproject.toml
[src-common-package]: https://github.com/muhwagwa0112/substance-mcp-development-plan/blob/ca550f3efc82cfc111766e83f1bcf4fe436981bc/products/common/pyproject.toml
[src-runtime]: https://github.com/muhwagwa0112/substance-mcp-development-plan/blob/ca550f3efc82cfc111766e83f1bcf4fe436981bc/substance_mcp_common/runtime.py
[src-exchange]: https://github.com/muhwagwa0112/substance-mcp-development-plan/blob/ca550f3efc82cfc111766e83f1bcf4fe436981bc/substance_mcp_common/exchange_tools.py
[src-p-registry]: https://github.com/muhwagwa0112/substance-mcp-development-plan/blob/ca550f3efc82cfc111766e83f1bcf4fe436981bc/painter_mcp_host/registry.py
[src-p-contract]: https://github.com/muhwagwa0112/substance-mcp-development-plan/blob/ca550f3efc82cfc111766e83f1bcf4fe436981bc/painter_mcp_contract/paint.py
[src-p-raster]: https://github.com/muhwagwa0112/substance-mcp-development-plan/blob/ca550f3efc82cfc111766e83f1bcf4fe436981bc/painter_mcp_host/services/paint_layer_raster.py
[src-p-capture]: https://github.com/muhwagwa0112/substance-mcp-development-plan/blob/ca550f3efc82cfc111766e83f1bcf4fe436981bc/painter_mcp_host/services/paint_raster.py
[src-p-paint]: https://github.com/muhwagwa0112/substance-mcp-development-plan/blob/ca550f3efc82cfc111766e83f1bcf4fe436981bc/painter_mcp_host/services/paint.py
[src-p-mesh]: https://github.com/muhwagwa0112/substance-mcp-development-plan/blob/ca550f3efc82cfc111766e83f1bcf4fe436981bc/painter_mcp_host/services/mesh_coordinates.py
[src-p-geometry]: https://github.com/muhwagwa0112/substance-mcp-development-plan/blob/ca550f3efc82cfc111766e83f1bcf4fe436981bc/painter_mcp_host/obj_geometry.py
[src-p-recipe]: https://github.com/muhwagwa0112/substance-mcp-development-plan/blob/ca550f3efc82cfc111766e83f1bcf4fe436981bc/painter_mcp_host/services/recipe.py
[src-p-versions]: https://github.com/muhwagwa0112/substance-mcp-development-plan/blob/ca550f3efc82cfc111766e83f1bcf4fe436981bc/painter_mcp_host/host_versions.py
[src-p-install]: https://github.com/muhwagwa0112/substance-mcp-development-plan/blob/ca550f3efc82cfc111766e83f1bcf4fe436981bc/painter_mcp/install.py
[src-d-patch]: https://github.com/muhwagwa0112/substance-mcp-development-plan/blob/ca550f3efc82cfc111766e83f1bcf4fe436981bc/designer_mcp_host/patch.py
[src-d-cli]: https://github.com/muhwagwa0112/substance-mcp-development-plan/blob/ca550f3efc82cfc111766e83f1bcf4fe436981bc/designer_mcp_host/cli_jobs.py
[src-d-output]: https://github.com/muhwagwa0112/substance-mcp-development-plan/blob/ca550f3efc82cfc111766e83f1bcf4fe436981bc/designer_mcp_host/output.py
[src-d-viewer]: https://github.com/muhwagwa0112/substance-mcp-development-plan/blob/ca550f3efc82cfc111766e83f1bcf4fe436981bc/designer_mcp_host/viewer.py
[src-s-output]: https://github.com/muhwagwa0112/substance-mcp-development-plan/blob/ca550f3efc82cfc111766e83f1bcf4fe436981bc/sampler_mcp_host/output.py
[src-s-parameters]: https://github.com/muhwagwa0112/substance-mcp-development-plan/blob/ca550f3efc82cfc111766e83f1bcf4fe436981bc/sampler_mcp_host/parameters.py
[src-s-native]: https://github.com/muhwagwa0112/substance-mcp-development-plan/blob/ca550f3efc82cfc111766e83f1bcf4fe436981bc/sampler_mcp_host/native.py
[src-s-workflow]: https://github.com/muhwagwa0112/substance-mcp-development-plan/blob/ca550f3efc82cfc111766e83f1bcf4fe436981bc/sampler_mcp_host/workflows.py
[src-s-project]: https://github.com/muhwagwa0112/substance-mcp-development-plan/blob/ca550f3efc82cfc111766e83f1bcf4fe436981bc/sampler_mcp_host/project.py
[src-s-ui-export]: https://github.com/muhwagwa0112/substance-mcp-development-plan/blob/ca550f3efc82cfc111766e83f1bcf4fe436981bc/sampler_mcp_host/ui_export.py
[src-x-pipeline]: https://github.com/muhwagwa0112/sp-ai-projector/blob/4f47c14cb1a942839f0560a3cae90320a6b87a96/sp_ai_projector/projection/pipeline.py
[src-x-channels]: https://github.com/muhwagwa0112/sp-ai-projector/blob/4f47c14cb1a942839f0560a3cae90320a6b87a96/sp_ai_projector/projection/channels.py
[src-x-ui]: https://github.com/muhwagwa0112/sp-ai-projector/blob/4f47c14cb1a942839f0560a3cae90320a6b87a96/sp_ai_projector/ui/material_tab.py
[src-x-panel]: https://github.com/muhwagwa0112/sp-ai-projector/blob/4f47c14cb1a942839f0560a3cae90320a6b87a96/sp_ai_projector/ui/panel.py
[src-x-bridge]: https://github.com/muhwagwa0112/sp-ai-projector/blob/4f47c14cb1a942839f0560a3cae90320a6b87a96/sp_ai_projector/sp_bridge/api.py
[src-x-material]: https://github.com/muhwagwa0112/sp-ai-projector/blob/4f47c14cb1a942839f0560a3cae90320a6b87a96/sp_ai_projector/sp_bridge/material.py
[src-x-sampler]: https://github.com/muhwagwa0112/sp-ai-projector/blob/4f47c14cb1a942839f0560a3cae90320a6b87a96/sampler_plugin/spaip_sampler_bridge/spaip_sampler_bridge.py
[doc-sbsrender]: https://adobedocs.github.io/substance-automation-toolkit/pysbs/sat_commandlines/sbsrender_options.html

공식 API의 범위 확인에 사용한 문서:

- [Painter Paint API](https://experienceleague.adobe.com/en/docs/substance-3d-dev/painter-python/api/substancepainter-package/layerstack-module/layers-and-effects/paint): native Python 직접 stroke 접근 범위와 UI route의 구분.
- [Painter export API](https://experienceleague.adobe.com/en/docs/substance-3d-dev/painter-python/api/substancepainter-package/export): 완료·취소·reported output의 의미.
- [Painter baking API](https://experienceleague.adobe.com/en/docs/substance-3d-dev/painter-python/api/substancepainter-package/baking): 기존 async bake/StopSource 보존의 근거.
- [SAT command lines](https://adobedocs.github.io/substance-automation-toolkit/pysbs/sat_commandlines/sat_commandlines.html) 및 [sbsrender options][doc-sbsrender]: 외부 CLI와 출력별 precision/color 옵션. 실제 설치본의 version capability가 우선한다.
- [Sampler release notes](https://experienceleague.adobe.com/en/docs/substance-3d-sampler/using/release-notes/all-changes): 기능/스크립트/버전 경계. 문서에 기능이 있다고 현재 지원 profile의 실기 성공으로 간주하지 않는다.

