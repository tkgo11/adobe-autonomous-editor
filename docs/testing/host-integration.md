# Adobe 호스트 통합 검증

Cloud 실행은 Linux x86_64였다. Premiere Pro, After Effects, Media Encoder 및 Windows UIA/macOS Accessibility 실호스트 검증 상태는 `NOT_RUN`이다. WebSocket 서버 및 클라이언트 테스트와 네이티브 API 객체를 대체한 테스트는 오프라인 증거다.

실행 환경은 라이선스와 접근 권한이 있는 Windows 또는 macOS 사용자 세션이어야 한다. 작업에는 별도 빈 작업 디렉터리, 일회용 프로젝트 및 합성 미디어를 사용한다. 스크립팅 또는 플러그인 설치에는 해당 호스트의 정상 승인 절차를 따른다. 실행 후 애플리케이션 버전, 명령, 결과 JSON, 아티팩트와 검증에 사용한 커밋을 보존한다.

호스트별 명령과 지원되는 시나리오는 각 실행 도구의 문서를 따른다. 인코더, Dynamic Link, DPI, 한국어 입력 및 기본적인 렌더 실행 외 시나리오는 이 검증에서 별도의 증거를 요구한다.

- [Premiere 실행 명령과 계약](premiere-host.md)
- [After Effects 실행 명령과 계약](after-effects-host.md)

`disposable Adobe host tests` 워크플로는 `adobe-disposable` 라벨이 지정된 Windows 또는 macOS 전용 자체 호스팅 러너를 사용한다. 러너에 라이선스 및 위 문서의 도구를 구성한 뒤 필요한 Adobe 실행 파일, 출력 프리셋, 로컬 브리지 자격 증명 **파일 경로**를 저장소 변수로 지정한다. 워크플로는 생성된 증거를 러너의 `host-evidence` 디렉터리에 둔다.

## 기능 카탈로그 수집

`python runtime/discover_hosts.py`는 설치 파일과 읽을 수 있는 버전을 기록한다. 실제 호스트 기능을 조사하려면 실행 중인 Premiere 브리지에 `--premiere-secret-file JOB/runtime/bridge-secret.txt`를 전달하거나, 라이선스가 있는 After Effects 호스트에 `--probe-after-effects --offset 0 --limit 100`을 명시한다. After Effects 렌더 큐와 템플릿의 조사는 활성 상태의 저장된 프로젝트 파일을 `--ae-project-path`로 명시해야 한다. 컴퓨터의 실제 응답이 있어야 카탈로그가 채워지며, 해당 카탈로그의 개별 명령 편집 검증은 호스트 시나리오에서 수행한다.

Premiere가 `Transcript.querySupportedLanguages`를 제공하면 발견 결과에 `transcriptionLanguages`가 추가된다. `packAvailability`는 각 언어 코드의 언어 팩 가용 여부이며, 조회 API가 없으면 `null`이다. 구버전에서 언어 목록 API가 감지되지 않으면 이 항목은 호출하지 않는다. 카탈로그 수집은 전사를 실행하거나 팩을 설치하지 않는다.
