# FilmCraft 단일 카메라 컷

`runtime/produce_single_camera.py`는 지정한 원본 구간을 편집 가능한 FilmCraft 프로젝트로 저장하고 H.264/AAC MP4로 내보내는 로컬 워크플로다. 초기화된 `crafting-first` 작업, 실제 FilmCraft CLI, FFmpeg, FFprobe 및 영상과 오디오가 각각 한 스트림인 로컬 MP4 또는 MOV가 필요하다. CLI는 기존 런타임의 신뢰된 실행 파일 검색 경로에서 확인한다.

```sh
python runtime/produce_single_camera.py \
  --job-root /abs/editor-job \
  --source /abs/camera.mp4 \
  --start-frame 5 \
  --end-frame 40
```

시작 프레임을 포함하고 끝 프레임은 제외한다. `--end-frame`을 생략하면 타임라인 끝까지 선택한다. 이 워크플로는 원본과 같은 해상도와 프레임 레이트를 사용한다. 회전 메타데이터나 아나모픽 비율이 있는 소스는 별도 프레이밍 작업이 필요하다.

새 `projects/filmcraft/single-camera-*` 디렉터리에 콘텐츠 해시를 확인한 소스 사본, `cut.fcproj`, `render.mp4`, 납품 사양, QC 보고서 및 `production-evidence.json`을 남긴다. 렌더 전에 프로젝트를 다시 열어 원본 ID, 비디오와 오디오의 링크, 프레임 경계 및 소스 시간 범위를 확인한다. 내보낼 때 오프라인 매체를 허용하지 않으며, 실제 결과의 디코딩, 코덱, 해상도, 프레임 레이트, 프레임 수, 길이와 오디오 샘플레이트를 확인한다. 검증 중 실패하면 기존 작업이나 원본을 덮어쓰지 않고 증거 디렉터리를 보존한다.

`TECHNICAL_DELIVERY_VERIFIED`는 위 계약의 검증 결과다. 창작 및 의미 검토는 `NOT_RUN`으로 기록하며 Adobe 네이티브 프로젝트, 편집본 배포, 자동 의사결정은 이 실행 범위에 포함되지 않는다. 다른 시스템으로 패키지를 옮긴 뒤 미디어 경로가 유지되는지에 대한 테스트도 남아 있다.

## 테스트

```sh
python -m unittest discover -s tests -p test_produce_single_camera.py
AAE_TEST_FILMCRAFT=1 python -m unittest discover -s tests -p test_produce_single_camera.py
```

두 번째 명령은 실제 FilmCraft CLI, FFmpeg, FFprobe가 PATH에 있어야 한다. Linux에서 FilmCraft CLI 0.21.1로 25 fps 합성 소스의 [5, 40) 프레임을 편집했다. 재개방한 프로젝트의 연결된 A/V 35프레임, H.264/AAC 렌더의 전체 디코딩, 납품 사양 준수 및 원본 해시 보존을 확인했다.

## FilmCraft 멀티컷 컷리스트

`runtime/produce_multicut.py`는 `schemas/edit_spec.schema.json` 형식의 컷리스트로 여러 소스의 서로 다른 구간을 한 시퀀스에 이어 붙이고, 선택적으로 모든 컷 경계에 중심 정렬 크로스 디졸브를 적용하는 로컬 워크플로다. 컷리스트의 소스 경로는 명세 파일 디렉터리를 기준으로 해석하며, 소스는 심볼릭 링크가 아닌 일반 `.mp4`/`.mov` 파일이어야 한다. 시작 프레임은 포함하고 끝 프레임은 제외한다.

```json
{
  "version": 1,
  "name": "two-source-reel",
  "sources": [{"path": "source-a.mp4"}, {"path": "source-b.mp4"}],
  "segments": [
    {"source": 0, "startFrame": 5, "endFrame": 25},
    {"source": 1, "startFrame": 10, "endFrame": 35},
    {"source": 0, "startFrame": 30, "endFrame": 45}
  ],
  "transition": {"type": "cross_dissolve", "frames": 8}
}
```

```sh
python runtime/produce_multicut.py --job-root /abs/editor-job --spec /abs/cut-list.json
```

소스는 각각 정확히 하나의 영상과 하나의 오디오 스트림을 가져야 하고, 모든 소스의 해상도·프레임 레이트·오디오 샘플레이트가 같아야 한다. 다른 포맷의 소스는 자동으로 변환하지 않고 거부한다. 컷리스트는 1–32개 소스와 1–256개 구간을 허용한다. 크로스 디졸브는 길이가 짝수인 프레임 수로 지정하며, 양쪽 인접 구간의 길이를 넘을 수 없다. 각 소스의 실제 프레임 수는 FilmCraft의 `probe`와 FFprobe 결과를 대조해 확인하므로 소스 범위를 벗어난 구간은 편집 전에 실패한다.

새 `projects/filmcraft/multicut-*` 디렉터리에 해시를 확인한 소스 사본, `cut.fcproj`, `render.mp4`, `delivery-spec.json`, `qc.json`, `edit-spec.json` 및 `production-evidence.json`을 남긴다. 편집 중에는 구간을 하나 붙일 때마다 프로젝트를 다시 열어 검사하고, 최종 타임라인에서 각 구간의 아이템, 타임라인 위치, 소스 인·아웃 범위, 비디오·오디오 링크, 전환의 `from`·`to`·기간·중심 정렬 위치를 확인한다. 렌더 후에는 오프라인 매체가 없고 프레임 수가 맞는지, 실제 결과의 전체 디코딩과 납품 사양 준수 여부를 QC로 다시 측정한다. 원본 소스, 사본, FilmCraft 실행 파일의 해시가 편집 중 변하지 않았는지도 검증한다.

`TECHNICAL_DELIVERY_VERIFIED`는 위 기술 검증 결과다. 창작·의미 검토는 `NOT_RUN`, Adobe 네이티브 프로젝트는 `NOT_PRODUCED`로 기록한다. 트랜지션은 현재 비디오의 크로스 디졸브만 지원하며 오디오 크로스페이드, 속도 변경, 색보정, 자막 합성은 후속 워크플로다.

### 테스트

```sh
python -m unittest discover -s tests -p test_produce_multicut.py
AAE_TEST_FILMCRAFT=1 python -m unittest discover -s tests -p test_produce_multicut.py
```

두 번째 명령은 실제 FilmCraft CLI, FFmpeg, FFprobe가 PATH에 있어야 한다. Linux에서 FilmCraft CLI 0.21.1로 160×90·25 fps 합성 소스 두 개(빨강 440 Hz, 파랑 880 Hz)의 [5, 25), [10, 35), [30, 45) 구간을 8프레임 크로스 디졸브 두 개와 함께 편집했다. 재개방한 60프레임 타임라인의 구간·링크·전환, H.264/AAC 렌더의 전체 디코딩과 프레임 수, QC 통과, 원본 해시 보존을 확인했고, 렌더의 5·30·50번째 프레임 중앙 픽셀이 각각 빨강·파랑·빨강임을 측정해 컷 순서가 실제 산출물에 반영됐음을 확인했다. 소스 범위를 벗어난 구간과 혼합 해상도 소스도 거부됐다.
