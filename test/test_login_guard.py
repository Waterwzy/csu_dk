from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
import requests

from app import accounts, checkin, db, exits, ratelimit
from app import config as cfg
from app.clock import local_now, to_local_iso
from app.crypto import encrypt_secret
from app.csu.cas import CasIpFrozenError
from app.csu.zhxg import ZhxgClient
from app.errors import ExitUnreachableError, LoginPausedError, RateLimitError

USERNAME = "255000999"

_counter = iter(range(1, 500))


@pytest.fixture()
def user():
    return db.upsert_user("guard-test@example.com", to_local_iso(local_now(cfg.config.tz)))


@pytest.fixture()
def audit(monkeypatch):
    events: list[dict] = []
    monkeypatch.setattr(checkin, "log_event",
                        lambda event, **fields: events.append({"event": event, **fields}))
    return events


class FakeLogin:
    token = None
    casual = None
    exit = ""

    def __init__(self, error: Exception | list[Exception | None] | None = None):
        self.error = error
        self.errors = list(error) if isinstance(error, list) else None
        self.calls = 0

    def has_login_cookie(self):
        return False

    def login(self, username, password, before_password_login=None, before_password_submit=None):
        if before_password_login:
            before_password_login()
        if before_password_submit:
            before_password_submit()
        self.calls += 1
        error = self.errors.pop(0) if self.errors is not None else self.error
        if error is not None:
            raise error
        return "html"

    def switch_exit(self, proxy=None):
        from app import exits

        self.exit = exits.current() if proxy is None else proxy

    def cookies_json(self):
        return "[]"


class FakeEngine(FakeLogin):
    def __init__(self, error: Exception | None = None):
        super().__init__(error)
        self.done = False

    def dk_status(self, dklb="PA"):
        return {"code": "200",
                "data": {"sfydk": 1 if self.done else 0, "kdk": True, "dkbc": "校内住宿打卡"}}

    def check_location(self, jd, wd, dklb="PA"):
        return {"code": "200", "data": {"canDk": True, "yxMc": "升华8栋"}}

    def submit_dk(self, **_kwargs):
        self.done = True
        return {"code": "200"}


def make_account(user_id: int, **overrides) -> dict:
    now = local_now(cfg.config.tz)
    row = {
        "user_id": user_id, "csu_username": f"94{next(_counter):07d}",
        "password_enc": encrypt_secret("whatever"), "enabled": 1, "dkdz": "",
        "created_at": to_local_iso(now), "updated_at": to_local_iso(now),
    }
    row.update(overrides)
    return db.insert_account(row)


def due_account(user_id: int, **overrides) -> dict:
    return make_account(
        user_id,



        **overrides,
    )


def test_credential_failures_trip_local_cooldown(real_login, audit):
    client = FakeLogin(RuntimeError("学号或密码错误"))

    for _ in range(cfg.config.cred_fail_max):
        with pytest.raises(RuntimeError):
            checkin.cas_login(client, USERNAME, "pw", entry=checkin.ENTRY_CREATE)
    assert client.calls == cfg.config.cred_fail_max

    with pytest.raises(RateLimitError):
        checkin.cas_login(client, USERNAME, "pw", entry=checkin.ENTRY_CREATE)
    assert client.calls == cfg.config.cred_fail_max, "冷却期内不该再访问学校"
    assert [event["result"] for event in audit] == ["bad_credentials"] * cfg.config.cred_fail_max + [
        "cred_cooldown"]


def test_success_clears_consecutive_failures(real_login):
    bad = FakeLogin(RuntimeError("学号或密码错误"))
    for _ in range(cfg.config.cred_fail_max - 1):
        with pytest.raises(RuntimeError):
            checkin.cas_login(bad, USERNAME, "pw", entry=checkin.ENTRY_CREATE)

    checkin.cas_login(FakeLogin(), USERNAME, "pw", entry=checkin.ENTRY_CREATE)
    assert checkin.credential_failure_state(USERNAME)[0] == 0

    for _ in range(cfg.config.cred_fail_max - 1):
        with pytest.raises(RuntimeError):
            checkin.cas_login(bad, USERNAME, "pw", entry=checkin.ENTRY_CREATE)
    assert checkin.credential_failure_state(USERNAME)[1] == 0, "成功之后计数从头开始，不该进冷却"


def test_upstream_error_and_ip_freeze_do_not_count(real_login, audit):
    for _ in range(cfg.config.cred_fail_max + 2):
        with pytest.raises(RuntimeError):
            checkin.cas_login(FakeLogin(RuntimeError("连接超时")), USERNAME, "pw",
                              entry=checkin.ENTRY_CREATE)
    assert checkin.credential_failure_state(USERNAME) == (0, 0.0), "网络异常不是用户的错"
    assert {event["result"] for event in audit} == {"upstream_error"}

    with pytest.raises(CasIpFrozenError):
        checkin.cas_login(FakeLogin(CasIpFrozenError("您的IP已被冻结")), f"{USERNAME}x", "pw",
                          entry=checkin.ENTRY_CHECKIN)
    assert checkin.credential_failure_state(f"{USERNAME}x") == (0, 0.0)
    assert checkin.login_pause_remaining() > 0, "冻结要触发全局暂停"
    assert audit[-1]["result"] == "ip_frozen"


def test_save_during_pause_neither_talks_to_school_nor_writes_db(user, real_login, monkeypatch):
    checkin.pause_logins("测试：模拟学校冻结")
    client = FakeLogin()
    monkeypatch.setattr(checkin, "ZhxgClient", lambda *_args, **_kwargs: client)
    before = db.list_accounts(user["id"])

    with pytest.raises(LoginPausedError):
        accounts.create_or_update(user, {"csuUsername": USERNAME, "password": "pw"}, ip="1.2.3.4")

    assert client.calls == 0, "暂停期间不该请求学校认证"
    assert db.list_accounts(user["id"]) == before, "验证失败不能改动数据库里的账号"


def test_relogin_during_pause_does_not_talk_to_school(user, real_login, monkeypatch):
    account = make_account(user["id"])
    checkin.pause_logins("测试：模拟学校冻结")
    client = FakeLogin()
    monkeypatch.setattr(checkin, "build_client", lambda _account: client)

    with pytest.raises(LoginPausedError):
        checkin.relogin(account, ip="1.2.3.4")
    assert client.calls == 0


def test_switching_username_does_not_bypass_the_user_limit(real_login):
    user_id = 4242
    for index in range(cfg.config.cred_fail_max_user):
        with pytest.raises(RuntimeError):
            checkin.cas_login(FakeLogin(RuntimeError("学号或密码错误")), f"2550000{index:02d}",
                              "pw", entry=checkin.ENTRY_CREATE, user_id=user_id)
    assert checkin.credential_failure_state("255000000")[1] == 0, "学号层不该到阈值"

    with pytest.raises(RateLimitError):
        checkin.cas_login(FakeLogin(RuntimeError("学号或密码错误")), "255000999", "pw",
                          entry=checkin.ENTRY_CREATE, user_id=user_id)


def test_switching_account_does_not_bypass_the_ip_limit(real_login):
    ip = "203.0.113.9"
    for index in range(cfg.config.cred_fail_max_ip):
        with pytest.raises(RuntimeError):
            checkin.cas_login(FakeLogin(RuntimeError("学号或密码错误")), f"2551000{index:02d}",
                              "pw", entry=checkin.ENTRY_CREATE,
                              user_id=10_000 + index, ip=ip)

    with pytest.raises(RateLimitError):
        checkin.cas_login(FakeLogin(RuntimeError("学号或密码错误")), "255100999", "pw",
                          entry=checkin.ENTRY_CREATE, user_id=99_999, ip=ip)


def test_sub_threshold_failures_expire_and_get_swept(monkeypatch):
    clock = {"now": 1_000.0}
    monkeypatch.setattr(ratelimit.time, "time", lambda: clock["now"])
    guard = ratelimit.FailureCooldown(3, 900, fail_ttl_seconds=60)

    for index in range(5):
        guard.record_failure(f"u:{index}")
    assert len(guard) == 5

    clock["now"] += 61
    assert guard.state("u:0")[0] == 0, "读的时候就要过期"
    assert guard.sweep() == 4, "剩下几个由维护任务收走"
    assert len(guard) == 0


def test_audit_log_records_no_secrets(real_login, audit):
    password = "Sup3rSecret!pwd"
    with pytest.raises(RuntimeError):
        checkin.cas_login(FakeLogin(RuntimeError("学号或密码错误")), USERNAME, password,
                          entry=checkin.ENTRY_RELOGIN, user_id=7, account_id=9, ip="1.2.3.4")

    blob = json.dumps(audit, ensure_ascii=False)
    assert password not in blob
    assert USERNAME not in blob, "不记完整学号，只留尾号"
    assert "cookie" not in blob.lower() and "token" not in blob.lower()

    event = audit[-1]
    assert event["event"] == "checkin.login"
    assert event["entry"] == checkin.ENTRY_RELOGIN
    assert event["result"] == "bad_credentials"
    assert event["user_id"] == 7
    assert event["account_id"] == 9
    assert event["ip"] == "1.2.3.4"
    assert event["fail_count"] == 1
    assert event["csu_username_tail"] == USERNAME[-4:]


def test_retry_storm_is_blocked_without_touching_school(real_login, audit, monkeypatch):
    from app.ratelimit import SlidingWindow

    monkeypatch.setattr(checkin, "_global_attempts", None)
    monkeypatch.setattr(checkin, "_attempt_gap", SlidingWindow(60_000, 1))
    client = FakeLogin(RuntimeError("连接超时"))

    with pytest.raises(RuntimeError):
        checkin.cas_login(client, USERNAME, "pw", entry=checkin.ENTRY_CREATE)
    with pytest.raises(RateLimitError):
        checkin.cas_login(client, USERNAME, "pw", entry=checkin.ENTRY_CREATE)

    assert client.calls == 1, "被挡住的那次不该访问学校"
    assert [event["result"] for event in audit] == ["upstream_error", "login_too_soon"]


def test_gap_rejection_does_not_consume_global_login_limit(real_login, audit, monkeypatch):
    monkeypatch.setattr(checkin, "_global_attempts", ratelimit.SlidingWindow(60_000, 2))
    monkeypatch.setattr(checkin, "_attempt_gap", ratelimit.SlidingWindow(60_000, 1))
    client = FakeLogin()

    checkin.cas_login(client, USERNAME, "pw", entry=checkin.ENTRY_CREATE)
    with pytest.raises(RateLimitError, match="刚提交过"):
        checkin.cas_login(client, USERNAME, "pw", entry=checkin.ENTRY_CREATE)
    checkin.cas_login(client, "255100002", "pw", entry=checkin.ENTRY_CREATE)

    assert client.calls == 2
    assert [event["result"] for event in audit] == ["ok", "login_too_soon", "ok"]


def test_cookie_exchange_does_not_consume_global_login_limit(real_login, monkeypatch):
    monkeypatch.setattr(checkin, "_global_attempts", ratelimit.SlidingWindow(60_000, 1))
    client = ZhxgClient()
    client.session.cookies.set("CASTGC", "test-cookie", domain="ca.csu.edu.cn")

    monkeypatch.setattr(client.session, "request", lambda *_args, **_kwargs: SimpleNamespace(
        text="var uid = 'test-student';",
        url="https://zhxg.csu.edu.cn/fdcwonsun/caslogin_h5.jsp",
        json=lambda: {"data": {"token": "business-token"}},
    ))

    assert checkin.cas_login(client, USERNAME, "pw", entry=checkin.ENTRY_REFRESH) == "business-token"
    assert checkin.cas_login(FakeLogin(), USERNAME, "pw", entry=checkin.ENTRY_CHECKIN) == "html"


def test_failure_before_password_submit_does_not_consume_global_limit(real_login, monkeypatch):
    monkeypatch.setattr(checkin, "_global_attempts", ratelimit.SlidingWindow(60_000, 1))
    client = ZhxgClient()
    monkeypatch.setattr(client.session, "request", lambda *_args, **_kwargs: SimpleNamespace(
        text="<html>暂时不可用</html>", url="https://ca.csu.edu.cn/authserver/login",
    ))

    with pytest.raises(RuntimeError, match="未找到 CAS 登录表单"):
        checkin.cas_login(client, USERNAME, "pw", entry=checkin.ENTRY_CHECKIN)
    assert checkin.cas_login(FakeLogin(), USERNAME, "pw", entry=checkin.ENTRY_CHECKIN) == "html"


def test_scheduled_relogin_is_not_throttled_by_the_gap(real_login, audit, monkeypatch):
    from app.ratelimit import SlidingWindow

    monkeypatch.setattr(checkin, "_global_attempts", None)
    monkeypatch.setattr(checkin, "_attempt_gap", SlidingWindow(60_000, 1))
    client = FakeLogin()

    checkin.cas_login(client, USERNAME, "pw", entry=checkin.ENTRY_CHECKIN)
    checkin.cas_login(client, USERNAME, "pw", entry=checkin.ENTRY_CHECKIN)
    assert client.calls == 2


def test_global_login_burst_is_capped(real_login, audit, monkeypatch):
    from app.errors import RateLimitError as LimitError
    from app.ratelimit import SlidingWindow

    monkeypatch.setattr(checkin, "_attempt_gap", None)
    monkeypatch.setattr(checkin, "_global_attempts", SlidingWindow(60_000, 2))
    client = FakeLogin()

    checkin.cas_login(client, USERNAME, "pw", entry=checkin.ENTRY_CREATE)
    checkin.cas_login(client, "255100002", "pw", entry=checkin.ENTRY_CREATE)
    with pytest.raises(LimitError):
        checkin.cas_login(client, "255100003", "pw", entry=checkin.ENTRY_CREATE)
    assert client.calls == 2
    assert audit[-1]["result"] == "login_rate_limited"


def test_direct_exit_is_always_healthy():
    """单机版去掉代理轮询：出口恒为直连，且始终健康。"""
    assert exits.current() == ""
    assert exits.current() == "", "多次读取不会轮询到别的出口"
    assert exits.available() is True
    assert exits.summary() == {"healthy": 1, "total": 1}
    assert exits.summary() == {"healthy": 1, "total": 1}, "只读，不推进任何状态"


def test_mark_frozen_never_switches_and_keeps_direct_exit(monkeypatch):
    events: list[dict] = []
    monkeypatch.setattr(exits, "log_event",
                        lambda event, **fields: events.append({"event": event, **fields}))

    assert exits.mark_frozen("", "学校冻结") is None
    assert exits.mark_frozen("http://legacy:1091", "学校冻结") is None

    assert [event["event"] for event in events] == ["exit.frozen", "exit.frozen"]
    assert exits.current() == ""
    assert exits.available() is True
    assert exits.summary() == {"healthy": 1, "total": 1}, "直连没有备用出口可冷却"


def test_mark_unreachable_only_logs_without_cooling(monkeypatch):
    events: list[dict] = []
    monkeypatch.setattr(exits, "log_event",
                        lambda event, **fields: events.append({"event": event, **fields}))

    exits.mark_unreachable("")
    exits.mark_unreachable("http://legacy:1091")

    assert [event["event"] for event in events] == ["exit.unreachable", "exit.unreachable"]
    assert exits.current() == ""
    assert exits.available() is True
    assert exits.summary() == {"healthy": 1, "total": 1}, "直连不可达也不冷却"


def test_exit_reset_is_idempotent():
    for _ in range(3):
        exits.reset()
    assert exits.current() == ""
    assert exits.available() is True
    assert exits.summary() == {"healthy": 1, "total": 1}


def test_frozen_ip_pauses_logins_after_single_attempt(real_login, audit):
    """学校冻结本机 IP：单机版没有备用出口，只尝试一次并暂停登录。"""
    client = FakeLogin([CasIpFrozenError("您的IP已被冻结"), None])  # 若被重试，第二次会成功

    with pytest.raises(CasIpFrozenError):
        checkin.cas_login(client, USERNAME, "pw", entry=checkin.ENTRY_CHECKIN)

    assert client.calls == 1, "没有可切换的出口，不该重试学校"
    assert client.exit == ""
    assert [event["result"] for event in audit] == ["ip_frozen"]
    assert checkin.login_pause_remaining() > 0, "冻结后必须暂停密码登录"
    assert audit[-1]["paused_until"], "审计要记录暂停截止时间"
    assert exits.summary() == {"healthy": 1, "total": 1}


def test_paused_login_is_blocked_then_resumes(real_login, audit, monkeypatch):
    """暂停期内不再请求学校；暂停结束后恢复登录。"""
    with pytest.raises(CasIpFrozenError):
        checkin.cas_login(FakeLogin(CasIpFrozenError("您的IP已被冻结")), USERNAME, "pw",
                          entry=checkin.ENTRY_CHECKIN)
    assert checkin.login_pause_remaining() > 0

    blocked = FakeLogin()
    with pytest.raises(LoginPausedError):
        checkin.cas_login(blocked, USERNAME, "pw", entry=checkin.ENTRY_CHECKIN)
    assert blocked.calls == 0, "暂停期内不该再请求学校"
    assert audit[-1]["result"] == "global_paused"

    monkeypatch.setattr(checkin, "_login_paused_until", 0.0)  # 模拟冷却期结束
    assert checkin.login_pause_remaining() == 0
    resumed = FakeLogin()
    assert checkin.cas_login(resumed, USERNAME, "pw", entry=checkin.ENTRY_CHECKIN) == "html"
    assert resumed.calls == 1
    assert audit[-1]["result"] == "ok"


def test_direct_connection_failure_retries_once_then_succeeds(real_login, audit, monkeypatch):
    """直连偶发连接失败：自动重试一次，成功后不冷却出口。"""
    client = ZhxgClient()
    requests_made = []

    def request(session, method, _url, **_kwargs):
        requests_made.append((session.csu_exit, method))
        if len(requests_made) == 1:
            raise requests.exceptions.ConnectionError("Connection reset by peer")
        return SimpleNamespace(
            text="var uid = 'test-student';",
            url="https://zhxg.csu.edu.cn/fdcwonsun/caslogin_h5.jsp",
            json=lambda: {"data": {"token": "business-token"}},
        )

    monkeypatch.setattr(requests.Session, "request", request)

    assert checkin.cas_login(client, USERNAME, "pw", entry=checkin.ENTRY_CHECKIN) == "business-token"

    assert requests_made == [("", "GET"), ("", "GET"), ("", "POST")]
    assert client.exit == ""
    assert exits.summary() == {"healthy": 1, "total": 1}
    assert [event["result"] for event in audit] == ["exit_unreachable", "ok"]


def test_unreachable_connection_retries_only_once(real_login, audit):
    error = ExitUnreachableError()
    client = FakeLogin([error, error, None])

    with pytest.raises(ExitUnreachableError):
        checkin.cas_login(client, USERNAME, "pw", entry=checkin.ENTRY_CHECKIN)

    assert client.calls == 2, "连接失败最多自动重试一次"
    assert [event["result"] for event in audit] == ["exit_unreachable", "exit_unreachable"]
    assert exits.summary() == {"healthy": 1, "total": 1}
