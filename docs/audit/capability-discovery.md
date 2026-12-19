# Adobe 및 Crafting Apps 기능 조사

조사 대상의 시작 커밋은 `491d39d30d0a7fb6eacbb1df631a4dbe0af98a2a`다. 외부 Git 저장소는 기본 브랜치에서 얕게 복제했고, 아래의 고정 리비전에서 실행 코드, 선언 또는 스키마, 테스트 경로와 라이선스를 확인했다. 외부 스위트 및 Adobe 호스트 테스트는 실행하지 않았다. Windows와 macOS에서 메뉴, 패널, 작업 영역, 접근성 트리, 환경설정, 키보드 설정, 설치 효과 및 플러그인 전체를 수집하는 작업은 `NOT_RUN`이다. 조사 환경은 Linux x86-64이며 사용 가능한 라이선스 Adobe 호스트가 연결되어 있지 않았다.

## API와 버전 증거

| 제어 표면 | 확인한 계약과 제약 | 증거 |
| --- | --- | --- |
| Premiere UXP | Adobe는 25.2를 공개 베타, 25.6을 정식 공개로 기록한다. 26.3의 선택과 액션 잠금 계약 변경은 구버전 호출과 분리해야 한다. 26.5는 전사 실행을 추가한다. 27.0에서 호스트의 `Application` 클래스 노출이 제거되고, AE 제작 MOGRT의 단일 실행 텍스트 편집과 타임코드 변환이 추가되었다. `PointKeyframe.value`는 읽을 때 좌표 배열을 포함한 객체이며 쓸 때 `PointF`를 사용한다. 전사 옵션 키는 `language`다. | [공식 레퍼런스](https://developer.adobe.com/premiere-pro/uxp/ppro-reference/) · [변경 이력](https://developer.adobe.com/premiere-pro/uxp/changelog/) · [27.0.0 타입 선언](https://registry.npmjs.org/@adobe%2fpremierepro/27.0.0) · [27.x 예제 소스](https://github.com/AdobeDocs/uxp-premiere-pro-samples/tree/eaa0bc29e5948a3406b11ad688f6d2837ed2f8c2/sample-panels/premiere-api) |
| Premiere UXP Hybrid | 26.2부터 C++ 공유 객체를 UXP가 로드할 수 있다. UXP Hybrid SDK는 Adobe Developer Console의 별도 SDK이며 네이티브 컴퓨팅을 연결한다. 이 경로에서 노출되지 않은 편집 기능에 접근 가능한지는 개별 검증이 필요하다. | [Adobe UXP Hybrid 가이드](https://developer.adobe.com/premiere-pro/uxp/plugins/hybrid-plugins/) |
| Premiere C++ SDK | Adobe Developer Console에서 배포한다. 공개 커뮤니티 가이드에는 임포터, 익스포터, 전환 및 GPU 효과 등을 위한 별도 플러그인 인터페이스가 있다. 공식 SDK 바이너리나 헤더의 허가된 다운로드 및 호스트 빌드는 수행하지 않았다. | [Adobe 개발자 페이지](https://developer.adobe.com/premiere/) · [커뮤니티 SDK 가이드](https://ppro-plugins.docsforadobe.dev/) |
| Premiere CEP, ExtendScript, QE | Adobe의 CEP 12 Cookbook 및 `CSInterface.js`는 패널과 ExtendScript 호스트 연결을 정의한다. 커뮤니티 가이드는 `app.enableQE()`를 문서화하며 반환되는 QE 내부 객체의 편집 계약에는 공식 안정성 보장이 확인되지 않았다. 기능별 버전 게이트, 동시 편집 격리, 후조건 관찰을 전제로 검토할 수 있다. | [Adobe CEP 12 소스](https://github.com/Adobe-CEP/CEP-Resources/tree/5fd8f99eb0c53f8facff8179c031bfdb837fdb4d/CEP_12.x) · [커뮤니티 스크립팅 가이드](https://ppro-scripting.docsforadobe.dev/application/application/#appenableqe) |
| After Effects ExtendScript | 공식 Adobe Help에서 JSX 스크립트, Windows 명령행 실행 및 스크립트의 파일·네트워크 접근 설정을 확인했다. 객체별 버전과 제약은 커뮤니티 레퍼런스로 교차 확인했다. 예를 들어 `Project.dirty`는 커뮤니티 문서에 17.5부터 동작하는 미문서 속성으로 표시된다. | [Adobe 스크립트 가이드](https://helpx.adobe.com/after-effects/using/scripts.html) · [커뮤니티 스크립팅 레퍼런스](https://ae-scripting.docsforadobe.dev/) · [Project.dirty](https://ae-scripting.docsforadobe.dev/general/project/#projectdirty) |
| After Effects UXP | Adobe의 독립 호스트 레퍼런스가 공개되어 있다. `require("aftereffects").app`에서 프로젝트, 프로퍼티, 폰트, 설정, 레이어, 3D 모델과 파라메트릭 메시 클래스를 제공한다. `Application` 표에서 27.0 최소 버전을 확인했다. 멤버별 최소 버전과 실제 호스트를 대조해야 한다. | [Adobe AE UXP](https://developer.adobe.com/after-effects/uxp/) · [AE UXP 호스트 API](https://developer.adobe.com/after-effects/uxp/after-effects-api/) · [Application](https://developer.adobe.com/after-effects/uxp/after-effects-api/application) |
| After Effects C++ 및 AEGP | Adobe SDK의 플러그인 릴리스는 별도의 개발자 배포가 필요하다. 커뮤니티 가이드에는 AEGP 프로젝트, 아이템, 컴포지션, 스트림, 키프레임, 렌더 큐 및 프레임 영수증을 다루는 suites가 있다. 실제 SDK 빌드, 코드 서명, 호스트 시험은 미수행이다. | [Adobe 개발자 페이지](https://developer.adobe.com/after-effects/) · [AEGP Suites 가이드](https://ae-plugins.docsforadobe.dev/aegps/aegp-suites/) |
| Adobe Media Encoder | Premiere UXP 25.6+ `EncoderManager`의 인코딩, 배치 시작과 이벤트 및 공식 AME UI 가이드를 확인했다. Premiere ExtendScript 가이드의 `app.encoder`는 AME 전달의 레거시 대안이다. 일부 외부 프로젝트의 AME Console 웹서비스 경로에는 해당 외부 코드 외에 이 조사에서 검증한 호스트 호환성 근거가 없다. | [Adobe EncoderManager](https://developer.adobe.com/premiere-pro/uxp/ppro-reference/classes/encodermanager) · [Adobe AME 사용 가이드](https://helpx.adobe.com/media-encoder/using/encode-export-video-audio.html) · [ExtendScript Encoder 가이드](https://ppro-scripting.docsforadobe.dev/general/encoder/) |
| Dynamic Link, aerender | Adobe는 Premiere와 After Effects에서 라이브 연계에 일치하는 주요 버전을 요구한다. Adobe의 `aerender` 문서는 프로젝트, 컴포지션 및 렌더 범위 옵션을 제공한다. 연결된 컴포지션의 프로젝트 소유권, 그래프 상태 및 산출물 검증은 별도 계약에 포함해야 한다. | [Adobe Dynamic Link](https://helpx.adobe.com/premiere-pro/using/dynamic-link.html) · [Adobe aerender](https://helpx.adobe.com/after-effects/using/automated-rendering-network-rendering.html) |
| Premiere 제품 내 AI | Auto Reframe, Scene Edit Detection, Text-Based Editing 및 Generative Extend의 UI 경로를 확인했다. 지원 언어, 플랜·크레딧, 오프라인 모델 유무는 설치 환경과 계정 정책에 따라 확인해야 한다. 미확인 UI 및 클라우드 작업은 승인 없이 호출할 수 없다. | [Auto Reframe](https://helpx.adobe.com/premiere-pro/using/auto-reframe.html) · [Scene Edit Detection](https://helpx.adobe.com/premiere-pro/using/scene-edit-detection.html) · [텍스트 기반 편집](https://helpx.adobe.com/premiere-pro/using/text-based-editing.html) · [Generative Extend](https://helpx.adobe.com/premiere-pro/using/generative-extend.html) |
| MCP | 조사 중 최신 스펙 주소는 2026-07-28 리비전으로 연결됐다. 배포한 SDK가 실제 협상한 리비전, stdio와 Streamable HTTP, 호스트 연결 및 보안 테스트는 각각 확인해야 한다. | [MCP 2026-07-28 스펙](https://modelcontextprotocol.io/specification/2026-07-28) · [Python SDK](https://github.com/modelcontextprotocol/python-sdk) |

Premiere의 추가 후보에는 Productions 탐색, 프로젝트 패널 정렬 및 탐색, Source Monitor, 애플리케이션 환경설정, C2PA 자격 증명 검사, 메타데이터, 프로젝트 변환, 네이티브 타임코드 변환, 프레임 내보내기 동시 제출, MOGRT 내 작성자 제약 검사, 렌더 완료 이벤트가 있다. Adobe 도크에서 찾은 클래스 및 공식 예제의 `src/prProduction.ts`, `src/projectPanel.ts`, `src/sourceMonitor.ts`, `src/appPreference.ts`, `src/c2pa.ts`, `src/metadata.ts`, `src/projectConverter.ts`, `src/tickTime.ts`, `src/encoderManager.ts`를 확인했다. 프로젝트 상태를 변경하는 표면은 별도의 권한이 필요하다. [Adobe 예제 소스](https://github.com/AdobeDocs/uxp-premiere-pro-samples/tree/eaa0bc29e5948a3406b11ad688f6d2837ed2f8c2/sample-panels/premiere-api/src)

After Effects의 추가 후보에는 Adobe AE UXP의 `ParametricMeshLayer`, `ThreeDModelLayer`, `ViewOptions`, 폰트 상태 및 선택 후보 조사가 있다. UXP가 없는 버전에서 가능한 항목은 ExtendScript 또는 AEGP를 별도로 검토하고, 명령·메뉴의 실행 결과는 프로젝트 상태에서 관찰해야 한다. [Adobe AE UXP 호스트 API](https://developer.adobe.com/after-effects/uxp/after-effects-api/)

## 외부 프로젝트의 실행 코드 비교

| 프로젝트 및 고정 소스 | 라이선스 | 확인한 코드와 테스트 | 적용 시 고려 사항 |
| --- | --- | --- | --- |
| [leancoderkavy/premiere-pro-mcp](https://github.com/leancoderkavy/premiere-pro-mcp/tree/7ebfd7f8e2b934d08ee34597ac662c6eea2f3a34) | MIT | `uxp-plugin/ripple-delete-workflows.cjs`는 GUID 및 예상 스냅샷을 다시 확인하고 다른 트랙의 충돌 검사와 편집 후 읽기를 수행한다. `uxp-plugin/slide-workflows.cjs`, 라이선스 호스트 결과 JSON Schema 및 `tests/licensed-host-sweep.test.ts`의 경로를 확인했다. | 편집하기 전·후 타임라인 불변식 및 결과 기록에 적합하다. 트랙 범위의 근거를 모든 연결 A/V 범위로 확대하려면 새 호스트 시험이 필요하다. |
| [zachshallbetter/adobe-mcp](https://github.com/zachshallbetter/adobe-mcp/tree/7e3bc56d4df55dcd55371e425730e7ee301f9093) | MIT | `packages/premiere/src/artcraft/filmcraft-adapter.js`는 프로젝트·시퀀스·임포트·클립·프레임 요청을 변환한다. `packages/aftereffects/src/artcraft/effectcraft-adapter.js` 및 `packages/premiere/tests/filmcraft-adapter.test.js`가 있다. Premiere 런타임 테스트는 `fake-premiere.js`를 주입한다. | 양방향 엔진 변환의 근거다. 모의 런타임 테스트는 결과물과 Adobe 네이티브 편집성의 검증에 별도 호스트 테스트가 필요하다. |
| [kai217/Adobe-after-effects-premiere-mcp](https://github.com/kai217/Adobe-after-effects-premiere-mcp) | 확인 불가 | `git clone`은 Repository not found, `gh api repos/kai217/Adobe-after-effects-premiere-mcp`는 HTTP 404를 반환했다. | 현재 권한에서 접근이 불가능하다. 삭제 또는 비공개 여부는 확인할 수 없다. |
| [aedev-tools/after-effects-mcp](https://github.com/aedev-tools/after-effects-mcp/tree/dd9a3852701c6069788c45877984f93d3a505187) | Apache-2.0 | `src/tools.js`의 MCP 입력 가드, 편집 준비 및 렌더 승인 분기를 확인했다. `test/server.test.js`에는 승인 없는 렌더 요청이 미리보기 상태에 머무르는 단언이 있다. | 드라이런과 승인 경계를 구조적으로 분리하는 패턴을 검토할 수 있다. |
| [kumoproductions/mcp-aftereffects](https://github.com/kumoproductions/mcp-aftereffects/tree/b7a8afc9483e54384ba9cf10c2c6f32f64968ab3) | MIT | `src/opschema.ts`, `src/operations/render.ts`, `src/operations/instance.ts`, `tests/mailbox-safety.test.ts`, `tests/e2e/timeout-recovery.test.ts`에 형식 계약, 인스턴스 선택, 큐 설정 및 경합 시나리오가 있다. | 다중 인스턴스와 메일박스 시험을 참고할 수 있다. `render.start`가 큐 전체를 다루는 기본 범위는 이 저장소가 요구하는 작업 격리에 적용할 수 없다. |
| [a-y-ibrahim/after-effects-mcp](https://github.com/a-y-ibrahim/after-effects-mcp/tree/e9ffbed9f675a3ac31a4295c83abfd1fb4a7b3f5) | MIT | `src/lib/bridge-core.ts`의 ID 생성, atomic write, 지수형 대기와 설치 탐색, `src/lib/audio-reactive.ts`의 실제 진폭→키프레임 변환을 확인했다. `tests/audio-reactive.test.ts`, `tests/bridge-roundtrip-test.cjs`를 확인했다. | 파형 기반 표현, 프리셋 및 브리지 증거에 적용 가능한 설계다. |
| [Brainferno/brainferno-mcp-bridge](https://github.com/Brainferno/brainferno-mcp-bridge/tree/a1c940e42d048ec584092310f17c5ae425d1eab0) | Apache-2.0 | `packages/server/src/drivers/ame-webservice.ts`의 루프백 탐색·XML 매니페스트·작업 상태 파싱 및 `packages/server/test/media-encoder.test.ts`의 MCP 메모리 전송 시험을 확인했다. CEP 및 Premiere UXP 패널 소스가 있다. | AME 네이티브 큐의 후보 대안이다. 사용자 소유 인코더 탐지와 프로세스 경계, 호스트별 기능 활성화는 실기기 검증이 필요하다. |
| [UXxArunjay/adobe-studio-mcp](https://github.com/UXxArunjay/adobe-studio-mcp/tree/fd2f76467acd86a969f0da6e3e6e07b4ac6e0718) | MIT | `src/transport/runner.ts`에서 앱별 직렬화와 시간 초과 감시, `src/transport/dialogs.ts`에서 Windows의 다이얼로그·OCR·일시적 진행창 분류를 확인했다. `scripts/test-dialogs.mjs`를 확인했다. | 자동화 중 멈춤과 정상 렌더 진행을 구분하는 패턴이다. 포커스, 대상 PID, 승인된 다이얼로그 ID 및 실제 선택 결과를 함께 검증해야 한다. |
| [Gulubba/Uniprae](https://github.com/Gulubba/Uniprae/tree/1a636ff9a04fb7ec191038157fa4ef125851887c) | 자체 배포 라이선스 확인 불가 | `extensions/{premiere_mcp_bridge,aftereffects_mcp_bridge}/uniprae-runtime.js`의 CEP `evalScript` 큐와 `extensions/premiere_mcp_bridge/jsx/timeline-cuts.jsx`를 확인했다. 추적되는 의존성 라이선스는 각 의존성만을 대상으로 한다. 자체 코드 전용 테스트 스위트는 확인하지 못했다. | 원본 차용 근거가 없다. 런타임의 임의 코드 평가 경계를 이 저장소의 MCP 도구에서 노출할 수 없다. |
| [energration/adobe-mcp-rs](https://github.com/energration/adobe-mcp-rs/tree/0c4561effba2f6070914f7d4dbd8cf226e863a99) | MIT | `crates/bridge-contract-tests/tests/protocol_contract.rs`에 지연 결과, 재연결, 여러 호스트 인스턴스, 부분 JSON 전송 시험이 있다. `crates/mcp-core/src/script_contract.rs` 및 호스트 레이어 구현을 확인했다. | 세대와 요청 상관관계 검증, 다중 호스트 배치 시 명시적 대상 선택의 사례다. |
| [antipaster/Adobe-Premiere-Pro-MCP](https://github.com/antipaster/Adobe-Premiere-Pro-MCP/tree/b4744cd9b457e859052d0f3b14fcb79d3a0fc00d) | MIT | `src/tools/timeline.ts` 및 `cep/jsx/timeline.jsx`의 razor, 속도·역재생, ripple·slide·slip 구현과 `test/smoke.test.mjs`를 확인했다. | 구버전 대안이다. 트랙 인덱스와 QE에 의존하는 경로는 객체 정체성과 타임라인 전후 검증이 필요하다. |
| [dcc-mcp/dcc-mcp-premiere](https://github.com/dcc-mcp/dcc-mcp-premiere/tree/b390aec91e48b587ce915027ff9ed145b4b96fa9) | MIT | 추가 후보로 조사했다. `src/dcc_mcp_premiere/operations.py`에서 호스트 프레임률·시퀀스·프로젝트 탐색, 저장 파일 변경 검사, 인코더 프리셋과 시퀀스 작업을 확인했다. `tests/test_media_frame_rate.py`와 `tests/test_operations.py`를 확인했다. | 지원 불가와 통신 오류 분리, 산출물 변경 확인에 참고할 수 있다. |

GitHub 검색은 `premiere mcp uxp`와 `after effects mcp extendscript`를 최근 업데이트순으로 조회했다. 이 조사로 발견된 대안은 독립적으로 구현하거나 라이선스와 고지를 검토한 뒤 채택할 수 있다. 외부 프로젝트에서 실행 코드를 복사하지 않았다.

## Crafting CLI 수집 결과

공식 Linux x86-64 릴리스의 캐시 기록에서 압축 파일 전체 SHA-256을 다시 계산해 동봉 `SHA256SUMS.txt`에 일치시켰다. 새 스크래치 디렉터리에 아카이브에서 CLI 엔트리만 추출한 뒤 `--version`과 읽기 전용 카탈로그를 실행했다. 일반 작업을 검증할 때는 신뢰된 출처에서 무결성이 확인된 바이너리의 절대 경로를 사용한다.

| 실제 바이너리 | 명령 | 전체 ID | 읽기 전용 세션에서 활성화 | 아카이브 SHA-256 |
| --- | --- | ---: | ---: | --- |
| [FilmCraft 0.21.1](https://github.com/storytold/filmcraft/releases/tag/v0.21.1) | `filmcraft-cli commands --json` | 748 | 275 | `899e882e0b09ecbb7f3903b3babc61e774fb9c517074e3f0c47afb1b91b9a172` |
| [EffectCraft 0.26.0](https://github.com/storytold/effectcraft/releases/tag/v0.26.0) | `effectcraft-cli exec --list --schemas --json` | 766 | 271 | `d176035efd5abb0a8b55e387504aa9cf71d00b4fbd562d20f68fadf6fec73757` |

두 카탈로그는 각 앱에서 ID 중복이 없었다. FilmCraft의 등록 코드와 프로젝트 잠금 테스트를 `apps/filmcraft-cli/src/main.rs`, `apps/filmcraft-cli/src/project_lock.rs`, `apps/filmcraft-cli/tests/it/workflows.rs`에서 확인했다. EffectCraft는 `apps/effectcraft-cli/src/main.rs`, `apps/effectcraft-cli/src/project_lock.rs`, `apps/effectcraft-cli/tests/it/cli.rs`에서 JSON 입력 스키마, 프로젝트 잠금 및 CLI 테스트를 확인했다. 두 Rust 워크스페이스는 `MIT OR Apache-2.0`으로 선언되어 있다. [FilmCraft CLI 소스](https://github.com/storytold/filmcraft/tree/0b5bcb0c69209a7e224a3752d76fe932ae82191e/apps/filmcraft-cli) · [EffectCraft CLI 소스](https://github.com/storytold/effectcraft/tree/4f9764be527c994bf0b3882f75f48facd6d0131d/apps/effectcraft-cli)

1,514개는 버전별 CLI 등록 현황이다. 각각 기능 카탈로그에서 발견됐지만 서로 다른 ID에 해당하는 실행 계약, 전제 조건 및 산출물 검증을 따로 확인해야 한다. `enabled`는 조사한 빈 세션의 상태다. 선택이나 파일이 필요한 명령도 포함되며, 별칭이나 UI 전용 항목을 정리하기 전에는 고유 구현 기능 수를 계산할 수 없다. [등록 ID 및 제품 스키마](crafting-advertised-capabilities.json)

### 실제 CLI에서 실행한 합성 미디어 검증

Linux에서 같은 무결성 확인된 CLI를 직접 호출했다. 재현 하네스는 네트워크 설치나 기존 프로젝트에 대한 변경 없이 임시 디렉터리에서 합성 소스와 산출물을 만들고, 종료 시 임시 파일을 정리한다. 로컬에서 무결성을 확인한 신뢰 CLI의 경로와 `libx264`·AAC를 지원하는 FFmpeg 및 FFprobe가 필요하다. [Crafting 스모크 테스트](../../tests/crafting_smoke.py)

```bash
python tests/crafting_smoke.py --filmcraft "$FILMCRAFT" --effectcraft "$EFFECTCRAFT"
```

조사 환경에서 성공한 명령은 다음과 같다.

```bash
.venv/bin/python tests/crafting_smoke.py \
  --filmcraft /workspace/scratch/adobe-gap/filmcraft-catalog-run/filmcraft-cli \
  --effectcraft /workspace/scratch/adobe-gap/effectcraft-catalog-run/effectcraft-cli \
  --scratch-root /workspace/scratch/adobe-gap
```

다음 명령으로 같은 작업을 단계별로 재현할 수 있다. `FILMCRAFT` 및 `EFFECTCRAFT`는 각각 설치된 신뢰 경로의 CLI를 가리키며, 작업 디렉터리는 비어 있는 테스트 디렉터리다.

```bash
ffmpeg -v error -y -f lavfi -i 'color=c=red:s=160x90:r=25:d=1' \
  -f lavfi -i 'sine=frequency=440:sample_rate=48000:duration=1' \
  -c:v libx264 -pix_fmt yuv420p -c:a aac synthetic.mp4
"$FILMCRAFT" --data-dir "$PWD/filmcraft-data" --save-as "$PWD/synthetic.fcproj" import "$PWD/synthetic.mp4"
"$FILMCRAFT" --data-dir "$PWD/filmcraft-data" --project "$PWD/synthetic.fcproj" inspect project
"$FILMCRAFT" --data-dir "$PWD/filmcraft-data" --project "$PWD/synthetic.fcproj" --save \
  exec file.newSequenceFromClip '{"items":[1]}'
"$FILMCRAFT" --data-dir "$PWD/filmcraft-data" --project "$PWD/synthetic.fcproj" inspect sequence
"$FILMCRAFT" --data-dir "$PWD/filmcraft-data" --project "$PWD/synthetic.fcproj" \
  export "$PWD/filmcraft-export.mp4" --format h264 --gpu-rendering off
ffprobe -v error -show_entries format=duration:stream=codec_name,codec_type,width,height,r_frame_rate,sample_rate \
  -of json filmcraft-export.mp4
ffmpeg -v error -xerror -i filmcraft-export.mp4 -f null -
"$EFFECTCRAFT" run comp.new '{"name":"Synthetic","width":160,"height":90,"frameRate":25,"duration":1}' \
  layer.newSolid '{"name":"Patch","width":160,"height":90,"color":[1,0,0]}' \
  --empty --save-as "$PWD/synthetic.ecproj" --json
"$EFFECTCRAFT" info --project "$PWD/synthetic.ecproj" --json
"$EFFECTCRAFT" render-frame --project "$PWD/synthetic.ecproj" --comp Synthetic --frame 12 \
  --out "$PWD/evidence.png" --json
ffprobe -v error -show_entries stream=width,height,codec_name -of json evidence.png
ffmpeg -v error -i evidence.png -vf 'crop=1:1:80:45,format=rgb24' -frames:v 1 -f rawvideo - | od -An -tu1
```

- FilmCraft는 가져온 소스 ID 1과 25프레임 시퀀스를 프로젝트 재열기 후 보고했다. 비디오와 오디오의 소스 ID는 1, 연결 그룹은 5였다. 출력은 160×90, 25/1 fps H.264 및 48,000 Hz AAC, 측정 지속시간 1.002초였으며 `ffmpeg -xerror`로 끝까지 디코딩했다. 관찰한 MP4의 SHA-256은 `14620780a652e5fe8ea060b0e38977f0c2f50118a8d78c9d973779c4ce297452`다.
- EffectCraft는 프로젝트 재열기에서 `Synthetic` 컴포지션 ID 1, 160×90 해상도, 25 fps, 1초와 `Patch` 솔리드 레이어 ID 4를 보고했다. 12번째 프레임은 160×90 PNG로 디코딩됐고 중앙 픽셀의 RGB는 255, 0, 0이었다. 관찰한 PNG의 SHA-256은 `69ca1fd3b707d59d4d47b1de5b897f102fb0501dc3be7bc41051bebfc7a0ace2`다.

이 실행은 외부 CLI의 합성 테스트다. 이 저장소의 실행 정책, Adobe 호스트, 복구 및 최종 작업 검수의 통합 증거는 별도로 수집해야 한다.

## 추가 탐색 및 호스트 증거 수집

1. Premiere UXP 브리지에서 다음 명령으로 버전, 브리지 카탈로그, 효과 및 전환을 수집한다. `<job>`은 설치된 테스트용 작업 경로다. Premiere에서 작업용 프로젝트를 열고 플러그인이 연결되어 있어야 한다.

   ```text
   python runtime/rpc_client.py hostInfo --secret-file <job>/runtime/bridge-secret.txt
   python runtime/rpc_client.py capabilities --secret-file <job>/runtime/bridge-secret.txt
   python runtime/rpc_client.py listVideoEffects --secret-file <job>/runtime/bridge-secret.txt
   python runtime/rpc_client.py listAudioEffects --secret-file <job>/runtime/bridge-secret.txt
   python runtime/rpc_client.py listVideoTransitions --secret-file <job>/runtime/bridge-secret.txt
   python runtime/rpc_client.py transcriptionLanguages --secret-file <job>/runtime/bridge-secret.txt
   ```

2. After Effects의 읽기 전용 작업 계획에서 호스트 능력과 프로젝트를 조사한다. 해당 버전의 `runtime/ae_rpc.py --help`에서 운영체제별 호스트 옵션을 확인한 뒤, 합성 프로젝트 전용 인스턴스에 접속한다. `app.effects`의 설치 효과 ID, `app.fonts`의 폰트, `app.project`의 아이템과 속성 트리, 작업 전용 Render Queue 항목의 `templates`는 각각 열거 대상이다. 새로운 수집 기능은 해당 API가 확인된 최소 버전에서 통합 시험을 거쳐야 한다. [AE Application](https://ae-scripting.docsforadobe.dev/general/application/) · [AE RenderQueueItem](https://ae-scripting.docsforadobe.dev/renderqueue/renderqueueitem/)
3. Windows UIA와 macOS AX로 세부 인벤토리를 수집할 때 `runtime/desktop_driver.py <read-only-plan.json> --out <evidence.json>`의 `dump_tree` 단일 스텝을 사용할 수 있다. 제목 정규식은 임시 작업의 정확한 창 하나를 선택해야 한다. 메뉴를 펼치거나 설정을 변경하는 조사에는 명시적 임시 창 소유권 확인과 전후 증거가 필요하다. 접근성 트리에 표현되지 않는 타임라인이나 그래프 편집기는 승인된 창의 스크린샷과 UI 자동화를 사용해 별도 재현한다.
4. CLI 카탈로그를 JSON으로 다시 수집하고 ID를 앱 이름과 버전으로 묶는다. FilmCraft의 `describe <id>`와 EffectCraft의 `exec --list --filter <id> --schemas --json`는 제품별 스키마·의존성을 조사하는 진입점이다. 각 도구가 현재 지원하는 제품별 작업을 합성 소스로 실행한 뒤 프로젝트 재열기, 프레임 또는 스트림 재측정을 통해 확인한다.
5. C++/AEGP 및 확장 도구는 Adobe가 배포한 SDK와 라이선스를 확보한 Windows 및 macOS 실행기에서 헤더 버전, 빌드 서명, 설치된 앱의 빌드와 플러그인 버전을 증거로 기록한다. Dynamic Link·AME·서드파티 효과는 앱과 효과 버전별로 실제 연결, 매개변수, 완료 이벤트, 산출물 디코딩을 확인한다.

Offline으로 재현한 것은 공식 자료 접근, 고정 외부 소스 및 테스트 파일의 검사, 두 실제 Crafting CLI의 버전과 카탈로그다. GitHub Actions의 `actions/checkout@v7`, `actions/setup-python@v7`, `actions/setup-node@v7` 태그는 각각 `3d3c42e5aac5ba805825da76410c181273ba90b1`, `6d4fd22b20465ccc0f7354476588e8df7c9ca0e0`, `8fccf151e3ba8038c300f83b40c8fd1e94f9c5ce`로 해석되었고, 공개 배포 인덱스에 Python 3.15.3 및 Node 26.15.0이 있었다. 최종 커밋에서의 CI 결과와 Adobe, Crafting 기능별 실행 검증은 별도 증거가 필요하다. [Python Actions 버전](https://github.com/actions/python-versions/blob/main/versions-manifest.json) · [Node 배포 인덱스](https://nodejs.org/dist/index.json)
