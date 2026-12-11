import asyncio
import http.client
import urllib.error
import urllib.request
from types import SimpleNamespace

import pytest

from smartreader.config.toml import TOMLConfig, _DEFAULTS
from smartreader.link_summary import (
    DEFAULT_MODEL,
    LinkFetchError,
    bare_http_url,
    configured_model,
    fetch_page,
    summarize_url,
)
from smartreader.secrets import Secrets
from smartreader.state.app_state import AppState
from smartreader.state.sqlite import SQLiteState
from smartreader.types.content import Content
from smartreader.types.params import ConfigParams, SecretsParams
from smartreader.ui.commands import ShowConfigCommand
from smartreader.ui.telegram import TelegramUI
from smartreader.ui.telegram import common
from smartreader.ui.telegram.commands.show_config import TelegramShowConfigCommand
from smartreader.ui.telegram.state import TelegramSharedUIState
from smartreader.ui.telegram.utils import format_link_summary_message


class KeySecrets(Secrets):
    def initialize(self, params: SecretsParams, callback) -> None:
        callback(True, "")

    def read_value(self, key: str, callback) -> None:
        callback(True, "", "test-key")


def _load(path) -> TOMLConfig:
    config = TOMLConfig(path=path)
    result: list = []
    config.load(ConfigParams(), lambda *a: result.extend(a))
    assert result[0], result[1]
    return config


def test_bare_http_url_accepts_only_a_single_link() -> None:
    assert bare_http_url("  https://example.com/a?x=1  ") == "https://example.com/a?x=1"
    assert bare_http_url("http://example.com") == "http://example.com"
    assert bare_http_url("see https://example.com") is None
    assert bare_http_url("/config") is None
    assert bare_http_url("ftp://example.com/a") is None
    assert bare_http_url("https://") is None


def test_missing_model_uses_default(tmp_path) -> None:
    path = tmp_path / "config.toml"
    path.write_text("[common]\ninitial_days_scan_interval = 1\n", encoding="utf-8")
    assert configured_model(_load(path)) == DEFAULT_MODEL
    assert _DEFAULTS["link_summary"]["model"] == DEFAULT_MODEL


def test_configured_model_reads_link_summary_section(tmp_path) -> None:
    config = _load(tmp_path / "config.toml")
    result: list = []
    config.write_value("link_summary", {"model": "gpt-test-model"}, lambda *a: result.extend(a))
    assert result[0], result[1]
    assert configured_model(config) == "gpt-test-model"


def test_fetch_page_extracts_article_text(monkeypatch) -> None:
    html = b"""<html><head><title>Hello &amp; Co</title><style>x{}</style></head>
    <body><script>secret()</script><nav>Menu</nav><p>The actual story.</p></body></html>"""
    headers = http.client.HTTPMessage()
    headers["Content-Type"] = "text/html; charset=utf-8"

    class Resp:
        def read(self, n: int = -1) -> bytes:
            return html if n < 0 else html[:n]

        def geturl(self) -> str:
            return "https://example.com/a"

        def __enter__(self):
            return self

        def __exit__(self, *args) -> bool:
            return False

    seen: dict = {}

    def urlopen(req: urllib.request.Request, timeout: int = 0):
        seen["url"] = req.full_url
        seen["timeout"] = timeout
        resp = Resp()
        resp.headers = headers  # type: ignore[attr-defined]
        return resp

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    content = fetch_page("https://example.com/a")
    assert seen == {"url": "https://example.com/a", "timeout": 20}
    assert content.title == "Hello & Co"
    assert content.body == "The actual story."
    assert content.url == "https://example.com/a"


def test_fetch_page_refuses_non_http(monkeypatch) -> None:
    def urlopen(*_a, **_k):
        raise AssertionError("should not fetch")

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    with pytest.raises(LinkFetchError, match="non-http"):
        fetch_page("file:///etc/passwd")


def test_fetch_page_reports_http_error(monkeypatch) -> None:
    def urlopen(*_a, **_k):
        raise urllib.error.HTTPError(
            "https://example.com/missing", 404, "missing", http.client.HTTPMessage(), None,
        )

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    with pytest.raises(LinkFetchError, match="HTTP 404"):
        fetch_page("https://example.com/missing")


def test_summarize_url_uses_configured_model(tmp_path, monkeypatch) -> None:
    config = _load(tmp_path / "config.toml")
    config.write_value("link_summary", {"model": "gpt-test-model"}, lambda *_a: None)
    seen: dict = {}

    class Completions:
        def create(self, model: str, messages: list) -> object:
            seen["model"] = model
            seen["user"] = messages[-1]["content"]
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="Done."))])

    class Client:
        def __init__(self, api_key: str) -> None:
            assert api_key == "test-key"
            self.chat = SimpleNamespace(completions=Completions())

    monkeypatch.setattr("smartreader.summarize.openai.openai.OpenAI", Client)
    monkeypatch.setattr(
        "smartreader.link_summary.fetch_page",
        lambda url: Content(
            id=url, title="Hello", body="Article body", source_id="link",
            source_type="link", published_ts=0.0, url=url,
        ),
    )
    result: list = []
    summarize_url(
        "https://example.com/a",
        KeySecrets(),
        configured_model(config),
        lambda *a: result.append(a),
    )
    assert seen["model"] == "gpt-test-model"
    assert "Article body" in seen["user"]
    assert result[0][0] is True
    assert result[0][2].summary == "Done."


def test_queue_shared_link_only_when_idle(monkeypatch) -> None:
    monkeypatch.setattr(common, "save_last_chat", lambda _sender_id: None)
    s = TelegramSharedUIState()
    s.controller_usernames = ["me"]
    me = SimpleNamespace(username="me")
    other = SimpleNamespace(username="other")

    assert common.queue_shared_link(s, me, 5, "https://example.com/a")
    assert s.trigger_queue.get_nowait() == {
        "sender_id": 5, "mode": "link", "url": "https://example.com/a",
    }
    assert not common.queue_shared_link(s, other, 5, "https://example.com/a")
    assert not common.queue_shared_link(s, me, 5, "look https://example.com/a")
    s.mode_state = "add"
    assert not common.queue_shared_link(s, me, 5, "https://example.com/a")
    assert s.trigger_queue.empty()


def test_ui_sends_summary_with_configured_model(tmp_path, monkeypatch) -> None:
    config = _load(tmp_path / "config.toml")
    config.write_value("link_summary", {"model": "gpt-test-model"}, lambda *_a: None)
    state = SQLiteState(tmp_path / "s.sqlite")
    state.load(ConfigParams(), lambda *_a: None)
    app = AppState(state, config=config)
    app.secrets = KeySecrets()
    sent: list[tuple[str, str | None]] = []
    seen: dict = {}

    def fake_send(_s, _id, text, parse_mode=None):
        sent.append((text, parse_mode))

        async def _done() -> None:
            return None

        return _done()

    def fake_summarize(url, secrets, model, callback) -> None:
        seen["model"] = model
        callback(True, "", Content(
            id=url, title="Hello & Co", body="body", source_id="link",
            source_type="link", published_ts=0.0, summary="A <short> summary.", url=url,
        ))

    monkeypatch.setattr("smartreader.ui.telegram.run_async", lambda _s, coro: coro.close())
    monkeypatch.setattr("smartreader.ui.telegram.async_send_text", fake_send)
    monkeypatch.setattr("smartreader.ui.telegram.summarize_url", fake_summarize)

    TelegramUI(TelegramSharedUIState())._summarize_link(app, 9, "https://example.com/a")
    assert sent[0] == ("Summarizing…", None)
    assert seen["model"] == "gpt-test-model"
    assert sent[1][1] == "html"
    assert sent[1][0] == format_link_summary_message(
        "Hello & Co", "A <short> summary.", "https://example.com/a",
    )
    assert "<short>" not in sent[1][0]
    assert "&lt;short&gt;" in sent[1][0]


def test_ui_reports_summary_failure(tmp_path, monkeypatch) -> None:
    config = _load(tmp_path / "config.toml")
    state = SQLiteState(tmp_path / "s.sqlite")
    state.load(ConfigParams(), lambda *_a: None)
    app = AppState(state, config=config)
    app.secrets = KeySecrets()
    sent: list[str] = []

    def fake_send(_s, _id, text, parse_mode=None):
        sent.append(text)

        async def _done() -> None:
            return None

        return _done()

    def fake_summarize(url, secrets, model, callback) -> None:
        callback(False, "HTTP 404 for https://example.com/missing", Content(
            id=url, title=url, body="", source_id="link", source_type="link",
            published_ts=0.0, url=url,
        ))

    monkeypatch.setattr("smartreader.ui.telegram.run_async", lambda _s, coro: coro.close())
    monkeypatch.setattr("smartreader.ui.telegram.async_send_text", fake_send)
    monkeypatch.setattr("smartreader.ui.telegram.summarize_url", fake_summarize)

    TelegramUI(TelegramSharedUIState())._summarize_link(app, 9, "https://example.com/missing")
    assert sent[0] == "Summarizing…"
    assert sent[1] == "Link summary failed: HTTP 404 for https://example.com/missing"


def test_config_section_lists_link_summary_model(monkeypatch) -> None:
    assert ShowConfigCommand.SECTION_FIELDS["link_summary"] == [("model", "str")]
    cmd = TelegramShowConfigCommand(SimpleNamespace(), TelegramSharedUIState())
    assert cmd._field_value("link_summary", {}, "model") == DEFAULT_MODEL
    assert cmd._field_value("link_summary", {"model": "gpt-x"}, "model") == "gpt-x"

    captured: dict = {}

    async def fake_send(_s, _chat_id, _text, buttons, parse_mode="md"):
        captured["buttons"] = buttons

    import smartreader.ui.telegram.commands.show_config as show_config_mod
    monkeypatch.setattr(show_config_mod, "run_async", lambda _s, coro: asyncio.run(coro))
    monkeypatch.setattr(show_config_mod, "async_send_buttons", fake_send)
    cmd._send_root(1)
    flat = [item for row in captured["buttons"] for item in row]
    assert ("inline", "LINK SUMMARY", "cfg_sect:link_summary") in flat
