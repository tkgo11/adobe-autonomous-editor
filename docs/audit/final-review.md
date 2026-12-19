# 출시 검증 상태

Windows 27.0.1의 실제 실행 및 최신 범위는 [Windows 검증 기록](windows-production-verification.md)을 참고한다. 아래는 이전 후보의 이력이다.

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

## 첫 후보의 검토와 수정

독립 아키텍처 리뷰, Adobe 리뷰, 보안 감사 및 신뢰성 감사가 첫 후보 커밋 `d0adde1f6ef174c73ad253f4ca3363430766372a`를 대상으로 실행됐다. 아키텍처와 신뢰성 검토에서 실제 미디어의 QC 통과 후 입력 변조 및 잘못된 보고서 대상 경로를 재현했다. Adobe 검토에서 독립 AE 실행의 프로젝트 소유권, 동명 속성, Premiere의 자동 저장 및 구버전 패널 판별 문제를 확인했다. 보안 검토에서 루프백 핸드셰이크 리디렉션, 자격 증명 및 캐시 경계를 보강할 항목을 찾았다. 수정과 재검토는 이 후보 이후 커밋에 기록한다.

후속 구현에서는 QC 입력·리뷰 산출물 무결성, 보고서의 작업 로그 경계, 회전 정보를 포함한 화면 비율, AE 프로젝트 소유권 및 동명 선택자, Premiere 정책과 버전 2 변경 작업, 패키지 보존과 공급망을 보강했다. Premiere의 전체 연결 A/V 편집은 아직 구현하지 않았다. 브리지는 충돌 또는 동기 편집 가능성이 확인된 단일 클립 시간 변경을 중단한다.

후보 커밋에서 실행한 커버리지 측정은 자식 프로세스 합산을 포함했다. 실제 분기 통과 수는 브로커 33/58, RPC 클라이언트 5/10, 실행 저널 14/20, 오퍼레이션 계약 116/180, 브리지 비밀 저장 7/12였다. MCP 자식 프로세스 수집 증거는 없으며 테스트 실행 결과를 별도로 사용한다. 분기 목표 90%는 이 측정에서 달성되지 않았다.

첫 후보 CI는 Linux 두 매트릭스가 통과했다. macOS와 Windows는 AE 경로 대역과 Premiere 임시 디렉터리 경로 차이 때문에 집중 테스트에서 실패했으며 후속 커밋에서 경로를 수정했다. [첫 후보 GitHub Actions](https://github.com/tkgo11/adobe-autonomous-editor/actions/runs/50116606357)


## 제작 및 납품 검증 추가

실행기는 FilmCraft CLI에서 프레임 범위의 A/V 연결을 유지하는 단일 카메라 컷을 생성하고 실제 프로젝트를 다시 열어 확인한다. 기술 납품 승인은 저널에 검증된 출력에 대해 QC를 다시 측정하고 작업 계약, 미디어, QC 보고서와 입력의 전체 해시를 기록한다. 창작 검토 또는 네이티브 프로젝트 요구가 남아 있으면 기술 QC 결과와 구분해 승인 상태를 차단한다. [FilmCraft 제작](../testing/filmcraft-production.md) · [기술 납품 승인](../testing/delivery.md)

After Effects 설치 효과, 글꼴, 권한이 확인된 렌더 큐 항목과 템플릿의 페이지 단위 조회를 추가했다. Linux에서는 설치가 없는 상태와 호스트 진입 차단을 검증했다. 확대된 선언 분모는 Premiere 57개 및 After Effects 58개다. 실제 Adobe 호스트 검증은 0/115다.

## 두 번째 독립 검토와 교차 플랫폼 수정

독립 아키텍처·Adobe 리뷰와 보안·신뢰성 감사의 두 번째 검토는 `a4e5eb6d3955adad9d45aabf224872a80f115c8a`를 실행했다. 실제 미디어로 재현한 기존 산출물의 납품 출처 오판, 완료되지 않은 계획의 보고서 오판, 관측 대상 로그 경로 충돌을 확인했다. 후속 수정은 변경 전후 산출물 해시, 저널의 전체 완료 보고서 기록, 관측 경로 보호 및 Premiere 출력의 경로별 사후 조건을 추가한다. 네이티브 전환은 생성된 트랙 항목과 시간 범위를 검증하며 효과 식별자와 서브프레임 리플 의미는 호스트에서 추가로 검증해야 한다.

`a4e5eb6`의 정확한 소스에서 실행한 오프라인 독립 감사의 Python 테스트 130개는 실제 FilmCraft 단일 카메라 실행을 포함해 통과했다. 해당 후보의 Windows와 macOS 집중 테스트도 통과했지만 기존 종합 selftest의 경로 고정 단언에서 실패했다. 후속 커밋에서 모의 홈 디렉터리와 AE 결과 경로를 실제 플랫폼 표현으로 정규화했다. [두 번째 후보 GitHub Actions](https://github.com/tkgo11/adobe-autonomous-editor/actions/runs/50175956848)

## 멀티컷 제작과 캡션·인코더 제어 추가

`runtime/produce_multicut.py`는 `schemas/edit_spec.schema.json` 컷리스트로 여러 소스 구간을 연결한 편집 가능한 FilmCraft 프로젝트를 만들고, 구간별 타임라인·소스 범위·비디오/오디오 링크와 중심 크로스 디졸브를 재개방 검사한 뒤 H.264/AAC 렌더를 QC로 다시 측정한다. Linux에서 공식 릴리스 SHA-256을 확인한 FilmCraft CLI 0.21.1과 EffectCraft CLI 0.26.0을 사용해 기존 합성 스모크 테스트와 단일 카메라 테스트를 실행했고, 멀티컷 통합 테스트에서는 2개 합성 소스의 3구간·60프레임·크로스 디졸브 2개 타임라인과 렌더 프레임 색 순서(빨강·파랑·빨강)까지 확인했다. [FilmCraft 제작](../testing/filmcraft-production.md)

Premiere UXP 브리지에는 27.0 공개 타입 선언에서 확인한 `listCaptionTracks`, `setCaptionTrackMute`, `renameCaptionTrack`, `encoderStatus`, `launchEncoder`, `startEncoderBatch` 오퍼레이션을 추가하고, 엄격한 계획 계약과 Node 대역 계약 테스트를 보강했다. 실제 Adobe 호스트 검증은 아직 0건이다. 갱신된 선언 분모는 Premiere 63개, After Effects 58개로 121개이며 그중 오프라인 계약 검증은 0/121, 호스트 검증도 0/121이다. 전체 오프라인 계약 검증 항목은 8개다. `tests/test_traceability.py`는 요구사항 진행표의 증거 경로와 역량 레지스트리 생성 결과, 선언·검증 수량, 스키마 문서의 일관성을 검사한다.
