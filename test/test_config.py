"""配置映射：.env.example 里写的每个变量，代码都必须真的读它。

这条测试的由来：改用 pydantic-settings 时漏了 5 个映射（CSU_DK_MAX_ACCOUNTS 等），
名字对不上，又因为默认值恰好相同，改了 .env 毫无效果却一直没被发现。
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from app.config import Settings

PROJECT_ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = PROJECT_ROOT / ".env.example"


def read_example() -> str:
    # .env.example 按约定保存为 UTF-8（无 BOM）；Windows 默认编码不是 UTF-8，必须显式指定。
    return EXAMPLE.read_text(encoding="utf-8")


def documented() -> dict[str, str]:
    return dict(re.findall(r"^([A-Z_]+)=(.*)$", read_example(), re.M))


SPECIAL = {
    "CSU_DK_TZ": "UTC",                          # 必须是合法时区
    "CSU_DK_HOST": "0.0.0.0",
    "CSU_DK_CHECKIN_START": "19:30",
    "CSU_DK_COOKIE_SECURE": "true",            # 示例建议值与代码默认值不同
    "CSU_DK_ADMIN_PASSWORD": "changed-password",
}


def mutated(name: str, value: str) -> str:
    if name in SPECIAL:
        return SPECIAL[name]
    if value.lower() in {"true", "false"}:
        return "false" if value.lower() == "true" else "true"
    if value.isdigit():
        return str(int(value) + 1)
    return f"{value}x"


@pytest.mark.parametrize("name", sorted(documented()))
def test_documented_variable_is_actually_read(name: str, monkeypatch):
    baseline = Settings()
    monkeypatch.setenv(name, mutated(name, documented()[name]))
    assert Settings() != baseline, f"{name} 改了但配置没变 —— 这个变量没有被读到"


def test_data_dir_defaults_into_project(monkeypatch):
    monkeypatch.delenv("CSU_DK_DATA_DIR", raising=False)
    monkeypatch.delenv("CSU_DK_TEST_DATA_DIR", raising=False)
    assert Settings().data_dir == PROJECT_ROOT / "data"
    assert "CSU_DK_HOME" not in read_example()
    # 测试别名仅供 test/conftest.py 使用：.env.example 里可以提及，但不许启用赋值
    assert not re.search(r"^CSU_DK_TEST_DATA_DIR=", read_example(), re.M)


def test_admin_password_is_stripped(monkeypatch):
    monkeypatch.setenv("CSU_DK_ADMIN_PASSWORD", "  s3cret  ")
    assert Settings().admin_password == "s3cret"


def test_blank_admin_password_means_login_disabled(monkeypatch):
    monkeypatch.setenv("CSU_DK_ADMIN_PASSWORD", "   ")
    assert Settings().admin_password == ""


def test_removed_mail_and_proxy_settings_are_gone():
    """单机版删掉了邮件与多出口代理配置；再配置这些变量不应影响启动。"""
    for name in ("mail_from", "parse_mail_from", "allowed_emails", "outbound_proxies",
                 "code_minutes", "code_cooldown_seconds", "plunk_secret_key", "plunk_api_url"):
        assert not hasattr(Settings(), name), f"{name} 应已删除"


def test_documented_values_match_code_defaults(monkeypatch):
    # conftest 会设置管理员口令环境变量；比对默认值前先还原，否则会误报不一致。
    monkeypatch.delenv("CSU_DK_ADMIN_PASSWORD", raising=False)
    aliases = {}
    for field_name, field in Settings.model_fields.items():
        alias = field.validation_alias
        aliases[str(alias) if alias else f"CSU_DK_{field_name.upper()}"] = field_name

    mismatches = []
    for var, value in documented().items():
        field_name = aliases.get(var)
        assert field_name, f"{var} 写在 .env.example 里，配置类却没有对应字段"
        default = getattr(Settings(), field_name)
        documented_default = str(default).lower() if isinstance(default, bool) else str(default)
        if documented_default != value:
            mismatches.append(f"{var}: 示例 {value!r} ≠ 代码默认 {default!r}")
    assert not mismatches, "示例与代码默认值不一致：\n  " + "\n  ".join(mismatches)
