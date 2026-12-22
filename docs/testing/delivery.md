# 기술 납품 승인

`runtime/verify_delivery.py`는 실행 저널에서 검증한 렌더와 실제 납품 파일을 연결하고, 같은 파일을 FFmpeg와 FFprobe로 다시 확인한다. 실행기의 `PLAN_VERIFIED` 보고서, 작업 저널, 하나 이상의 납품물, 납품물별 QC 사양이 필요하다. 각 납품 영상은 계획 단계에서 내보낸 뒤 검증한 결과여야 한다. 해당 파일에 대한 `artifact` 검사를 계획 동작의 `verify`에 포함하면 실행기가 전체 SHA-256을 저널에 기록한다.

아래 예시를 작업 디렉터리의 `plans/delivery.json`에 저장한다. 경로는 작업 디렉터리 기준이다. 모든 입력 및 기록은 심볼릭 링크와 Windows 재분석 지점을 거치지 않는 작업 내 파일이어야 한다. 실행기 저널에 기록한 외부 소스도 작업 내부의 증거 사본으로 선언해야 한다.

```json
{
  "schemaVersion": 1,
  "executionReport": "logs/execution-report.json",
  "nativeProjectRequired": false,
  "creativeReviewRequired": false,
  "deliverables": [
    {
      "media": "renders/master.mp4",
      "qcSpec": "plans/master-qc.json",
      "captions": "renders/master.srt"
    }
  ]
}
```

`plans/master-qc.json`에는 필요한 해상도, 프레임 레이트, 지속 시간, 오디오 스트림, 음량 및 자막 조건 중 작업에 필요한 조건을 지정한다. 자막을 전달할 경우 `captions` 경로를 포함한다.

```bash
python runtime/verify_delivery.py plans/delivery.json --job-root /absolute/path/to/job
python -m unittest discover -s tests -p test_delivery_gate.py
```

각 실행은 `qc/delivery-*/receipt.json`과 실행별 QC 보고서를 보존한다. 영수증은 작업 계약, 실행 보고서, 실제 영상, QC 사양, 자막 및 QC 보고서의 전체 해시를 포함한다. 처리 도중 입력이나 검증된 산출물이 바뀌면 실행을 차단한다. 이전 보고서와 검증되지 않은 파일 경로만으로는 통과할 수 없다. 이 명령은 작업물의 원본 및 프로젝트 파일을 수정하지 않는다.

- `TECHNICAL_DELIVERY_VERIFIED` 및 종료 코드 0은 계약에서 요구한 기술 조건과 네이티브 프로젝트 검증을 통과했음을 의미한다.
- `FAILED` 및 종료 코드 2는 측정한 필수 QC 기준에 실패했음을 의미한다.
- `BLOCKED` 및 종료 코드 2는 실행 증거가 불충분하거나 변경됐거나, 필수 측정을 완료하지 못했거나, 네이티브 편집 가능성 또는 창작 검토의 증거가 필요함을 의미한다. 기술 QC를 통과한 경우 영수증의 `technicalStatus`에 `PASS`를 남긴다.

창작 검토를 요구하면 기술 QC와 별도로 승인이 필요하다.

출처 확인에는 실행 중 생성되거나 내용이 변경된 산출물만 포함한다. 읽기 전용 관측에만 등장한 기존 출력은 납품 출처로 사용할 수 없다. 승인에 사용한 `PLAN_VERIFIED` 보고서는 저널에 저장된 전체 보고서 해시와 일치해야 한다.

## Editable project delivery

Set `nativeProjectRequired` to `true` and list the expected checkpoints in `nativeProjects`. Add an `artifact` verification of each saved project to the action that produces it. Use JSON Pointer assertions to check the intended editable state. Add `sources` entries containing `path` and the original `sha256` for media packaged within the job. To verify link identities, assert the engine's reported paths or item IDs as well.

The gate checks the native project and rendered outputs independently. Preserve the native render action and its project input evidence in the execution plan when delivery also requires project-to-render provenance.

```json
{
  "path": "projects/composite.ecproj",
  "assertions": [
    { "path": "/activeComp/name", "op": "eq", "value": "Master" },
    { "path": "/activeComp/layers", "op": "count", "value": 3 }
  ]
}
```

- FilmCraft reopens the saved `.fcproj` in the CLI and exposes its inspection results under `/project` and `/sequence`.
- EffectCraft reopens the saved `.ecproj` through `info`. Assert layer or composition state under `/activeComp`.
- For After Effects, supply the top-level `executionPlan` path and the native project entry's `reopenOperation` idempotency key. The matching action must start with `closeProject` then `openProject`. Follow those with host inspections such as `inspectComp` and assert the returned `/actions` state. Include a durable `artifact` verification of the saved `.aep` in that same action.
- For Premiere, supply `executionPlan` and `reopenOperation` and immediately precede the journaled `openProject` action with a verified `closeProject` for the same GUID. Include a durable `artifact` verification of the `.prproj` in the reopen action. Use `projectState` as a verification action to record sequence state. Assert the reopened identity and the reported verification results.

## Decoded delivery measurements

The QC specification supports `frameCount`, `constantFrameGrid` with rational `fps`, `audioSamplesPerChannel`, and `continuousAudioClock`. The two clock checks expect a start timestamp of zero and compare decoded timestamps to the requested cadence or accumulated audio samples. Exact sample counts include padding presented by the decoder, which can matter for AAC. `minimumBitDepth` checks decoded pixel formats, and `alphaRequired` checks alpha channel presence in every decoded frame. Use image comparison against a reference when alpha values themselves are part of acceptance.

For Rec.2100 PQ encoding checks, specify `colorPrimaries: "bt2020"`, `colorTransfer: "smpte2084"`, `colorSpace: "bt2020nc"`, `minimumBitDepth: 10`, and `decodedColor: true` in the QC JSON. The extra scan checks those color attributes on decoded frames and records mismatches. Reference delivery separately checks full-raster agreement to the approved master and measures audio against that master. The color and depth checks alone establish output encoding conformance.

The Windows delivery regression reopened a real EffectCraft 0.27.0 `.ecproj`, inspected its persisted composition and solid layer, and verified that the gate blocked the same project under `adobe-only`. Run it with `python -m unittest discover -s tests -p test_delivery_gate.py -k effectcraft` with the official CLI available on `PATH`.

The decoded delivery checks also passed on the preserved [Adobe Dynamic Link PQ fixture](reference-reconstruction.md). The ProRes file contained 12 frames at 3840×2160 and 60 fps with zero frame-grid deviation, 12-bit decoded pixel format, zero BT.2020/PQ/BT.2020nc frame mismatches, and 9,600 PCM samples per channel at 48 kHz with zero clock deviation. The measured file SHA-256 was `576919c0f32c1c2a2364f74a7f2191f4881ec49e675f53e27aea68fa45a8eca9`.
