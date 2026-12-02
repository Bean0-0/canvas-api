import base64
import dataclasses
import hashlib
import io
import json
import secrets
import zipfile
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from canvas_api.app import create_app
from canvas_api.canvas import Canvas, SessionExpired
from canvas_api.extract import extract_text

from test_service import make_settings

PUBLIC = "http://localhost:8789"
REDIRECT = "https://chatgpt.com/connector_platform_oauth_redirect"
MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


@pytest.fixture
def public(tmp_path, monkeypatch):
    async def grades(self):
        return [{"course": "MATH 308", "score": 93.5, "grade": "A"}]

    async def todo(self, days, include_done):
        raise SessionExpired()

    monkeypatch.setattr(Canvas, "grades", grades)
    monkeypatch.setattr(Canvas, "todo", todo)
    settings = dataclasses.replace(make_settings(tmp_path), public_url=PUBLIC, public_port=8789)
    app = create_app(settings)
    with TestClient(app.state.public_app) as client:
        client.settings = settings
        yield client


def rpc(client, method, params=None, token=None, id=1):
    headers = dict(MCP_HEADERS)
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return client.post("/mcp", headers=headers,
                       json={"jsonrpc": "2.0", "id": id, "method": method, "params": params or {}})


def authorize(client, api_key="secret-key"):
    reg = client.post("/register", json={"redirect_uris": [REDIRECT], "client_name": "ChatGPT",
                                         "token_endpoint_auth_method": "none"})
    assert reg.status_code == 201, reg.text
    client_id = reg.json()["client_id"]
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    r = client.get("/authorize", params={
        "response_type": "code", "client_id": client_id, "redirect_uri": REDIRECT, "state": "st8",
        "code_challenge": challenge, "code_challenge_method": "S256"}, follow_redirects=False)
    assert r.status_code == 302, r.text
    consent = urlsplit(r.headers["location"])
    assert f"{consent.scheme}://{consent.netloc}" == PUBLIC and consent.path == "/consent"
    request_id = parse_qs(consent.query)["request"][0]

    page = client.get("/consent", params={"request": request_id})
    assert page.status_code == 200 and "ChatGPT" in page.text and "chatgpt.com" in page.text
    assert page.headers["x-frame-options"] == "DENY"

    r = client.post("/consent", data={"request": request_id, "api_key": api_key, "action": "allow"},
                    follow_redirects=False)
    return client_id, verifier, request_id, r


def test_metadata(public):
    prm = public.get("/.well-known/oauth-protected-resource/mcp").json()
    assert prm["resource"] == f"{PUBLIC}/mcp"
    assert prm["authorization_servers"] == [f"{PUBLIC}/"]
    meta = public.get("/.well-known/oauth-authorization-server").json()
    assert meta["registration_endpoint"] == f"{PUBLIC}/register"
    assert meta["code_challenge_methods_supported"] == ["S256"]


def test_mcp_requires_auth(public):
    r = rpc(public, "tools/list")
    assert r.status_code == 401
    assert "resource_metadata" in r.headers["www-authenticate"]
    assert rpc(public, "tools/list", token="nope").status_code == 401


def test_only_public_routes(public):
    for path in ("/api/v1/courses", "/browser/screenshot", "/todo", "/docs", "/openapi.json"):
        assert public.get(path, headers={"Authorization": "Bearer secret-key"}).status_code == 404


def test_oauth_flow_and_tools(public):
    client_id, verifier, request_id, r = authorize(public, api_key="wrong")
    assert r.status_code == 401 and "isn't valid" in r.text
    r = public.post("/consent", data={"request": request_id, "api_key": "secret-key", "action": "allow"},
                    follow_redirects=False)
    assert r.status_code == 302
    back = urlsplit(r.headers["location"])
    query = parse_qs(back.query)
    assert f"{back.scheme}://{back.netloc}{back.path}" == REDIRECT and query["state"] == ["st8"]
    code = query["code"][0]

    # the consent request is single-use
    assert public.post("/consent", data={"request": request_id, "api_key": "secret-key"}).status_code == 400

    token_req = {"grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT,
                 "client_id": client_id, "code_verifier": "x" * 50}
    assert public.post("/token", data=token_req).status_code == 400  # wrong PKCE verifier
    tokens = public.post("/token", data={**token_req, "code_verifier": verifier})
    assert tokens.status_code == 200, tokens.text
    tokens = tokens.json()
    assert public.post("/token", data={**token_req, "code_verifier": verifier}).status_code == 400  # reused
    access = tokens["access_token"]

    init = rpc(public, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                      "clientInfo": {"name": "test", "version": "1"}}, token=access)
    assert init.status_code == 200, init.text
    assert init.json()["result"]["serverInfo"]["name"] == "Canvas"

    tools = {t["name"]: t for t in rpc(public, "tools/list", token=access).json()["result"]["tools"]}
    assert {"get_todo", "list_courses", "read_file", "canvas_get", "submit_assignment",
            "comment_on_submission", "reply_to_discussion", "session_status"} <= set(tools)
    assert not any(n.startswith(("browser", "evaluate")) for n in tools)
    assert tools["get_grades"]["annotations"]["readOnlyHint"] is True
    assert tools["submit_assignment"]["annotations"]["readOnlyHint"] is False
    assert "confirm" in tools["submit_assignment"]["inputSchema"]["properties"]
    assert tools["get_todo"]["inputSchema"]["properties"]["days"]["maximum"] == 120

    result = rpc(public, "tools/call", {"name": "get_grades", "arguments": {}}, token=access).json()["result"]
    assert not result.get("isError")
    assert json.loads(result["content"][0]["text"]) == [{"course": "MATH 308", "score": 93.5, "grade": "A"}]

    result = rpc(public, "tools/call", {"name": "get_todo", "arguments": {}}, token=access).json()["result"]
    assert result["isError"] and "isn't signed in" in result["content"][0]["text"]

    result = rpc(public, "tools/call", {"name": "canvas_get", "arguments": {"path": "/login/../x"}},
                 token=access).json()["result"]
    assert result["isError"]

    # refresh tokens rotate
    refreshed = public.post("/token", data={"grant_type": "refresh_token", "client_id": client_id,
                                            "refresh_token": tokens["refresh_token"]})
    assert refreshed.status_code == 200, refreshed.text
    assert public.post("/token", data={"grant_type": "refresh_token", "client_id": client_id,
                                       "refresh_token": tokens["refresh_token"]}).status_code == 400
    new_access = refreshed.json()["access_token"]
    assert rpc(public, "tools/list", token=new_access).status_code == 200

    # tokens survive a restart (they live in oauth.json, hashed)
    stored = public.settings.oauth_path.read_text()
    assert new_access not in stored and refreshed.json()["refresh_token"] not in stored

    # removing the API key that approved the client revokes it
    public.settings.api_key_file.write_text("another-key\n")
    assert rpc(public, "tools/list", token=new_access).status_code == 401
    assert public.post("/token", data={"grant_type": "refresh_token", "client_id": client_id,
                                       "refresh_token": refreshed.json()["refresh_token"]}).status_code == 400


def test_api_key_works_as_bearer(public):
    assert rpc(public, "tools/list", token="secret-key").status_code == 200


def test_deny(public):
    client_id, verifier, request_id, _ = authorize(public, api_key="wrong")
    r = public.post("/consent", data={"request": request_id, "action": "deny"}, follow_redirects=False)
    assert r.status_code == 302 and "error=access_denied" in r.headers["location"]


def test_consent_rate_limit(public):
    _, _, request_id, _ = authorize(public, api_key="wrong")
    for _ in range(9):
        public.post("/consent", data={"request": request_id, "api_key": "wrong", "action": "allow"})
    r = public.post("/consent", data={"request": request_id, "api_key": "secret-key", "action": "allow"},
                    follow_redirects=False)
    assert r.status_code == 429


def _zip(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, text in files.items():
            zf.writestr(name, text)
    return buf.getvalue()


def test_extract_office():
    docx = _zip({"word/document.xml": '<w:document><w:body><w:p><w:r><w:t>Hello</w:t></w:r>'
                                      '<w:r><w:t xml:space="preserve"> world &amp; co</w:t></w:r></w:p>'
                                      '<w:p><w:r><w:t>Line 2</w:t></w:r></w:p></w:body></w:document>'})
    assert extract_text("a.docx", None, docx) == "Hello world & co\nLine 2"

    pptx = _zip({"ppt/slides/slide10.xml": "<p:sld><a:p><a:r><a:t>Ten</a:t></a:r></a:p></p:sld>",
                 "ppt/slides/slide2.xml": "<p:sld><a:p><a:r><a:t>Two</a:t></a:r></a:p></p:sld>"})
    assert extract_text("b.pptx", None, pptx) == "--- Slide 2 ---\nTwo\n\n--- Slide 10 ---\nTen"

    xlsx = _zip({"xl/workbook.xml": '<workbook><sheets><sheet name="Grades" sheetId="1"/></sheets></workbook>',
                 "xl/sharedStrings.xml": "<sst><si><t>Name</t></si><si><t>Score</t></si></sst>",
                 "xl/worksheets/sheet1.xml": '<worksheet><sheetData><row r="1"><c r="A1" t="s"><v>0</v></c>'
                                             '<c r="B1" t="s"><v>1</v></c></row><row r="2">'
                                             '<c r="A2" t="inlineStr"><is><t>Ann</t></is></c>'
                                             '<c r="B2"><v>91</v></c></row></sheetData></worksheet>'})
    assert extract_text("c.xlsx", None, xlsx) == "--- Grades ---\nName\tScore\nAnn\t91"

    assert extract_text("d.py", None, b"print(1)") == "print(1)"
    assert extract_text("e.png", "image/png", b"\x89PNG") is None


def test_route_by_port():
    from canvas_api.app import route_by_port

    seen = []

    def app(name):
        async def run(scope, receive, send):
            seen.append((name, scope["type"]))
        return run

    import asyncio
    router = route_by_port(app("main"), app("public"), 8789)
    asyncio.run(router({"type": "http", "server": ("127.0.0.1", 8789)}, None, None))
    asyncio.run(router({"type": "http", "server": ("0.0.0.0", 8787)}, None, None))
    asyncio.run(router({"type": "lifespan"}, None, None))
    assert seen == [("public", "http"), ("main", "http"), ("main", "lifespan")]
