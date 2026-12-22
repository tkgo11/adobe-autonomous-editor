# After Effects 호스트 통합 테스트

상태는 `NOT_RUN`이다. 현재 Linux 작업 환경에는 라이선스가 적용된 After Effects 호스트가 없다. Node 회귀 테스트에서는 생성된 JSX를 제한된 호스트 객체로 실행한다. 실제 Adobe API 동작과 렌더 결과는 아래 호스트 테스트에서 확인한다.

## 실행 조건

- After Effects 22.0 이상을 시작하고 전용 작업 세션에서 비어 있고 저장되지 않은 깨끗한 프로젝트를 활성화한다. 기존 프로젝트, 수정된 프로젝트, 상태를 읽을 수 없는 프로젝트가 열려 있으면 테스트가 중단된다.
- After Effects 환경 설정에서 스크립트의 파일 쓰기 및 네트워크 접근을 허용한다. macOS에서는 테스트를 호출하는 프로그램이 After Effects를 제어할 수 있도록 Automation 접근을 허용한다.
- Python 3.11 이상, FFmpeg 및 FFprobe를 준비한다. 지정한 출력 모듈 템플릿은 해당 호스트에서 읽을 수 있고 명시한 확장자로 단일 동영상 파일을 만들어야 한다.

Windows PowerShell에서 실행한다.

```powershell
# Optional on Windows. Each call starts an isolated console host.
$env:AAE_AFTERFX_DISPATCH = "headless"
python tests/host_ae.py --run --afterfx "C:\Program Files\Adobe\Adobe After Effects 2025\Support Files\AfterFX.exe" --output-template "Lossless" --output-extension .avi
```

macOS에서 실행한다.

```bash
python3 tests/host_ae.py --run --afterfx "/Applications/Adobe After Effects 2025/Adobe After Effects 2025.app/Contents/MacOS/After Effects" --output-template "Lossless" --output-extension .mov
```

설치 경로 및 템플릿 이름과 확장자는 실제 호스트 설정에 맞춘다. `--work-parent`로 격리 작업 디렉터리를 생성할 위치를 지정할 수 있다. 프로세스는 작업 디렉터리의 위치와 결과를 JSON으로 출력한다.

테스트는 합성 PNG를 가져오고, 네이티브 프로젝트와 컴포지션을 만들고, 한국어 텍스트, 도형, 마스크, 효과, 키프레임 및 표현식을 확인한다. 렌더 큐 완료 상태와 출력 파일을 확인하고, 저장과 재열기를 실행해 컴포지션 및 속성 스냅샷을 비교한다. FFprobe로 해상도, 프레임 레이트와 길이를 검증하고 FFmpeg로 비디오 스트림 전체를 디코딩한다. 결과 JSON, JSX, 입력 PNG, AEP, 출력 영상 및 SHA-256을 증거 디렉터리에 보관한다.

```bash
python -m unittest discover -s tests -p 'test_ae_rpc.py'
python tests/host_ae.py --help
```

## 실행 경계

- Windows는 Adobe의 `-r` 옵션을 사용한다. macOS는 앱 번들을 지정한 AppleScript `DoScriptFile` 이벤트를 사용한다. macOS Apple Events 경로는 해당 호스트의 스크립트 사전과 Automation 권한에 따른다.
- 자동 프로젝트 교체는 빈 상태에서 진행한다. 보호 조건으로 읽는 `Project.dirty`는 After Effects 17.5에서 발견된 비공개 속성이다. 값이 없으면 프로젝트 전환이나 종료를 거부한다. 저장 및 재열기 사이의 프로젝트 상태는 호스트 스냅샷으로 확인한다.
- 실행기는 같은 실행에서 생성한 큐 항목과 명시적으로 지정한 새 단일 파일 출력만 승인한다. 다른 활성 큐 항목이 있으면 렌더를 차단한다. 이미지 시퀀스, 별도 호출에서 생성된 큐 항목의 재사용, Adobe Media Encoder, 렌더 취소는 이 경로의 검증 범위 밖에 있다.
- 실행 ID가 일치하는 완전한 결과 파일만 수락한다. 기존 결과 경로는 보존한다. 타임아웃 또는 일부 변경 가능성이 있는 실패에서는 `UNKNOWN_OUTCOME`을 기록하고 자동 재시도를 피한다. 기존 체크포인트와 현재 호스트 상태를 검사해 결과를 대조한다.
- 임의 메뉴 실행은 로컬에서 검토한 계획과 CLI의 `--authorize-menu-command` 플래그에 한한다. 작업은 사전에 존재하지 않던 활성 항목 ID를 실행 후 확인한다. 관리 작업 경로는 계획 자체의 승인 필드만으로 메뉴 실행을 허용하지 않는다.

[Adobe 스크립팅 개요](https://helpx.adobe.com/after-effects/using/scripts.html) · [ExtendScript 실행 경로](https://ae-scripting.docsforadobe.dev/introduction/overview/#running-scripts-from-the-command-line-a-batch-file-or-an-applescript-script) · [Project.dirty](https://ae-scripting.docsforadobe.dev/general/project/#projectdirty) · [Layer.id](https://ae-scripting.docsforadobe.dev/layer/layer/#layerid)

독립 실행에서 열려 있던 프로젝트를 변경하려면 계획에 정확한 `expectedProjectPath` 또는 승인된 `jobRoot`를 지정한다. 같은 호출에서 새로 생성하거나 연 프로젝트도 변경할 수 있다. 이미 열려 있는 프로젝트에 대한 `openProject` 확인은 그 프로젝트의 변경 권한을 추가하지 않는다. 효과, 마스크 및 속성 이름이 중복되면 호스트에서 읽은 인덱스를 명시하고 가능한 경우 예상 이름도 함께 전달한다.

## 그린스크린 합성

빈 AE 세션에서 초기화된 작업 경로와 두 개의 SDR 소스를 지정한다. 두 소스의 해상도와 프레임 레이트는 같아야 하며 배경은 전체 전경 구간을 덮어야 한다. 두 출력 템플릿은 확장자에 맞는 단일 파일을 생성해야 한다. 매트용 템플릿은 RGB와 알파를 포함해야 한다.

```powershell
python runtime/composite_green_screen.py foreground.mov background.mov --job-root job --matte-output-template "High Quality with Alpha" --output-template "High Quality" --extension .mov
```

실행 결과와 편집 가능한 AEP는 작업 경로의 `projects/green-screen-*`에 저장된다. 원본 전경 오디오가 있으면 별도의 레이어로 유지한다. 렌더에서 샘플링한 매트와 전경 및 배경의 내부 영역을 검사한다. 머리카락 등의 경계와 조명 일치는 별도의 영상 검토가 필요하다.

고정 카메라로 전경과 동일하게 촬영한 클린 플레이트 영상이 있으면 `--clean-plate clean.mov`를 사용한다. 최대 240프레임에서 단일 피사체의 윤곽을 프레임별로 추출해 편집 가능한 AE 마스크 경로를 만든다. 다른 피사체가 겹치거나 피사체가 화면 밖으로 나가면 실행을 중단한다.

## Motion tracks and existing-project render

Install `runtime/requirements-tracking.txt` for the OpenCV analyzer. The ROI is in source pixels on the first frame of the window. Use `similarity` for a textured 2D target, `planar` for a flat surface, and `camera --intrinsics FX FY CX CY` for a calibrated, undistorted rigid scene. The camera solution is relative to its bootstrap baseline. Editable camera export requires equal focal lengths in pixels and a centered principal point.

```powershell
python runtime/track_motion.py plate.mov --mode planar --roi 42 38 222 161 --count 16 --out track.json --overlay insert.png --ae-plan actions.json --ae-project track.aep --execute-ae
python runtime/calibrate_lens.py checkerboard.mov --inner-corners 9 6 --square-mm 25 --frame-count 96 --sample-step 3 --out lens.json
python runtime/aerender_project.py track.aep --comp "Measured motion" --output-template "Lossless" --extension .avi --output-directory renders --frames 16 --fps 24 --raster 320 240
```

Without `--execute-ae`, the tracking command only compiles the requested plan. Native execution checks the editable properties after reopening. Unobserved spans split the output layers and return a partial result. Lens calibration is valid for the recorded focus, zoom, raster and stabilization settings and requires a filmed board with varied poses and coverage. The existing-project renderer uses Adobe's `aerender`, checks the exact requested artifact and independently decodes it.
