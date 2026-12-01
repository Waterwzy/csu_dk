"""接口测试。"""
from __future__ import annotations

import itertools

import pytest
from conftest import ADMIN_PASSWORD, login
from fastapi.testclient import TestClient

from app import auth, checkin, db
from app import config as cfg
from app.clock import local_now, to_local_iso
from app.crypto import encrypt_secret
from app.main import app
from app.ratelimit import SlidingWindow


@pytest.fixture()
def client():
    return TestClient(app)


def test_health(client):
    body = client.get("/api/health").json()
    assert body["ok"] is True
    assert body["checkinStart"] == "18:00"
    assert "mail" not in body
    assert body["outboundExits"] == {"healthy": 1, "total": 1}


def test_requires_login(client):
    assert client.get("/api/accounts").status_code == 401
    assert client.get("/api/auth/me").status_code == 401


def test_login_flow_sets_session(client):
    response = client.post("/api/auth/login", json={"password": ADMIN_PASSWORD})
    assert response.status_code == 200, response.text
    assert response.json() == {"ok": True, "user": {"email": "local@localhost"}}
    assert auth.SESSION_COOKIE in response.cookies

    body = client.get("/api/auth/me").json()
    assert body == {"user": {"email": "local@localhost"}}
    assert "mailEnabled" not in body["user"], "单机版没有邮件开关"


def test_wrong_password_is_400_not_500(client):
    response = client.post("/api/auth/login", json={"password": ADMIN_PASSWORD + "-wrong"})
    assert response.status_code == 400
    assert "口令不正确" in response.json()["error"]
    assert auth.SESSION_COOKIE not in response.cookies
    assert client.get("/api/auth/me").status_code == 401


def test_login_without_configured_admin_password_is_400(client, monkeypatch):
    monkeypatch.setattr(cfg.config, "admin_password", "")
    response = client.post("/api/auth/login", json={"password": ADMIN_PASSWORD})
    assert response.status_code == 400
    assert "CSU_DK_ADMIN_PASSWORD" in response.json()["error"]
    assert auth.SESSION_COOKIE not in response.cookies


def test_logout_invalidates_session(client):
    login(client)
    assert client.post("/api/auth/logout").status_code == 200
    assert client.get("/api/auth/me").status_code == 401


def test_login_rate_limit_returns_429_with_retry_after(client, monkeypatch):
    monkeypatch.setattr(auth, "_login_limiter", SlidingWindow(600_000, 5))
    last = None
    for _ in range(6):
        last = client.post("/api/auth/login", json={"password": "wrong"})
    assert last.status_code == 429
    assert last.json()["code"] == "rate_limited"
    assert int(last.headers["retry-after"]) > 0


def test_oversized_body_rejected(client):
    response = client.post("/api/auth/login", json={"password": "x" * 200_000})
    assert response.status_code == 413


def make_account(user_id: int, username: str, **overrides) -> dict:
    now = to_local_iso(local_now(cfg.config.tz))
    row = {
        "user_id": user_id, "csu_username": username, "password_enc": encrypt_secret("whatever"),
        "enabled": 1, "dkdz": "", "created_at": now, "updated_at": now,
    }
    row.update(overrides)
    return db.insert_account(row)


_usernames = itertools.count(1)


@pytest.fixture()
def owner(client):
    login(client)
    user = db.find_user_by_email("local@localhost")
    assert user is not None, "管理员口令登录后应当有固定的本机用户"
    username = f"92{next(_usernames):07d}"
    account = make_account(user["id"], username)
    yield client, user, account
    db.delete_account(user["id"], account["id"])


@pytest.fixture()
def taken_username(owner):
    return owner[2]["csu_username"]


def test_add_account_during_login_pause_returns_503(owner, real_login):
    client, user, _ = owner
    checkin.pause_logins("测试：模拟学校冻结")
    username = "977400001"

    response = client.post("/api/accounts", json={
        "csuUsername": username, "password": "x",
    })

    assert response.status_code == 503, response.text
    assert "风控" in response.json()["error"]
    assert db.get_account_by_username(user["id"], username) is None


def test_account_limit_per_user(owner, monkeypatch):
    client, _, _ = owner
    monkeypatch.setattr(cfg, "config", cfg.config.model_copy(update={"max_accounts_per_user": 1}))
    response = client.post("/api/accounts", json={
        "csuUsername": "299999999", "password": "x",
    })
    assert response.status_code == 400
    assert "最多只能托管" in response.json()["error"]


def test_list_returns_own_accounts(owner):
    client, _, account = owner
    accounts = client.get("/api/accounts").json()["accounts"]
    mine = [item for item in accounts if item["id"] == account["id"]]
    assert len(mine) == 1
    assert mine[0]["csuUsername"] == account["csu_username"]


def test_post_without_coordinates_only_verifies_login(owner, monkeypatch):
    client, user, _ = owner
    seen = {}

    def fake_verify(username, password, **kwargs):
        seen.update({"username": username, **kwargs})
        return {"location": None, "address": None, "session": {},
                "window": ("20:00", "22:30")}

    monkeypatch.setattr("app.accounts.verify_login", fake_verify)
    response = client.post("/api/accounts", json={"csuUsername": "988888888", "password": "x"})
    assert response.status_code == 200, response.text
    assert seen["username"] == "988888888"
    account = db.get_account_by_username(user["id"], "988888888")
    assert account["dkdz"] == ""
    assert account["jd"] is None
    db.delete_account(user["id"], account["id"])


def test_post_existing_account_without_coordinates_uses_saved_ones(owner):
    client, _, account = owner
    response = client.post("/api/accounts", json={
        "csuUsername": account["csu_username"], "password": "whatever",
    })
    assert response.status_code == 400
    assert "经纬度" not in response.json()["error"]


def test_disable_account(owner, monkeypatch):
    client, _, account = owner
    events = []
    monkeypatch.setattr("app.log.log_event",
                        lambda event, **fields: events.append((event, fields)))
    client.patch(f"/api/accounts/{account['id']}", json={"enabled": False})
    assert db.get_account_by_id(account["id"])["enabled"] == 0
    assert events == [("account.enabled_changed", {
        "account_id": account["id"], "user_id": account["user_id"],
        "csu_username_tail": account["csu_username"][-4:], "enabled": False, "source": "api",
    })]


def test_sessions_of_the_single_local_user_share_accounts(owner):
    """单机版只有一个本机用户，另一个会话看到的仍是同一批账号。"""
    client, user, account = owner
    other = TestClient(app)
    login(other)

    for session in (client, other):
        accounts = session.get("/api/accounts").json()["accounts"]
        assert account["id"] in {item["id"] for item in accounts}
    assert db.find_user_by_email("local@localhost")["id"] == user["id"]

    response = other.patch(f"/api/accounts/{account['id']}", json={"enabled": False})
    assert response.status_code == 200, response.text
    assert db.get_account_by_id(account["id"])["enabled"] == 0


def test_static_pages_not_cached(client):
    response = client.get("/")
    assert response.status_code == 200
    assert "妙妙道具" in response.text
    assert response.headers["cache-control"] == "no-cache"

    asset = client.get("/static/app.css")
    assert asset.status_code == 200
    assert asset.headers["cache-control"] == "no-cache"


def test_dashboard_requires_login(client):
    response = client.get("/dashboard", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/"


def test_dashboard_renders_accounts_after_login(client):
    login(client)
    response = client.get("/dashboard")
    assert response.status_code == 200
    assert "账号列表" in response.text
    assert "本机用户" in response.text


def test_add_account_happy_path_stores_everything(owner, monkeypatch):
    client, user, _ = owner
    monkeypatch.setattr("app.accounts.verify_login", lambda *_args, **_kw: {
        "location": {"canDk": True, "yxMc": "升华8栋"},
        "address": "升华8栋",
        "session": {"token": "tok", "casual": "cas", "cookies": "[]"},
        "window": ("20:00", "22:30"),
    })

    response = client.post("/api/accounts", json={
        "csuUsername": "977300001", "password": "x",
    })
    assert response.status_code == 200, response.text
    account = db.get_account_by_username(user["id"], "977300001")
    assert account["enabled"] == 1
    assert account["dkdz"] == ""
    assert account["token"] == "tok"
    assert account["auth_error"] == ""
    db.delete_account(user["id"], account["id"])


def test_add_account_happy_path_via_ui_form(owner, monkeypatch):
    client, user, _ = owner
    seen = {}

    def fake_verify(username, password, **kwargs):
        seen.update({"username": username, **kwargs})
        return {"location": None, "address": None,
                "session": {"token": "tok2", "casual": "cas2", "cookies": "[]"},
                "window": ("20:00", "22:30")}

    monkeypatch.setattr("app.accounts.verify_login", fake_verify)

    html = client.post("/ui/accounts", data={"csuUsername": "977300002", "password": "x"}).text
    assert "验证通过，已保存" in html
    account = db.get_account_by_username(user["id"], "977300002")
    assert account["dkdz"] == "", "楼栋留到首次打卡"
    assert account["token"] == "tok2"
    db.delete_account(user["id"], account["id"])


def test_edit_account_keeps_building_empty_until_checkin(owner, monkeypatch):
    client, user, _ = owner
    monkeypatch.setattr("app.accounts.verify_login", lambda *_a, **_kw: {
        "location": None, "address": None, "session": {}, "window": (None, None),
    })
    created = client.post("/api/accounts", json={"csuUsername": "977400001", "password": "x"}).json()
    account = db.get_account_by_username(user["id"], "977400001")
    assert created["account"]["csuUsername"] == "977400001"
    assert account["dkdz"] == ""

    response = client.post("/api/accounts", json={"csuUsername": "977400001", "password": "new"})
    assert response.status_code == 200, response.text
    saved = db.get_account_by_id(account["id"])
    assert saved["dkdz"] == ""
    db.delete_account(user["id"], account["id"])


def test_add_account_response_hides_probe_session(owner, monkeypatch):
    client, user, _ = owner
    monkeypatch.setattr("app.accounts.verify_login", lambda *_args, **_kw: {
        "session": {"token": "secret-jwt-9527", "casual": "AbCdEf12GhIjKl34",
                    "cookies": '[{"name": "CASTGC", "value": "TGT-secret-1"}]'},
    })

    response = client.post("/api/accounts", json={"csuUsername": "977500001", "password": "x"})
    assert response.status_code == 200, response.text
    assert response.json()["verify"] == {"ok": True}
    for leak in ("token", "casual", "cookies", "CASTGC",
                 "secret-jwt-9527", "AbCdEf12GhIjKl34", "TGT-secret-1"):
        assert leak not in response.text, f"探针会话不能进响应：{leak}"

    account = db.get_account_by_username(user["id"], "977500001")
    assert account["token"] == "secret-jwt-9527", "登录态仍要入库"
    db.delete_account(user["id"], account["id"])
