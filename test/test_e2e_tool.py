"""端到端脚本：健康检查、管理员口令登录与跳过/拒绝分支。"""
from __future__ import annotations

import pytest
from conftest import ADMIN_PASSWORD

from tools import e2e

CSU_USER = "8301210402"
CSU_PASS = "csu-password"


@pytest.fixture(autouse=True)
def reset_script(monkeypatch):
    monkeypatch.setattr(e2e, "ADMIN_PASSWORD", ADMIN_PASSWORD)
    monkeypatch.setattr(e2e, "CSU_USER", None)
    monkeypatch.setattr(e2e, "CSU_PASS", None)
    monkeypatch.setattr(e2e, "cookie", None)
    monkeypatch.setattr(e2e, "failures", 0)


def fake_healthy_service(monkeypatch, accounts=()):
    """模拟健康的服务：正确口令登录成功，错误口令返回 400。返回调用记录。"""
    calls = []
    account_items = list(accounts)

    def fake_call(path, method="GET", body=None):
        calls.append((path, method, body))
        if path == "/api/health":
            return 200, {"ok": True}
        if path == "/api/auth/login":
            if (body or {}).get("password") == ADMIN_PASSWORD:
                e2e.cookie = "csu_dk_session=fake"
                return 200, {"ok": True}
            return 400, {"error": "口令不正确"}
        if path == "/api/accounts":
            return 200, {"accounts": account_items}
        raise AssertionError(f"未预期的请求：{method} {path}")

    monkeypatch.setattr(e2e, "call", fake_call)
    return calls


def test_non_json_health_stops_before_login(monkeypatch, capsys):
    calls = []

    def fake_call(path, *_args, **_kwargs):
        calls.append(path)
        return 502, "Bad Gateway"

    monkeypatch.setattr(e2e, "call", fake_call)
    assert e2e.main() == 1
    assert calls == ["/api/health"]
    assert "❌ 健康检查" in capsys.readouterr().out


def test_missing_admin_password_is_rejected_before_login(monkeypatch, capsys):
    monkeypatch.setattr(e2e, "ADMIN_PASSWORD", "")
    calls = []

    def fake_call(path, *_args, **_kwargs):
        calls.append(path)
        return 200, {"ok": True}

    monkeypatch.setattr(e2e, "call", fake_call)
    assert e2e.main() == 1
    assert calls == ["/api/health"]
    assert "请设置 CSU_DK_ADMIN_PASSWORD" in capsys.readouterr().out


def test_wrong_password_is_failure(monkeypatch, capsys):
    calls = []

    def fake_call(path, method="GET", body=None):
        calls.append((path, method, body))
        if path == "/api/health":
            return 200, {"ok": True}
        if path == "/api/auth/login":
            return 400, {"error": "口令不正确"}
        raise AssertionError(f"未预期的请求：{method} {path}")

    monkeypatch.setattr(e2e, "call", fake_call)
    assert e2e.main() == 1
    assert [(path, method) for path, method, _ in calls] == [
        ("/api/health", "GET"), ("/api/auth/login", "POST")]
    assert "❌ 管理员口令登录" in capsys.readouterr().out
    assert e2e.cookie is None


def test_missing_campus_credentials_skips_checkin_steps(monkeypatch, capsys):
    calls = fake_healthy_service(monkeypatch)
    assert e2e.main() == 0
    out = capsys.readouterr().out
    assert "未提供 CSU_USERNAME / CSU_PASSWORD" in out
    assert "跳过打卡相关步骤" in out
    assert "0 项失败" in out
    assert [(path, method) for path, method, _ in calls] == [
        ("/api/health", "GET"),
        ("/api/auth/login", "POST"),
        ("/api/auth/login", "POST"),
        ("/api/accounts", "GET"),
    ]
    assert e2e.failures == 0


def test_existing_same_username_is_not_touched(monkeypatch, capsys):
    monkeypatch.setattr(e2e, "CSU_USER", CSU_USER)
    monkeypatch.setattr(e2e, "CSU_PASS", CSU_PASS)
    calls = fake_healthy_service(monkeypatch, accounts=[{"csuUsername": CSU_USER}])

    assert e2e.main() == 1
    out = capsys.readouterr().out
    assert f"已有 {CSU_USER}" in out
    assert [(path, method) for path, method, _ in calls] == [
        ("/api/health", "GET"),
        ("/api/auth/login", "POST"),
        ("/api/auth/login", "POST"),
        ("/api/accounts", "GET"),
        ("/api/accounts", "GET"),
    ]
    assert not any(path == "/api/accounts" and method == "POST"
                   for path, method, _ in calls)
    assert e2e.failures == 0
