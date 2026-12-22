# MCP 로컬 설정

런타임 가상 환경에 `python -m pip install -r runtime/requirements-mcp.txt`로 공식 MCP Python SDK를 설치한다. 서버는 단일 작업 디렉터리에 연결되며 승인된 Premiere 조회, 실행 보고 요약 및 레지스트리를 제공한다.

Use `find_capabilities` to search titles, IDs, application names and categories with a paged response. The default page is 20 entries (maximum 50). Read `editor://capabilities` for full contracts and limitations.

Codex의 `config.toml` 예시에서 두 경로를 실제 절대 경로로 바꾼다.

```toml
[mcp_servers.adobe-editor]
command = "/abs/editor/.venv/bin/python"
args = ["/abs/editor/runtime/mcp_server.py", "--job-root", "/abs/job"]
```

Streamable HTTP는 환경의 `AAE_MCP_TOKEN`에 무작위 토큰을 넣고 아래로 시작한다. 동일한 토큰을 클라이언트의 `Authorization: Bearer <token>` 헤더에 설정한다.

An optional Computer Use MCP can be exposed through `AAE_COMPUTER_USE_MCP` as JSON containing its `command`, optional `args`, `env`, and `cwd`. The editor MCP server then discovers its tools through `computer_use_list_tools` and invokes a named advertised tool through `computer_use_call`. This is independent of the standalone JSON command adapter configured by `AAE_COMPUTER_USE_COMMAND`. Neither surface is required for normal native Adobe or desktop-driver operation.

```sh
python runtime/mcp_server.py --job-root /abs/job --transport streamable-http --port 8877
```

루프백 주소는 `http://127.0.0.1:8877/mcp`다. 공식 Python SDK 클라이언트 테스트는 `python -m unittest discover -s tests -p test_mcp_server.py`로 실행한다. Codex 앱 연결, 원격 배포 및 네이티브 편집 실행에는 별도의 검증이 필요하다.
