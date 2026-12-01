"""账号状态。"""
from __future__ import annotations

import pytest
from conftest import login, login_ui
from fastapi.testclient import TestClient

from app import auth, checkin, db
from app import config as cfg
from app.clock import local_now, to_local_iso
from app.crypto import decrypt_secret, encrypt_secret
from app.csu.cas import CasIpFrozenError
from app.csu.zhxg import ZhxgError
from app.errors import SecretDecryptError
from app.main import app as fastapi_app
from app.views import _account_window_state, account_status, today_result


@pytest.mark.parametrize("last_status", [None, "waiting"])
def test_today_result_follows_account_window(monkeypatch, last_status):
    monkeypatch.setattr(cfg.config, "checkin_start", "18:00")
    account = {"enabled": 1, "checkin_start": "20:00", "checkin_end": "23:00",
               "last_status": last_status, "last_run_at": "2026-10-24T18:00:00"}
    for time, label in [("19:00", "未到时间"), ("20:00", "排队打卡中"), ("23:10", "时段已结束")]:
        monkeypatch.setattr("app.views._now", lambda time=time: (f"2026-10-24T{time}:00", time))
        assert today_result(account)["label"] == label

STATUS_CASES = [
    ("", "正常", "ok"),
    ("bad_credentials", "密码错误", "err"),
    ("locked", "账号锁定", "err"),
    ("other", "其他故障", "err"),
    ("something-from-the-future", "其他故障", "err"),
]


_counter = iter(range(1, 1000))


def _now_iso() -> str:
    return to_local_iso(local_now(cfg.config.tz))


def make_account(user_id: int, username: str | None = None, **overrides) -> dict:
    now = _now_iso()
    row = {
        "user_id": user_id, "csu_username": username or f"91{next(_counter):07d}", "password_enc": encrypt_secret("pw"),
        "enabled": 1, "dkdz": "升华8栋", "created_at": now, "updated_at": now,
    }
    row.update(overrides)
    return db.insert_account(row)


@pytest.fixture()
def user():
    """单机版只有一个固定用户（local@localhost），账号继续按 user_id 归属它。

    旧用例靠不同邮箱天然隔离；现在共用一个固定用户，按用例清空它的账号，
    避免上一个用例留下的账号撞上配额或影响计数断言。
    """
    db.delete_user(auth.LOCAL_USER_EMAIL)
    return auth.local_user()


@pytest.fixture()
def client() -> TestClient:
    return TestClient(fastapi_app)


@pytest.mark.parametrize(("kind", "text", "cls"), STATUS_CASES)
def test_four_states_and_colors(kind, text, cls):
    assert account_status({"auth_error": kind}) == {"text": text, "cls": cls}


def test_window_state_uses_only_global_start(monkeypatch):
    monkeypatch.setattr(cfg.config, "checkin_start", "18:00")
    for moment, expected in (("00:30", "before"), ("17:59", "before"),
                             ("18:00", "inside"), ("23:59", "inside")):
        monkeypatch.setattr("app.views._now", lambda m=moment: (f"2026-10-24T{m}:00", m))
        assert _account_window_state({}) == expected


def test_account_still_queued_inside_the_window(monkeypatch):
    """窗口内尚无今日结果时显示等待状态。"""
    monkeypatch.setattr("app.views._now", lambda: ("2026-09-15T20:30:00", "20:30"))
    account = {"enabled": 1, "last_status": None, "last_run_at": None}

    assert today_result(account) == {"label": "排队打卡中", "cls": ""}


def test_today_result_after_personal_window(monkeypatch):
    monkeypatch.setattr("app.views._now", lambda: ("2026-09-15T12:00:00", "12:00"))
    monkeypatch.setattr(cfg.config, "checkin_start", "8:00")
    account = {"enabled": 1, "last_status": None, "last_run_at": None,
               "checkin_start": "8:00", "checkin_end": "10:00"}
    assert today_result(account) == {"label": "时段已结束", "cls": ""}


def test_status_ignores_last_checkin_result_and_login_state():
    failed_checkin = {"auth_error": "", "last_status": "failed", "last_message": "打卡失败"}
    assert account_status(failed_checkin)["text"] == "正常"

    not_logged_in = {"auth_error": "", "token": "", "token_at": None}
    assert account_status(not_logged_in)["text"] == "正常"


def test_yesterday_no_task_does_not_count_as_today(monkeypatch):
    monkeypatch.setattr(cfg.config, "checkin_start", "20:00")
    monkeypatch.setattr("app.views._now", lambda: ("2026-09-15T19:00:00", "19:00"))
    account = {"enabled": 1, "last_status": "no_task", "last_run_at": "2026-09-14T20:00:00"}
    assert today_result(account) == {"label": "未到时间", "cls": ""}

    account["enabled"] = 0  # 旧版自动停用的账号仍需人工重新启用
    assert today_result(account) == {"label": "已暂停", "cls": ""}


def test_today_no_task_is_still_visible(monkeypatch):
    monkeypatch.setattr("app.views._now", lambda: ("2026-09-15T20:30:00", "20:30"))
    account = {"enabled": 1, "last_status": "no_task", "last_run_at": "2026-09-15T20:10:00"}
    assert today_result(account) == {"label": "无需打卡", "cls": ""}


def test_disabled_account_is_not_waiting(monkeypatch):
    monkeypatch.setattr("app.views._now", lambda: ("2026-09-15T19:00:00", "19:00"))
    account = {"enabled": 0, "last_status": None, "last_run_at": None}
    assert today_result(account) == {"label": "已暂停", "cls": ""}


def test_status_survives_next_day(user):
    account = make_account(user["id"])
    db.set_auth_error(account["id"], "bad_credentials")
    db.update_account(account["id"], {"last_run_at": "2026-09-01T20:00:00", "token_at": "2026-09-01T20:00:00"})

    row = db.get_account_by_id(account["id"])
    assert account_status(row) == {"text": "密码错误", "cls": "err"}
    assert row["auth_error"] == "bad_credentials"


def test_toggle_does_not_change_status(client, user):
    account = make_account(user["id"])
    db.set_auth_error(account["id"], "locked")
    login_ui(client)

    response = client.post(f"/ui/accounts/{account['id']}/toggle")
    assert response.status_code == 200
    assert "已暂停" in response.text

    row = db.get_account_by_id(account["id"])
    assert row["enabled"] == 0, "开关本身要生效"
    assert row["auth_error"] == "locked", "状态不能因为关掉自动打卡而变"
    assert "账号锁定" in client.get("/ui/accounts").text


def test_auth_success_clears_the_failure(client, user, monkeypatch):
    account = make_account(user["id"])
    db.set_auth_error(account["id"], "bad_credentials")

    login_ui(client)
    client.get("/ui/accounts")
    assert db.get_account_by_id(account["id"])["auth_error"] == "bad_credentials"
    monkeypatch.setattr("app.accounts.verify_login", lambda *_a, **_k: {
        "location": {"canDk": True, "yxMc": "升华8栋"}, "address": "升华8栋",
        "session": {"token": encrypt_secret("jwt"), "casual": "c", "cookies": "[]"},
        "window": ("20:00", "22:30"),
    })
    response = client.post("/ui/accounts", data={
        "csuUsername": account["csu_username"], "password": "new-password",
        "coords": "112.936833,28.157238", "windowStart": "20:00", "windowEnd": "22:30",
    })
    assert response.status_code == 200

    row = db.get_account_by_id(account["id"])
    assert row["auth_error"] == "", "验证成功后要恢复正常"
    assert account_status(row) == {"text": "正常", "cls": "ok"}


def test_engine_clears_failure_after_successful_login(user, monkeypatch):
    account = make_account(user["id"])
    db.set_auth_error(account["id"], "other")

    from app import checkin as engine

    class FakeZhxg:
        token = "t"
        casual = "c"

        def cookies_json(self) -> str:
            return "[]"

    monkeypatch.setattr(engine, "build_client", lambda _account: FakeZhxg())
    monkeypatch.setattr(engine, "cas_login", lambda *_a, **_k: "<html></html>")
    engine._login(db.get_account_by_id(account["id"]))

    assert db.get_account_by_id(account["id"])["auth_error"] == ""


@pytest.mark.parametrize(("message", "kind"), [
    ("学号或密码错误", "bad_credentials"),
    ("学号或密码有误。请先前往学校信息门户确认能够正常登录", "bad_credentials"),
    ("CAS 登录失败：您提供的用户名 或者密码有误", "bad_credentials"),
    ("账号已被锁定，请联系学校", "locked"),
    ("CAS 要求输入验证码，但自动识别不可用（未安装 ddddocr 或识别失败）", "other"),
    ("CAS 验证码连续 2 次未通过，请先在浏览器登录一次后再试", "other"),
    ("账号未激活，请先在统一身份认证平台激活", "other"),
    ("CAS 登录失败：会话已失效", None),
    ("HTTPSConnectionPool(host='ca.csu.edu.cn'): Read timed out", None),
    ("打卡点距离超出 300 米", None),
])
def test_failure_classification(message, kind):
    error = RuntimeError(message)
    assert checkin._failure_kind(error, message) == kind


def test_ip_freeze_is_not_an_account_failure():
    error = CasIpFrozenError("学校统一身份认证已冻结本机 IP：多次无效登录会触发风控")
    assert checkin._failure_kind(error, str(error)) is None


def test_local_crypto_failure_is_persistent_but_upstream_failure_is_temporary():
    assert checkin._failure_kind(SecretDecryptError("x"), "x") == "other"
    assert checkin._failure_kind(ZhxgError("换取业务 token 失败"), "换取业务 token 失败") is None


def test_checkin_stage_failure_does_not_touch_status(user, monkeypatch):
    account = make_account(user["id"])
    from app import checkin as engine

    class FakeZhxg:
        token = "t"
        casual = "c"

        def cookies_json(self) -> str:
            return "[]"

        def dk_status(self, dklb="PA"):
            return {"code": "200", "data": {"sfydk": False, "kdk": True, "dksj": None}}

        def check_location(self, *_a, **_k):
            return {"code": "200", "data": {"canDk": False, "yxMc": "升华8栋", "pcMi": 320,
                                            "msg": "距离打卡点过远"}}

    monkeypatch.setattr(engine, "build_client", lambda _account: FakeZhxg())
    monkeypatch.setattr(engine, "cas_login", lambda *_a, **_k: "<html></html>")
    result = engine.run_checkin(account, "manual")

    assert result["status"] == "failed"
    assert "位置校验未通过" in result["message"] and "320 米" in result["message"]
    row = db.get_account_by_id(account["id"])
    assert row["auth_error"] == "", "执行问题不该被当成认证故障"
    assert row["last_status"] == "failed"


def test_failure_log_has_no_secrets(monkeypatch):
    events = []
    monkeypatch.setattr("app.checkin.log_event", lambda event, **fields: events.append((event, fields)))
    checkin.mark_auth_failure(7, RuntimeError("学号或密码错误"), "学号或密码错误")

    assert events == [("checkin.auth_failed", {"account_id": 7, "kind": "bad_credentials",
                                               "detail": "学号或密码错误"})]
    _, fields = events[0]
    assert set(fields) == {"account_id", "kind", "detail"}, "别把整个账号对象或凭据塞进日志"
    assert "v1." not in str(fields) and "CASTGC" not in str(fields)


def _stub_verify(monkeypatch):
    monkeypatch.setattr("app.accounts.verify_login", lambda *_a, **_k: {
        "session": {"token": "jwt", "casual": "c", "cookies": "[]"},
    })


def test_bad_credentials_disables_auto_checkin(user, monkeypatch):
    account = make_account(user["id"])
    events = []
    monkeypatch.setattr("app.log.log_event", lambda event, **fields: events.append((event, fields)))

    checkin.mark_auth_failure(account["id"], RuntimeError("学号或密码错误"), "学号或密码错误")

    row = db.get_account_by_id(account["id"])
    assert row["auth_error"] == "bad_credentials"
    assert row["enabled"] == 0
    assert [fields for event, fields in events if event == "account.enabled_changed"] == [{
        "account_id": account["id"], "user_id": user["id"],
        "csu_username_tail": account["csu_username"][-4:],
        "enabled": False, "source": "auth_failed",
    }]


def test_bad_credentials_has_no_mail_or_notification_side_effects(user, monkeypatch):
    """单机版删掉了邮件通知：密码错误只落状态并停用账号，不产生任何通知副作用。"""
    account = make_account(user["id"])
    events = []
    monkeypatch.setattr("app.checkin.log_event", lambda event, **fields: events.append((event, fields)))
    monkeypatch.setattr("app.log.log_event", lambda event, **fields: events.append((event, fields)))

    checkin.mark_auth_failure(account["id"], RuntimeError("学号或密码错误"), "学号或密码错误")

    row = db.get_account_by_id(account["id"])
    assert (row["auth_error"], row["enabled"]) == ("bad_credentials", 0)
    assert [event for event, _ in events] == ["checkin.auth_failed", "account.enabled_changed"], \
        "密码错误只应记录认证失败与停用，不能再产生通知事件"

    assert not hasattr(checkin, "send_credential_notice")
    assert not hasattr(db, "queue_credential_notice")
    assert not hasattr(db, "get_account_notification_target")
    assert not hasattr(db, "queue_schedule_notice")
    removed_tables = {"login_codes", "credential_notices", "schedule_notices"}
    assert removed_tables.isdisjoint(db._structure(db._conn)), "通知相关的表必须已经删掉"


def test_bad_credentials_leaves_an_already_disabled_account_alone(user, monkeypatch):
    account = make_account(user["id"], enabled=0)
    events = []
    monkeypatch.setattr("app.log.log_event", lambda event, **fields: events.append((event, fields)))

    checkin.mark_auth_failure(account["id"], RuntimeError("学号或密码错误"), "学号或密码错误")

    assert db.get_account_by_id(account["id"])["enabled"] == 0
    assert [event for event, _ in events if event == "account.enabled_changed"] == []


@pytest.mark.parametrize(("message", "kind"), [
    ("账号已被锁定，请联系学校", "locked"),
    ("CAS 要求输入验证码，但自动识别不可用", "other"),
])
def test_other_auth_failures_keep_auto_checkin(user, message, kind):
    account = make_account(user["id"])

    checkin.mark_auth_failure(account["id"], RuntimeError(message), message)

    row = db.get_account_by_id(account["id"])
    assert row["auth_error"] == kind
    assert row["enabled"] == 1


def test_reverifying_the_password_restores_auto_checkin(client, user, monkeypatch):
    account = make_account(user["id"])
    db.set_auth_error(account["id"], "bad_credentials")
    db.update_account(account["id"], {"enabled": 0})
    login_ui(client)
    _stub_verify(monkeypatch)

    response = client.post("/ui/accounts", data={
        "csuUsername": account["csu_username"], "password": "new-password",
        "coords": "112.936833,28.157238", "windowStart": "20:00", "windowEnd": "22:30",
    })

    assert response.status_code == 200
    row = db.get_account_by_id(account["id"])
    assert row["auth_error"] == ""
    assert row["enabled"] == 1


def test_api_password_change_restores_auto_checkin(client, user, monkeypatch):
    account = make_account(user["id"])
    db.set_auth_error(account["id"], "bad_credentials")
    db.update_account(account["id"], {"enabled": 0})
    login(client)
    _stub_verify(monkeypatch)

    response = client.patch(f"/api/accounts/{account['id']}", json={"password": "new-password"})

    assert response.status_code == 200, response.text
    row = db.get_account_by_id(account["id"])
    assert (row["auth_error"], row["enabled"]) == ("", 1)


def test_saved_password_verification_recovers_disabled_account(client, user, monkeypatch):
    """用已保存密码重新验证成功：清除认证错误并恢复自动打卡。"""
    account = make_account(user["id"])
    db.set_auth_error(account["id"], "bad_credentials")
    db.update_account(account["id"], {"enabled": 0})
    login(client)
    _stub_verify(monkeypatch)

    response = client.post("/api/accounts", json={"csuUsername": account["csu_username"]})

    assert response.status_code == 200, response.text
    row = db.get_account_by_id(account["id"])
    assert (row["auth_error"], row["enabled"]) == ("", 1)


def test_editing_does_not_reenable_a_manually_disabled_account(client, user, monkeypatch):
    account = make_account(user["id"], enabled=0)
    login_ui(client)
    _stub_verify(monkeypatch)

    response = client.post("/ui/accounts", data={
        "csuUsername": account["csu_username"], "password": "new-password",
        "coords": "112.936833,28.157238", "windowStart": "20:00", "windowEnd": "22:30",
    })

    assert response.status_code == 200
    row = db.get_account_by_id(account["id"])
    assert row["auth_error"] == ""
    assert row["enabled"] == 0


def test_checkin_stage_exception_does_not_flag_account(user, monkeypatch):
    account = make_account(user["id"])
    from app import checkin as engine

    class FakeZhxg:
        token = "t"
        casual = "c"

        def cookies_json(self) -> str:
            return "[]"

        def dk_status(self, dklb="PA"):
            raise RuntimeError("业务接口返回异常：{'message': '账号已被锁定，请联系学校'}")

    monkeypatch.setattr(engine, "build_client", lambda _account: FakeZhxg())
    monkeypatch.setattr(engine, "cas_login", lambda *_a, **_k: "<html></html>")
    result = engine.run_checkin(account, "manual")

    assert result["status"] == "failed"
    row = db.get_account_by_id(account["id"])
    assert row["auth_error"] == "", "打卡阶段的异常不该被当成账号认证故障"


def test_api_password_change_clears_failure(client, user, monkeypatch):
    account = make_account(user["id"])
    db.set_auth_error(account["id"], "bad_credentials")
    login(client)

    monkeypatch.setattr("app.accounts.verify_login", lambda *_a, **_k: {
        "location": {"canDk": True, "yxMc": "升华8栋"}, "address": "升华8栋",
        "session": {"token": encrypt_secret("jwt"), "casual": "c", "cookies": "[]"},
        "window": ("20:00", "22:30"),
    })
    response = client.patch(f"/api/accounts/{account['id']}", json={"password": "new-password"})
    assert response.status_code == 200, response.text

    row = db.get_account_by_id(account["id"])
    assert row["auth_error"] == ""


def test_api_password_change_failure_keeps_saved_credentials(client, user, monkeypatch):
    from app.errors import AppError

    account = make_account(user["id"])
    login(client)

    def reject(*_a, **_k):
        raise AppError("验证失败，未保存：学号或密码错误", status=400, expose=True)

    monkeypatch.setattr("app.accounts.verify_login", reject)
    response = client.patch(f"/api/accounts/{account['id']}", json={"password": "wrong"})
    assert response.status_code == 400

    saved = db.get_account_by_id(account["id"])
    assert saved["auth_error"] == ""
    assert decrypt_secret(saved["password_enc"]) == "pw"


def test_existing_account_candidate_password_failure_keeps_saved_credentials(client, user, monkeypatch):
    from app.errors import AppError

    account = make_account(user["id"])
    login(client)

    def reject(*_a, **_k):
        raise AppError("验证失败，未保存：学号或密码错误", status=400, expose=True)

    monkeypatch.setattr("app.accounts.verify_login", reject)
    response = client.post("/api/accounts", json={
        "csuUsername": account["csu_username"], "password": "wrong",
    })
    assert response.status_code == 400

    saved = db.get_account_by_id(account["id"])
    assert saved["auth_error"] == ""
    assert decrypt_secret(saved["password_enc"]) == "pw"


def test_existing_account_saved_password_failure_records_kind(client, user, monkeypatch):
    from app.errors import AppError

    account = make_account(user["id"])
    login(client)

    def reject(*_a, **_k):
        raise AppError("验证失败，未保存：学号或密码错误", status=400, expose=True)

    monkeypatch.setattr("app.accounts.verify_login", reject)
    response = client.post("/api/accounts", json={"csuUsername": account["csu_username"]})
    assert response.status_code == 400
    assert db.get_account_by_id(account["id"])["auth_error"] == "bad_credentials"


def test_username_owned_by_another_user_is_rejected_after_verification(client, user, monkeypatch):
    """单机版不再能切换用户，但学号仍全局唯一：历史/外部账号占用的学号验证后才报 409。"""
    other = db.upsert_user("other-status-test@example.com", _now_iso())
    account = make_account(other["id"], username="999222001")
    login(client)
    before = db.count_accounts(user["id"])

    verified = []
    monkeypatch.setattr("app.accounts.verify_login", lambda *_a, **_k: verified.append(True) or {
        "location": None, "address": None, "session": {}, "window": (None, None),
    })

    response = client.post("/api/accounts", json={
        "csuUsername": account["csu_username"], "password": "x",
    })
    assert response.status_code == 409
    assert response.json()["error"] == "该学号已绑定至其他用户"
    assert verified == [True], "验证密码后才能暴露绑定状态"

    # 原账号没被触碰，也没有为当前用户新增第二条
    assert decrypt_secret(db.get_account_by_id(account["id"])["password_enc"]) == "pw"
    assert db.count_accounts(user["id"]) == before


def test_ui_form_shows_duplicate_message_for_bound_username(client, user, monkeypatch):
    other = db.upsert_user("ui-dup-owner@example.com", _now_iso())
    account = make_account(other["id"], username="999222003")
    login_ui(client)
    monkeypatch.setattr("app.accounts.verify_login", lambda *_a, **_k: {
        "location": None, "address": None, "session": {}, "window": (None, None),
    })

    html = client.post("/ui/accounts",
                       data={"csuUsername": account["csu_username"], "password": "x"}).text
    assert "该学号已绑定至其他用户" in html


def test_database_rejects_duplicate_after_precheck_race(client, user, monkeypatch):
    account = make_account(user["id"], username="999222004")
    login(client)
    monkeypatch.setattr("app.accounts.verify_login", lambda *_a, **_k: {
        "location": None, "address": None, "session": {}, "window": (None, None),
    })
    # 模拟预检查漏看已存在的行（TOCTOU），仍要由数据库唯一性兜底。
    monkeypatch.setattr("app.db.get_account_by_username", lambda *_a, **_k: None)
    monkeypatch.setattr("app.db.account_username_taken", lambda _username: False)

    response = client.post("/api/accounts", json={
        "csuUsername": account["csu_username"], "password": "x",
    })

    assert response.status_code == 409
    assert response.json()["error"] == "该学号已绑定至其他用户"


def test_same_user_duplicate_username_updates_existing_account(client, user, monkeypatch):
    """同一用户重复提交已存在学号走 update，不会新建账号，也不会丢新密码。"""
    account = make_account(user["id"], username="999222002")
    db.set_auth_error(account["id"], "bad_credentials")
    login(client)
    before = db.count_accounts(user["id"])

    monkeypatch.setattr("app.accounts.verify_login", lambda *_a, **_k: {
        "location": {"canDk": True, "yxMc": "升华8栋"}, "address": "升华8栋",
        "session": {"token": "tok", "casual": "c", "cookies": "[]"},
        "window": ("20:00", "22:30"),
    })
    response = client.post("/api/accounts", json={
        "csuUsername": account["csu_username"], "password": "new-pw",
    })
    assert response.status_code == 200, response.text

    saved = db.get_account_by_id(account["id"])
    assert saved["auth_error"] == ""
    assert decrypt_secret(saved["password_enc"]) == "new-pw"
    assert db.count_accounts(user["id"]) == before


def test_log_scrubs_secrets_inside_the_message(monkeypatch):
    events = []
    monkeypatch.setattr("app.checkin.log_event", lambda event, **fields: events.append(fields))

    poisoned = ("CAS 登录失败：学号或密码错误（Set-Cookie: CASTGC=TGT-1234567890-abcdef; "
                "Authorization: eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.abcdefghijklmnop "
                "本地密文 v1.AAAA.BBBBCCCCDDDD）")
    checkin.mark_auth_failure(9, RuntimeError(poisoned), poisoned)

    detail = events[0]["detail"]
    assert "TGT-1234567890-abcdef" not in detail, "cookie 值不能进日志"
    assert "eyJhbGciOiJIUzI1NiJ9" not in detail, "JWT 不能进日志"
    assert "v1.AAAA" not in detail, "本地密文不能进日志"
    assert len(detail) <= 160


@pytest.mark.parametrize(("poisoned", "leak"), [
    ('{"token": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.signature9x", "ok": true}',
     "eyJhbGciOiJIUzI1NiJ9"),
    ('{"token":"abcdef1234567890"}', "abcdef1234567890"),
    ('{"password": "hunter2secret"}', "hunter2secret"),
    ('{"pwd":"pw-secret-123"}', "pw-secret-123"),
    ('请求头 Authorization: Bearer abcdefghijklmnop.qrstuv', "abcdefghijklmnop.qrstuv"),
    ('Set-Cookie: JSESSIONID=ABC123DEF456; Path=/', "ABC123DEF456"),
    ('{"cookies": "a=b; c=d"}', "a=b; c=d"),
    ('https://ca.csu.edu.cn/authserver/login?ticket=ST-123456-abcdef', "ST-123456-abcdef"),
    ('{"password": "FAKE FIRST SECOND"}', "FAKE FIRST SECOND"),
    ('{"token": "abc def ghi jkl"}', "abc def ghi jkl"),
    ("{'pwd': 'pw with spaces'}", "pw with spaces"),
    ('{"token": "a\\"b secret"}', 'b secret'),
    ('{"cookie": "FAKE_FIRST, FAKE_SECOND"}', "FAKE_FIRST, FAKE_SECOND"),
    ('{"cookies": "FAKE_FIRST, FAKE_SECOND"}', "FAKE_FIRST, FAKE_SECOND"),
    ('{"cookie": "secret (paren)"}', "secret (paren)"),
    ('{"token": "a, b, c"}', "a, b, c"),
])
def test_secrets_inside_messages_never_reach_the_log(monkeypatch, poisoned, leak):
    events = []
    monkeypatch.setattr("app.checkin.log_event", lambda event, **fields: events.append(fields))

    message = f"CAS 登录失败：学号或密码错误（{poisoned}）"
    assert checkin.mark_auth_failure(11, RuntimeError(message), message) == "bad_credentials"
    detail = events[0]["detail"]
    assert leak not in detail, f"凭据泄漏进日志了：{detail}"
    assert len(detail) <= 160
