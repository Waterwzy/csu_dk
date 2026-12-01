"""网页测试。"""
from __future__ import annotations

import re
from pathlib import Path

import pytest
from conftest import ADMIN_PASSWORD, login_ui
from fastapi.testclient import TestClient

from app import auth, db
from app import config as cfg
from app.clock import local_now, to_local_iso
from app.crypto import encrypt_secret
from app.main import app


@pytest.fixture()
def client() -> TestClient:
    return TestClient(app)


@pytest.fixture(autouse=True)
def _clean_local_accounts():
    """单机版账号全挂在固定本机用户下，其他测试文件可能留下账号；用例前后清空。"""
    db.delete_user(auth.LOCAL_USER_EMAIL)
    yield
    db.delete_user(auth.LOCAL_USER_EMAIL)


def current_user() -> dict:
    user = db.find_user_by_email("local@localhost")
    assert user is not None, "登录后应当有固定的本机用户"
    return user


def make_account(user_id: int, username: str, **overrides) -> dict:
    now = to_local_iso(local_now(cfg.config.tz))
    row = {
        "user_id": user_id, "csu_username": username, "password_enc": encrypt_secret("whatever"),
        "enabled": 1, "dkdz": "升华8栋", "created_at": now, "updated_at": now,
    }
    row.update(overrides)
    return db.insert_account(row)


def test_login_page_has_password_field_without_login_js(client):
    html = client.get("/").text
    assert "妙妙道具" in html
    assert 'hx-post="/ui/login"' in html
    assert 'name="password" type="password"' in html
    assert 'name="email"' not in html
    assert "/ui/code" not in html
    assert "login.js" not in html


def test_wrong_password_renders_login_form_fragment(client):
    from bs4 import BeautifulSoup

    response = client.post("/ui/login", data={"password": "wrong-password"})
    assert response.status_code == 200, response.text
    assert "口令不正确" in response.text
    soup = BeautifulSoup(response.text, "html.parser")
    panel = soup.select_one("#login-panel")
    assert panel is not None, "片段根节点应该是 #login-panel"
    assert panel.select_one("form#login-form") is not None
    assert panel.select_one("p.msg") is not None, "消息得在容器内部，否则替换时清不掉"
    assert len(soup.select("p.msg")) == 1, "一个片段只能有一条消息"
    assert 'hx-target="#login-panel"' in response.text, "换的是整个容器，不是表单"
    assert 'hx-target="#login-form"' not in response.text
    assert client.get("/dashboard", follow_redirects=False).status_code == 303


def test_donate_page_is_public(client, monkeypatch):
    from bs4 import BeautifulSoup

    from app import ui

    original = Path.read_text

    def read_text(path, *args, **kwargs):
        if path.name == "donors.json":
            return '[{"order":"2026101512345","remark":"","amount":"5.00"}]'
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)
    assert ui._donors() == [{"order": "01512345", "remark": "", "name": "", "amount": "5.00"}]
    html = client.get("/donate").text
    assert "赞赏记录" in html
    assert "单号" in html and "留言" in html and "金额" in html
    assert BeautifulSoup(html, "html.parser").select_one(".donors td.mono").get_text() == "*01512345"
    assert "2026101512345" not in html
    assert "匿名" not in html


def test_login_flow_and_dashboard(client):
    login_ui(client)
    html = client.get("/dashboard").text
    assert "本机用户" in html
    assert "账号列表" in html
    assert "还没有打卡账号" in html


def test_logout_clears_session(client):
    login_ui(client)
    assert client.post("/ui/logout").status_code == 204
    assert client.get("/dashboard", follow_redirects=False).status_code == 303


def test_session_cookie_secure_follows_config(client, monkeypatch):
    def set_cookie() -> str:
        response = client.post("/ui/login", data={"password": ADMIN_PASSWORD},
                               headers={"hx-request": "true"})
        assert response.status_code == 204, response.text
        assert response.headers["hx-redirect"] == "/dashboard"
        return response.headers["set-cookie"]

    monkeypatch.setattr(cfg.config, "cookie_secure", False)
    assert "Secure" not in set_cookie()

    monkeypatch.setattr(cfg.config, "cookie_secure", True)
    assert "Secure" in set_cookie()


def test_htmx_error_body_is_not_swapped(client):
    path = "/ui/accounts/abc/records"
    assert client.get(path, headers={"hx-request": "true"}).headers["hx-reswap"] == "none"
    assert "hx-reswap" not in client.get(path).headers


def test_fragments_require_session(client):
    for path in ["/ui/accounts", "/ui/form", "/ui/failures"]:
        response = client.get(path, headers={"hx-request": "true"})
        assert response.status_code == 204, path
        assert response.headers["hx-redirect"] == "/"
    response = client.get("/ui/accounts", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/"


def test_failures_card_renders_recent_failures_on_dashboard(client):
    login_ui(client)
    user = current_user()
    failed = make_account(user["id"], "978000017")
    now = to_local_iso(local_now(cfg.config.tz))
    db.add_record(failed["id"], now, "schedule", "failed", "登录失败，密码错误")
    succeeded = make_account(user["id"], "978000018")
    db.add_record(succeeded["id"], now, "schedule", "success", "打卡成功")

    dashboard = client.get("/dashboard").text
    assert 'id="failures-card"' in dashboard, "dashboard 首屏就要有失败记录卡片"
    assert "最近失败记录" in dashboard
    assert 'hx-get="/ui/failures"' in dashboard
    assert 'hx-trigger="every 30s"' in dashboard
    assert "978000017" in dashboard
    assert "登录失败，密码错误" in dashboard

    fragment = client.get("/ui/failures").text
    assert "最近失败记录" in fragment
    assert "978000017" in fragment
    assert "登录失败，密码错误" in fragment
    assert "978000018" not in fragment, "只展示失败记录"
    assert "打卡成功" not in fragment


def test_records_card_polls_every_30s_when_opened(client):
    login_ui(client)
    user = current_user()
    account = make_account(user["id"], "978000019")
    db.add_record(account["id"], to_local_iso(local_now(cfg.config.tz)), "schedule", "success", "打卡成功")

    html = client.get(f"/ui/accounts/{account['id']}/records").text
    assert f'hx-get="/ui/accounts/{account["id"]}/records"' in html
    assert 'hx-trigger="every 30s"' in html
    assert 'hx-swap="outerHTML"' in html

    closed = client.get("/ui/records/close").text
    assert "hidden" in closed
    assert "hx-trigger" not in closed, "收起后的记录卡片不应继续轮询"


def test_accounts_fragment_lists_rows_with_manage_panel(client):
    login_ui(client)
    user = current_user()
    account = make_account(user["id"], "978000001")

    html = client.get(f"/ui/accounts?open={account['id']}").text
    assert "978000001" in html
    assert "升华8栋" in html
    assert "立即打卡" in html
    assert "收起" in html

    collapsed = client.get("/ui/accounts").text
    assert "立即打卡" not in collapsed


@pytest.mark.parametrize(("status", "message", "classes", "username"), [
    ("skipped", "今日已打卡", ["msg", "ok"], "978000002"),
    ("no_task", "无打卡事项", ["msg"], "978000003"),
])
def test_manual_checkin_message_style(client, monkeypatch, status, message, classes, username):
    from bs4 import BeautifulSoup

    login_ui(client)
    user = current_user()
    account = make_account(user["id"], username)
    monkeypatch.setattr("app.ui.run_checkin", lambda *_args: {
        "status": status, "message": message, "dksj": None,
    })

    html = client.post(f"/ui/accounts/{account['id']}/run").text
    node = BeautifulSoup(html, "html.parser").select_one(".actions-row .msg")
    assert node.get_text(strip=True) == message
    assert node.get("class") == classes


def test_account_form_asks_only_for_username_and_password(client):
    login_ui(client)
    html = client.get("/ui/form").text
    assert 'name="csuUsername"' in html and 'name="password"' in html
    for gone in ("coords", "pick-here", "经纬度"):
        assert gone not in html


def test_add_account_form_rejects_missing_password(client):
    login_ui(client)
    html = client.post("/ui/accounts", data={"csuUsername": "978000020"}).text
    assert "密码" in html


def test_toggle_flips_enabled(client):
    login_ui(client)
    user = current_user()
    account = make_account(user["id"], "978000004")
    response = client.post(f"/ui/accounts/{account['id']}/toggle")
    assert db.get_account_by_id(account["id"])["enabled"] == 0
    assert 'class="actions-row"' not in response.text

    response = client.post(f"/ui/accounts/{account['id']}/toggle?open={account['id']}")
    assert db.get_account_by_id(account["id"])["enabled"] == 1
    assert 'class="actions-row"' in response.text

    other = make_account(user["id"], "978000099")
    response = client.post(f"/ui/accounts/{account['id']}/toggle?open={other['id']}")
    assert f"/ui/accounts/{other['id']}/run" in response.text
    assert f"/ui/accounts/{account['id']}/run" not in response.text


def test_edit_form_prefills_account(client):
    login_ui(client)
    user = current_user()
    account = make_account(user["id"], "978000005")

    html = client.get(f"/ui/form?edit={account['id']}").text
    assert "编辑打卡账号" in html
    assert "978000005" in html
    assert "取消编辑" in html
    assert "升华8栋" not in html
    assert "楼栋" not in html


def test_records_fragment_shows_history(client):
    login_ui(client)
    user = current_user()
    account = make_account(user["id"], "978000006")
    db.add_record(account["id"], to_local_iso(local_now(cfg.config.tz)), "schedule", "waiting",
                  "当前不可打卡：未到打卡时间")

    html = client.get(f"/ui/accounts/{account['id']}/records").text
    assert "978000006" in html
    assert "未到时间" in html
    assert "当前不可打卡" in html

    closed = client.get("/ui/records/close").text
    assert "hidden" in closed


def test_no_task_is_shown_without_error_style(client):
    login_ui(client)
    user = current_user()
    account = make_account(user["id"], "978000009", enabled=0)
    now = to_local_iso(local_now(cfg.config.tz))
    db.update_account(account["id"], {"last_status": "no_task", "last_run_at": now,
                                      "last_message": "无打卡事项"})
    db.add_record(account["id"], now, "schedule", "no_task",
                  "无打卡事项")

    html = client.get(f"/ui/accounts?open={account['id']}").text
    records = client.get(f"/ui/accounts/{account['id']}/records").text
    assert "无需打卡" in html
    assert "无需打卡" in records
    assert "无打卡事项" in records
    assert 'aria-checked="false"' in html


def test_delete_removes_account(client, monkeypatch):
    events = []
    monkeypatch.setattr("app.accounts.log_event",
                        lambda event, **fields: events.append((event, fields)))
    login_ui(client)
    user = current_user()
    account = make_account(user["id"], "978000007")

    client.post(f"/ui/accounts/{account['id']}/delete")

    assert db.get_account_by_id(account["id"]) is None
    assert events == [("account.deleted", {"account_id": account["id"], "user_id": user["id"],
                                          "csu_username_tail": "0007"})]


def test_delete_others_account_changes_nothing(client, monkeypatch):
    from app import accounts as accounts_service

    events = []
    monkeypatch.setattr("app.accounts.log_event",
                        lambda event, **fields: events.append((event, fields)))
    login_ui(client)
    owner = current_user()
    account = make_account(owner["id"], "978000008")
    stranger = db.upsert_user("ui-stranger@example.com", to_local_iso(local_now(cfg.config.tz)))

    assert accounts_service.delete(stranger, account["id"]) is False
    assert db.get_account_by_id(account["id"]) is not None
    assert events == [], "没删掉就不该记事件"


def test_manage_button_toggles_between_expand_and_collapse(client):
    login_ui(client)
    user = current_user()
    account = make_account(user["id"], "978000011")

    collapsed = client.get("/ui/accounts").text
    assert f'hx-get="/ui/accounts?open={account["id"]}"' in collapsed
    assert re.search(r">\s*管理\s*<", collapsed)

    expanded = client.get(f"/ui/accounts?open={account['id']}").text
    assert 'hx-get="/ui/accounts?open="' in expanded
    assert re.search(r">\s*收起\s*<", expanded)


def test_toggle_account_records_audit_event(client, monkeypatch):
    events = []
    monkeypatch.setattr("app.log.log_event",
                        lambda event, **fields: events.append((event, fields)))
    login_ui(client)
    user = current_user()
    account = make_account(user["id"], "978000010")

    response = client.post(f"/ui/accounts/{account['id']}/toggle")

    assert response.status_code == 200
    assert db.get_account_by_id(account["id"])["enabled"] == 0
    assert events == [("account.enabled_changed", {
        "account_id": account["id"], "user_id": user["id"],
        "csu_username_tail": "0010", "enabled": False, "source": "ui",
    })]


def test_address_has_its_own_column(client):
    login_ui(client)
    user = current_user()
    account = make_account(user["id"], "978000012")

    html = client.get(f"/ui/accounts?open={account['id']}").text
    header = re.search(r"<thead>(.*?)</thead>", html, re.DOTALL).group(1)
    assert header.count("<th>") == 7
    assert "<th>楼栋</th>" in header
    assert "下次执行" not in html, "排期是服务端自己的事，不给用户看"
    assert "坐标" not in html
    assert "112.936833" not in html

    row = next(r for r in re.findall(r'<tr class="account[^"]*">(.*?)</tr>', html, re.DOTALL)
               if account["csu_username"] in r)
    cells = re.findall(r"<td[^>]*>(.*?)</td>", row, re.DOTALL)
    assert cells[5].strip() == "升华8栋"
    empty = make_account(user["id"], "978000013", dkdz="")
    empty_html = client.get(f"/ui/accounts?open={empty['id']}").text
    empty_row = next(row for row in re.findall(r'<tr class="account[^"]*">(.*?)</tr>', empty_html, re.DOTALL)
                     if empty["csu_username"] in row)
    empty_cells = re.findall(r"<td[^>]*>(.*?)</td>", empty_row, re.DOTALL)
    assert empty_cells[5].strip() == "—"


def test_expanded_row_gets_is_open_class(client):
    login_ui(client)
    user = current_user()
    account = make_account(user["id"], "978000014")

    collapsed = client.get("/ui/accounts").text
    assert '<tr class="account">' in collapsed
    assert "account is-open" not in collapsed

    expanded = client.get(f"/ui/accounts?open={account['id']}").text
    assert expanded.count('class="account is-open"') == 1
    assert expanded.index("account is-open") < expanded.index("actions-row")


def test_edit_and_records_jump_to_their_cards(client):
    login_ui(client)
    user = current_user()
    account = make_account(user["id"], "978000015")

    html = client.get(f"/ui/accounts?open={account['id']}").text
    assert 'hx-swap="outerHTML show:top showTarget:body"' in html
    assert 'hx-swap="outerHTML show:top showTarget:#records-card"' in html
    assert "show:window:top" not in html and "show:#records-card:top" not in html


def test_record_row_carries_both_timestamp_forms(client):
    login_ui(client)
    user = current_user()
    account = make_account(user["id"], "978000016")
    db.add_record(account["id"], "2026-09-12T20:18:47", "schedule", "success", "打卡成功", "2026-09-12 20:18:47")

    html = client.get(f"/ui/accounts/{account['id']}/records").text
    assert '<span class="ts-full">2026-09-12 20:18</span>' in html
    assert '<span class="ts-short">09-12 20:18</span>' in html


def test_coords_hint_icon_and_link(client):
    login_ui(client)
    html = client.get("/ui/form").text
    for gone in ("coords-hint", "lbs.amap.com", "坐标拾取器"):
        assert gone not in html


def test_form_labels_use_for_attribute(client):
    from bs4 import BeautifulSoup

    login_ui(client)
    soup = BeautifulSoup(client.get("/ui/form").text, "html.parser")
    labels = list(soup.find_all("label"))
    assert labels, "表单应当有带标签的输入框"
    for label in labels:
        assert label.find("input") is not None


def test_password_field_has_a_reveal_button(client):
    login_ui(client)
    html = client.get("/ui/form").text
    assert 'name="password" type="password"' in html
    assert '<span class="secret">' in html
    assert 'data-reveal' in html and 'aria-pressed="false"' in html
    assert "/static/form.js" in client.get("/").text, "仪表盘要引入这段脚本"
    script = (Path(__file__).resolve().parent.parent / "app" / "static" / "form.js").read_text(
        encoding="utf-8")
    assert "addEventListener('click'" in script, "用事件委托，别直接绑按钮"
    assert "input.type = show ? 'text' : 'password'" in script
