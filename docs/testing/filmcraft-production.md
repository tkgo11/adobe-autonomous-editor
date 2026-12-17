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
