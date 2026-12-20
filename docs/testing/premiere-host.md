# Premiere Pro 호스트 통합 검증

Windows Premiere 27.0.1에서 실행한 호스트 시나리오는 통과했습니다. 최신 증거와 제한 사항은 `docs/audit/windows-production-verification.md`에 기록되어 있습니다. Linux에서 아래 명령을 실행하면 종료 코드 2와 함께 Premiere 호스트가 없다는 메시지를 반환합니다. JavaScript 계약 테스트는 Adobe 외부에서 브리지 코드를 실행하므로 실제 편집 결과는 호스트 테스트에서 확인해야 합니다.

```bash
python tests/premiere_host.py --run-disposable-host-tests
node --test tests/premiere_uxp.test.cjs
```

## Windows 또는 macOS 실행

1. 별도의 테스트 세션에서 라이선스가 활성화된 Premiere Pro 25.6 이상을 실행하고 이 커밋의 UXP 패널을 로드합니다.
2. 저장되지 않은 작업을 먼저 저장합니다. 테스트 세션에서 검증하는 동안 사용자가 Premiere UI를 조작하면 상태 비교가 실패하거나 프로젝트 닫기 확인 창이 표시될 수 있습니다.
3. 브리지가 연결된 로컬 브로커를 준비하고 해당 작업의 시크릿 파일 경로를 확인합니다. Python 런타임 의존성과 FFmpeg, FFprobe가 필요합니다. FFmpeg에는 libx264 인코더가 있어야 합니다.
4. 아래 명령에 기존 출력 디렉터리와 시크릿 파일 경로를 전달합니다. 영상 렌더까지 검증하려면 H.264 영상과 AAC 오디오를 포함하는 로컬 `.epr`을 함께 지정합니다.

```text
python tests/premiere_host.py --run-disposable-host-tests --output-root <existing-directory> --secret-file <job-runtime-bridge-secret.txt> --video-preset <h264-aac.epr>
```

After installing the CCX, use **Window → UXP Plugins → Autonomous Editor Bridge** to create the panel. Verify its visible status reports an authenticated Premiere build before calling the broker. The bridge sends its protocol hello immediately after the WebSocket opens. Query `capabilities` separately after authentication. This avoids blocking the handshake on optional cross-application discovery. Premiere 27.0.1 denied the tested loopback domain lists with `Manifest entry not found`, while Adobe's documented `domains: "all"` permission connected. The installed bridge therefore requests that broader permission. Its connection code validates the endpoint as `ws://127.0.0.1:8765` or `ws://localhost:8765`. Reinstall and restart Premiere after changing the manifest.

특정 비디오 효과를 검증하려면 검색한 ID를 `--video-effect <match-name>`으로 전달합니다. 실행기는 새로운 `premiere-host-*` 디렉터리에 합성 소스, 두 개의 편집 가능한 프로젝트, PNG 프레임 및 결과 보고서를 작성합니다. 렌더가 요청되면 MP4도 작성합니다. 프로젝트 GUID와 디스크 경로로 작업 대상을 확인하고 테스트가 생성한 프로젝트만 저장하거나 닫습니다. 문제 발생 시 동작을 재시도하지 않고 당시까지의 결과를 `evidence.json`에 기록합니다.

## 검증 범위와 남은 작업

- 실행기는 미디어 가져오기, A/V 삽입 결과의 시간 및 소스 일치, 한국어 이름 변경, 마커, 시퀀스 복제, PNG 디코딩, 프로젝트 저장 및 재열기 후 타임라인을 확인합니다. 지정한 프리셋으로 내보내는 경우 영상 및 오디오 스트림, 영상 길이와 전체 디코딩을 검사합니다.
- A/V 클립 위치 비교는 링크 식별자를 검증하지 않습니다. 링크 유지, 분할, 트림, 이동, 삭제, 리플 편집, 키프레임, AME 완료 및 취소, 실제 플러그인의 파라미터 범위, Windows·macOS 버전 매트릭스는 아직 호스트에서 확인하지 못했습니다.
- Premiere UXP 단독으로 파일을 읽는 데 필요한 광범위한 파일 권한은 요청하지 않습니다. 내보내기 응답의 `artifactVerification: "required"`는 파일 검증이 남았음을 나타냅니다. 호스트 실행기는 같은 장비에서 파일과 내용 검증을 수행합니다.
- 기존 프로젝트를 변경하는 작업에는 `projectState`에서 확인한 `projectGuid`를 전달합니다. 시퀀스를 변경하거나 내보내는 작업에는 `sequenceGuid`도 지정합니다. 클립 편집에는 `listTimeline`의 `itemSelector`를 사용합니다. 이 선택자는 트랙 ID, 소스 ID, 타임라인 시작 틱을 묶으며, 같은 위치에 후보가 여러 개면 거부합니다. 시간 이동이나 트림 후에는 타임라인을 다시 조회합니다.
- `editTrackItems` accepts an `items` array of explicit audio/video selectors with `endTicks` from native readback. Supply either `moveBySeconds` or nonnegative `trimStartBySeconds`/`trimEndBySeconds`. Include each intended same-source A/V member. Native Windows evidence covers paired moves, inward trims and project reopen. Link-group membership discovery remains pending. `insertProjectItem` accepts one of `timeSeconds` or `timeTicks`. Exact tick input preserves the requested representation, while native insertion may still align the inserted clips to a different position. A failed postcondition requires timeline reconciliation before retry.
- 기존의 활성 프로젝트, 활성 시퀀스, 인덱스 방식으로 직접 호출하려면 각각 `useActiveProject: true`, `useActiveSequence: true`, `useItemIndex: true`를 명시합니다. 프로젝트 닫기에는 프로젝트 GUID와 예상 경로가 모두 필요합니다.
- 전사 언어 코드는 Adobe의 `language` 옵션에 전달합니다. Adobe의 자동 언어 감지 환경설정이 켜져 있으면 해당 설정이 요청 언어보다 우선하므로 브리지 결과의 `requestedLanguage`는 결과 언어에 대한 증거가 아닙니다. 호스트에서 다운로드한 언어 팩이 있어야 합니다.

Adobe API 계약은 공식 문서 리비전 `a377cbc1933d1fc4cdea10cc301ce86f6253d779`, 공식 샘플 리비전 `eaa0bc29e5948a3406b11ad688f6d2837ed2f8c2`, npm의 `@adobe/premierepro@27.0.0` 선언을 대조했습니다. 이 리비전은 API 서명 및 버전 조건의 근거입니다. [Premiere UXP API](https://developer.adobe.com/premiere-pro/uxp/) · [Adobe 공식 샘플](https://github.com/AdobeDocs/uxp-premiere-pro-samples) · [Premiere API 타입 선언](https://www.npmjs.com/package/@adobe/premierepro/v/27.0.0)
