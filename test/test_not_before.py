"""账号最早自动打卡时间。"""
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from app import accounts, auth, checkin, db, scheduler, views
from app import config as cfg
from app.crypto import encrypt_secret
from app.domain import Trigger
from app.errors import AppError
from app.main import app


@pytest.fixture()
def saved(monkeypatch):
    now = "2026-10-25T18:00:00"
    user = db.upsert_user("not-before@example.com", now)
    account = db.insert_account({
        "user_id": user["id"], "csu_username": "not-before-test", "password_enc": encrypt_secret("test"),
        "enabled": 1, "created_at": now, "updated_at": now,
        "checkin_start": "20:00", "checkin_end": "23:30",
    })
    monkeypatch.setattr(cfg.config, "checkin_start", "12:00")
    yield user, account
    db.delete_user(user["email"])


def test_save_clear_and_ownership(saved):
    user, account = saved
    db.update_account(account['id'], {'checkin_start': '09:00'})
    accounts.update(user, account["id"], {"notBefore": "9:05"})
    assert db.get_account_by_id(account["id"])["not_before"] == "09:05"
    accounts.update(user, account["id"], {"enabled": True})
    assert db.get_account_by_id(account["id"])["not_before"] == "09:05"
    with pytest.raises(AppError):
        accounts.update({"id": -1}, account["id"], {"notBefore": "21:00"})
    with pytest.raises(AppError):
        accounts.update(user, account["id"], {"notBefore": "25:00"})
    assert db.get_account_by_id(account["id"])["not_before"] == "09:05"
    accounts.update(user, account["id"], {"notBefore": ""})
    assert db.get_account_by_id(account["id"])["not_before"] is None


@pytest.mark.parametrize(("time", "ready", "label"), [
    ("19:00", False, "未到时间"), ("20:59", False, "未到时间"),
    ("21:00", True, "排队打卡中"), ("23:31", False, "时段已结束"),
])
def test_schedule_and_display(saved, monkeypatch, time, ready, label):
    _, account = saved
    account["not_before"] = "21:00"
    now = datetime.fromisoformat(f"2026-10-25T{time}:00")
    monkeypatch.setattr(views, "_now", lambda: (now.isoformat(), time))
    assert scheduler._ready(account, now) is ready
    assert views.today_result(account)["label"] == label


def test_school_window_still_applies(saved):
    _, account = saved
    account["not_before"] = "13:00"
    assert not scheduler._ready(account, datetime.fromisoformat("2026-10-25T19:00:00"))
    assert scheduler._ready(account, datetime.fromisoformat("2026-10-25T20:00:00"))


def test_locked_execution_uses_latest_preference_and_manual_bypasses(saved, monkeypatch):
    user, account = saved
    accounts.update(user, account["id"], {"notBefore": "21:00"})
    monkeypatch.setattr(checkin, "local_now", lambda _: datetime.fromisoformat("2026-10-25T20:00:00"))
    calls = []
    monkeypatch.setattr(checkin, "_attempt", lambda a, t: calls.append(t) or {"status": "success"})
    assert checkin.run_checkin(account, Trigger.SCHEDULE)["deferred"]
    assert calls == []
    assert checkin.run_checkin(account, Trigger.MANUAL)["status"] == "success"
    assert calls == [Trigger.MANUAL]
    assert db.list_records(account["id"]) == []


def test_ui_and_api(saved, monkeypatch):
    user, account = saved
    monkeypatch.setattr(auth, "resolve_session", lambda _: user)
    client = TestClient(app, base_url="http://localhost")
    html = client.get('/ui/accounts').text
    assert 'data-label="不早于">--:--</td>' in html
    assert 'type="time"' not in html
    url = f"/ui/accounts/{account['id']}/not-before?open={account['id']}"
    response = client.post(url, data={"notBefore": "21:00"})
    assert response.status_code == 200
    assert '<th>不早于</th>' in response.text
    assert 'value="21:00"' in response.text
    assert 'is-open' in response.text
    assert f'id="not-before-{account["id"]}" class="hidden"' in response.text
    assert '>设置不早于</button>' in response.text
    assert response.text.index('type="time"') < response.text.index('data-role="actions"')
    html = client.get('/ui/accounts').text
    assert 'data-label="不早于">21:00</td>' in html
    assert 'type="time"' not in html
    response = client.patch(f"/api/accounts/{account['id']}", json={"enabled": True})
    assert response.status_code == 200
    assert db.get_account_by_id(account["id"])["not_before"] == "21:00"
    response = client.get('/api/accounts')
    assert response.json()["accounts"][0]["notBefore"] == "21:00"
    client.post(url, data={"notBefore": ""})
    assert db.get_account_by_id(account["id"])["not_before"] is None


@pytest.mark.parametrize('value', ['25:00', '19:59', '23:31'])
def test_invalid_time_rejected_by_api_and_ui(saved, monkeypatch, value):
    user, account = saved
    accounts.update(user, account['id'], {'notBefore': '21:00'})
    monkeypatch.setattr(auth, 'resolve_session', lambda _: user)
    client = TestClient(app, base_url='http://localhost')
    response = client.patch(f"/api/accounts/{account['id']}", json={'notBefore': value})
    assert response.status_code == 400
    response = client.post(f"/ui/accounts/{account['id']}/not-before", data={'notBefore': value})
    assert response.status_code == 200
    assert 'data-label="不早于">21:00</td>' in response.text
    assert f'value="{value}"' not in response.text
    assert 'is-open' not in response.text
    assert response.headers["X-Not-Before-Error"]
    assert db.get_account_by_id(account['id'])['not_before'] == '21:00'


@pytest.mark.parametrize(('start', 'end', 'value'), [
    ('20:00', '23:30', '20:00'),
    ('20:00', '23:30', '23:30'),
    ('23:00', '01:00', '23:30'),
    ('23:00', '01:00', '00:30'),
    (None, None, '23:59'),
])
def test_allowed_time_boundaries(saved, start, end, value):
    user, account = saved
    db.update_account(account['id'], {'checkin_start': start, 'checkin_end': end})
    accounts.update(user, account['id'], {'notBefore': value})
    assert db.get_account_by_id(account['id'])['not_before'] == value


def test_reset_keeps_today_result_and_does_not_add_click_warning(saved, monkeypatch):
    user, account = saved
    accounts.update(user, account['id'], {'notBefore': '21:00'})
    db.update_account(account['id'], {'last_status': 'success', 'last_run_at': '2026-10-25T20:00:00'})
    account = db.get_account_by_id(account['id'])
    checkin._save_checkin_window(account, {'kdk': False, 'bkyy': '不在打卡时间', 'dksjfw': '18:00-20:30'})
    monkeypatch.setattr(views, '_now', lambda: ('2026-10-25T21:00:00', '21:00'))
    assert views.account_view(account)['today']['label'] == '打卡成功'
    monkeypatch.setattr(auth, 'resolve_session', lambda _: user)
    client = TestClient(app, base_url='http://localhost')
    html = client.get('/ui/accounts').text
    assert 'data-not-before-error' not in html
    assert 'data-label="不早于">--:--</td>' in html
    html = client.get(f"/ui/accounts?open={account['id']}").text
    assert 'name="notBefore" value=""' in html


def test_new_account_validates_learned_window(saved, monkeypatch):
    user, _ = saved
    monkeypatch.setattr(accounts, 'verify_login', lambda *_args, **_kwargs: {
        'session': {'token': 'test', 'casual': '', 'cookies': '[]'},
        'data': {'dksjfw': '18:00-20:00'},
    })
    with pytest.raises(AppError, match='不能晚于学校打卡结束时间 20:00'):
        accounts.create_or_update(user, {'csuUsername': 'new-conflict', 'password': 'test', 'notBefore': '23:00'})
    assert db.get_account_by_username(user['id'], 'new-conflict') is None


@pytest.mark.parametrize('window', ['18:00-20:00', '22:00-23:30'])
def test_school_change_resets_conflicting_preference(saved, window):
    """学校时段变化后，超出新时段的 not_before 被清空（单机版不再发邮件通知）。"""
    user, account = saved
    accounts.update(user, account['id'], {'notBefore': '21:00'})
    account = db.get_account_by_id(account['id'])
    checkin._save_checkin_window(account, {'kdk': False, 'bkyy': '不在打卡时间', 'dksjfw': window})
    assert account['not_before'] is None
    saved_row = db.get_account_by_id(account['id'])
    assert saved_row['not_before'] is None
    start, end = window.split('-')
    assert saved_row['checkin_start'] == start
    assert saved_row['checkin_end'] == end
    # 再保存一次相同的学校时段：窗口没变，不应再次触发清空日志。
    checkin._save_checkin_window(account, {'kdk': False, 'bkyy': '不在打卡时间', 'dksjfw': window})
    assert db.get_account_by_id(account['id'])['not_before'] is None


def test_password_verification_can_reset_conflicting_saved_preference(saved, monkeypatch):
    user, account = saved
    accounts.update(user, account['id'], {'notBefore': '21:00'})
    monkeypatch.setattr(accounts, 'verify_login', lambda *_args, **_kwargs: {
        'session': {'token': 'test', 'casual': '', 'cookies': '[]'},
        'data': {'dksjfw': '18:00-20:00'},
    })
    accounts.update(user, account['id'], {'password': 'new-password'})
    assert db.get_account_by_id(account['id'])['not_before'] is None


def test_reset_rolls_back_with_update(saved, monkeypatch):
    user, account = saved
    accounts.update(user, account['id'], {'notBefore': '21:00'})
    account = db.get_account_by_id(account['id'])
    monkeypatch.setattr(db, 'update_account', lambda *_: (_ for _ in ()).throw(RuntimeError('write failed')))
    with pytest.raises(RuntimeError, match='write failed'):
        checkin._save_checkin_window(account, {'kdk': False, 'bkyy': '不在打卡时间', 'dksjfw': '18:00-20:00'})
    assert db.get_account_by_id(account['id'])['not_before'] == '21:00'
    assert db.get_account_by_id(account['id'])['checkin_end'] == '23:30'


def test_clear_conflicting_not_before_clears_only_conflicting_value():
    from app.validate import clear_conflicting_not_before

    account = {"not_before": "21:00", "checkin_start": "20:00", "checkin_end": "23:30"}
    fields = {"checkin_start": "18:00", "checkin_end": "20:00"}
    assert clear_conflicting_not_before(account, fields) is True
    assert fields["not_before"] is None, "冲突的 not_before 必须就地清空"
    assert account["not_before"] == "21:00", "不得改动传入的账号快照"


def test_clear_conflicting_not_before_keeps_valid_value():
    from app.validate import clear_conflicting_not_before

    account = {"not_before": "21:00", "checkin_start": "20:00", "checkin_end": "23:30"}
    fields = {"checkin_start": "20:30", "checkin_end": "23:00"}
    assert clear_conflicting_not_before(account, fields) is False
    assert "not_before" not in fields


def test_clear_conflicting_not_before_ignores_explicit_not_before():
    from app.validate import clear_conflicting_not_before

    account = {"not_before": "21:00", "checkin_start": "20:00", "checkin_end": "23:30"}
    # 用户显式改 notBefore 时由调用方校验，这里不应悄悄清空。
    fields = {"not_before": "22:00", "checkin_start": "18:00", "checkin_end": "20:00"}
    assert clear_conflicting_not_before(account, fields) is False
    assert fields["not_before"] == "22:00"


def test_clear_conflicting_not_before_ignores_unrelated_fields():
    from app.validate import clear_conflicting_not_before

    account = {"not_before": "21:00", "checkin_start": "20:00", "checkin_end": "23:30"}
    fields = {"enabled": True}
    assert clear_conflicting_not_before(account, fields) is False
    assert "not_before" not in fields
