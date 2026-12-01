"""智慧学工客户端：Cookie 读写与单机版直连语义。"""
from __future__ import annotations

import pytest
import requests

from app import exits
from app.csu.zhxg import ZhxgClient, load_cookies, new_session
from app.errors import ExitUnreachableError


def test_cookie_roundtrip():
    client = ZhxgClient()
    client.session.cookies.set("CASTGC", "TGT-1234", domain="ca.csu.edu.cn", path="/authserver")
    client.session.cookies.set("JSESSIONID", "abc", domain="zhxg.csu.edu.cn", path="/")

    raw = client.cookies_json()
    restored = ZhxgClient(cookies=raw)
    assert restored.session.cookies.get("CASTGC", domain="ca.csu.edu.cn") == "TGT-1234"
    assert restored.session.cookies.get("JSESSIONID", domain="zhxg.csu.edu.cn") == "abc"


def test_cookie_domains_do_not_leak():
    client = ZhxgClient()
    client.session.cookies.set("CASTGC", "TGT-1234", domain="ca.csu.edu.cn", path="/")
    restored = ZhxgClient(cookies=client.cookies_json())
    prepared = restored.session.prepare_request(__import__("requests").Request("GET", "https://zhxg.csu.edu.cn/"))
    assert "CASTGC" not in restored.session.cookies.get_dict(domain="zhxg.csu.edu.cn")
    assert prepared.headers.get("cookie", "").find("CASTGC") == -1


def test_invalid_cookie_data_is_ignored():
    session = __import__("requests").Session()
    load_cookies(session, '{"CASTGC": "x"}')
    assert session.cookies.get("CASTGC") is None
    load_cookies(session, "not json")
    assert session.cookies.get("CASTGC") is None


def test_switch_exit_preserves_cookies_and_rebuilds_direct_session():
    client = ZhxgClient()
    original = client.session
    client.session.cookies.set("CASTGC", "TGT-1234", domain="ca.csu.edu.cn", path="/authserver")

    client.switch_exit()

    assert client.session is not original
    assert client.exit == ""
    assert client.session.csu_exit == ""
    assert client.session.proxies == {}
    assert client.session.trust_env is False
    assert client.session.cookies.get("CASTGC", domain="ca.csu.edu.cn") == "TGT-1234"


def test_new_session_is_direct_and_ignores_environment_proxies(monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://untrusted:9999")
    monkeypatch.setenv("HTTPS_PROXY", "http://untrusted:9999")
    monkeypatch.setenv("ALL_PROXY", "http://untrusted:9999")
    monkeypatch.setenv("NO_PROXY", "")

    session = new_session()

    assert session.trust_env is False
    assert session.proxies == {}
    assert session.csu_exit == ""
    settings = session.merge_environment_settings("https://ca.csu.edu.cn/", {}, False, True, None)
    assert settings["proxies"] == {}, "不能让系统代理劫持直连学校的请求"

    legacy = new_session("")
    assert legacy.trust_env is False
    assert legacy.proxies == {}
    assert legacy.csu_exit == ""


@pytest.mark.parametrize("stage", ["cas", "token", "business"])
def test_connection_failure_on_direct_exit_is_not_cooled(monkeypatch, stage):
    client = ZhxgClient()
    assert client.exit == ""
    error = requests.exceptions.ConnectionError("connection reset: /cas?ticket=private-ticket&token=private-token")
    marked = []
    monkeypatch.setattr(exits, "mark_unreachable", lambda exit_: marked.append(exit_))

    def disconnect(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(client.session, "request", disconnect)
    operations = {
        "cas": lambda: client.login("test-student", "test-password"),
        "token": lambda: client._exchange_callback("var uid = 'test-student';"),
        "business": client.dk_status,
    }
    with pytest.raises(ExitUnreachableError) as caught:
        operations[stage]()

    assert caught.value.__cause__ is error
    assert marked == [], "直连没有可标记的出口"
    assert exits.current() == ""
    assert exits.available() is True
    assert exits.summary() == {"healthy": 1, "total": 1}, "直连失败不冷却出口"
    for secret in ("private-ticket", "private-token"):
        assert secret not in str(caught.value)
