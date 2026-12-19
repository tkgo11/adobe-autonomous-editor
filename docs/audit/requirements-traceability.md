# 요구사항 추적

요청의 식별자가 지정된 요구사항은 `implementation-progress.json`에 기록한다. 하위 기능은 `capability-registry.json`, 발견 기록 및 연결된 호스트 테스트에서 확인한다. 그룹이 부분 구현된 경우 해당 그룹의 완료 상태는 `NOT_IMPLEMENTED`를 유지하고 `evidence`에 부분 산출물을 기록한다.

검증 범위에는 실제 Adobe 호스트가 필요하다. 네이티브 GUI, 플러그인별 파라미터, 렌더 결과의 편집 가능성, 외부 라이선스 기능의 전체 분모는 이 환경에서 정할 수 없다.
