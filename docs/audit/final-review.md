# 출시 검증 상태

최종 SHA의 독립 리뷰 및 감사 결과와 검증 커맨드는 PR 및 검증 기록에서 확인한다. 호스트 매트릭스 및 전체 기능 발견이 끝나기 전에는 전체 준비 완료 기준을 통과할 수 없다.

## 기준 및 오프라인 실행

- 작업 기준은 `491d39d30d0a7fb6eacbb1df631a4dbe0af98a2a`다. 기존 `tests/selftest.py`는 기준과 변경 작업 트리에서 모두 `SELFTEST_OK`를 기록했다.
- `python -m unittest discover -s tests -p "test_*.py"`에서 집중 테스트 94개, `node --test tests/premiere_uxp.test.cjs`에서 계약 테스트 33개가 통과했다. JavaScript 테스트는 Adobe API 대역을 사용한다.
- 로컬 SDK의 stdio, Streamable HTTP, 토큰 인증, Origin 제한 및 프로젝트 범위를 검증했다. 실제 Codex MCP 클라이언트 연결은 검증하지 않았다.
- FilmCraft 0.21.1에서 프로젝트를 다시 열어 A/V 연결 및 25프레임을 확인하고 160×90 H.264와 48 kHz AAC MP4를 끝까지 디코딩했다. EffectCraft 0.26.0에서 저장한 합성 컴포지션을 다시 열고 12번째 프레임의 중앙 픽셀 RGB를 확인했다. 재현 명령과 해시는 [발견 기록](capability-discovery.md)에 있다.
- Linux에서 `python tests/premiere_host.py --run-disposable-host-tests`와 `python tests/host_ae.py --run --afterfx /unavailable/AfterFX --output-template Lossless --output-extension .mov`는 실제 호스트가 필요하다는 이유로 종료 코드 2를 반환했다. Windows/macOS의 명령과 전제 조건은 [호스트 통합](../testing/host-integration.md)에 있다.

## 독립 검토와 후속 조치

작업 트리에 대해 두 역할이 재개 시 산출물 손실을 재현했고 QC 감사도 지원되지 않는 조건의 누락을 재현했다. 산출물 해시 재검사, 지원 조건 검증과 화면 비율 측정, Premiere 대기열 만료 및 MCP 레거시 상태 구분으로 대응했다. 별도 보안 검토의 지적과 잔여 사항은 [보안 검토](security-review.md)에 있다. 조사 에이전트는 지정한 외부 저장소 11개 중 소스 접근이 가능한 10개와 추가 후보 1개를 검토했다. 나머지 지정 저장소는 접근 시 HTTP 404였다. 실제 Adobe 앱에서 메뉴와 플러그인을 열거하는 검증, 최종 SHA에 대한 독립 코드 리뷰 2건과 감사 2건의 전체 게이트는 열려 있다.

## 집계

소스 선언의 분모는 Premiere 57개 및 AE 55개다. 기준 수치는 52개와 51개다. 실제 Adobe 호스트 검증은 이 집합에서 0/112다. 두 Crafting CLI가 광고한 앱별 명령은 748개와 766개로, 등록 사실과 서로 다른 컨트롤의 구현 및 검증 결과는 구분한다. 오프라인 테스트 개수는 기능 커버리지 분모로 사용하지 않는다. 전체 Adobe 기능, 복구 및 교차 플랫폼 커버리지는 호스트 인벤토리와 작업별 시나리오가 확보되기 전에는 확정할 수 없다.
