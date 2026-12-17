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

- `TECHNICAL_DELIVERY_VERIFIED` 및 종료 코드 0은 기술 조건을 통과하고 이 계약에서 네이티브 프로젝트 또는 창작 검토 요구가 지정되지 않았음을 의미한다.
- `FAILED` 및 종료 코드 2는 측정한 필수 QC 기준에 실패했음을 의미한다.
- `BLOCKED` 및 종료 코드 2는 실행 증거가 불충분하거나 변경됐거나, 필수 측정을 완료하지 못했거나, 네이티브 편집 가능성 또는 창작 검토의 증거가 필요함을 의미한다. 기술 QC를 통과한 경우 영수증의 `technicalStatus`에 `PASS`를 남긴다.

네이티브 프로젝트 재열기와 창작 검토의 요구를 활성화하면 현재 구현에서 자동으로 승인하지 않는다. 시청각 창작 품질은 FFmpeg 기술 QC와 별도로 검증한다.

출처 확인에는 실행 중 생성되거나 내용이 변경된 산출물만 포함한다. 읽기 전용 관측에만 등장한 기존 출력은 납품 출처로 사용할 수 없다. 승인에 사용한 `PLAN_VERIFIED` 보고서는 저널에 저장된 전체 보고서 해시와 일치해야 한다.
