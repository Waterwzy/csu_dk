"""配置与主密钥管理（单机版：管理员口令登录、直连学校、无邮件）。"""
from __future__ import annotations

import base64
import ipaddress
import os
import secrets
from pathlib import Path
from typing import Annotated
from zoneinfo import ZoneInfo

from pydantic import AliasChoices, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from .errors import ConfigError, MasterKeyInvalidError, MasterKeyMissingError
from .permissions import harden_dir, harden_file
from .validate import parse_hm

PROJECT_ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = os.environ.get("CSU_DK_ENV_FILE", str(PROJECT_ROOT / ".env"))
KEY_BYTES = 32


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="CSU_DK_",
        env_file=ENV_FILE,
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # 同时兼容生产与测试目录变量，生产变量优先。
    data_dir: Path = Field(default=PROJECT_ROOT / "data",
                           validation_alias=AliasChoices("CSU_DK_DATA_DIR", "CSU_DK_TEST_DATA_DIR"))
    host: str = "127.0.0.1"
    port: int = Field(default=8443, ge=1, le=65535)
    tz: str = "Asia/Shanghai"

    # 单机版唯一登录方式：管理员口令。留空则拒绝登录（fail closed），启动时告警。
    admin_password: str = ""

    session_days: int = Field(default=14, ge=1, le=3650)
    max_accounts_per_user: int = Field(default=5, ge=1, le=100, validation_alias="CSU_DK_MAX_ACCOUNTS")
    max_sessions_per_user: int = Field(default=5, ge=1, le=100, validation_alias="CSU_DK_MAX_SESSIONS")
    record_retention_days: int = Field(default=10, ge=1, le=3650)

    cas_concurrency: int = Field(default=1, ge=1, le=8)
    relogin_cooldown_seconds: int = Field(default=60, ge=1, le=86_400, validation_alias="CSU_DK_RELOGIN_COOLDOWN")
    cas_login_per_minute: int = Field(default=8, ge=0, le=600,
                                      validation_alias="CSU_DK_CAS_LOGIN_PER_MINUTE")
    cas_attempt_gap_seconds: int = Field(default=15, ge=0, le=3600,
                                         validation_alias="CSU_DK_CAS_ATTEMPT_GAP")

    scheduler_interval: int = Field(default=5, ge=1, le=3600, validation_alias="CSU_DK_SCHED_INTERVAL")
    checkin_per_tick: int = Field(default=6, ge=1, le=100)
    maintenance_interval: int = Field(default=600, ge=1, le=86_400)
    ip_freeze_cooldown_seconds: int = Field(default=300, ge=1, le=604_800,
                                            validation_alias="CSU_DK_IP_FREEZE_COOLDOWN")
    cred_fail_max: int = Field(default=3, ge=1, le=100, validation_alias="CSU_DK_CRED_FAIL_MAX")
    cred_fail_max_user: int = Field(default=6, ge=1, le=1000,
                                    validation_alias="CSU_DK_CRED_FAIL_MAX_USER")
    cred_fail_max_ip: int = Field(default=10, ge=1, le=1000,
                                  validation_alias="CSU_DK_CRED_FAIL_MAX_IP")
    cred_fail_cooldown_seconds: int = Field(default=900, ge=1, le=86_400,
                                            validation_alias="CSU_DK_CRED_FAIL_COOLDOWN")
    checkin_start: str = "18:00"
    checkin_jitter_meters: int = Field(default=50, ge=0, le=300)
    # 其他类型打卡无历史地点时使用。
    other_dkdz: str = Field(default="中南大学", validation_alias="CSU_DK_OTHER_DKDZ")

    # 单机部署默认只监听回环；若未来放到反向代理后面，再按需开启。
    trust_proxy: bool = False
    trusted_proxies: Annotated[tuple[str, ...], NoDecode] = Field(
        default=(), validation_alias="CSU_DK_TRUSTED_PROXIES")
    cookie_secure: bool = False

    @field_validator("data_dir", mode="before")
    @classmethod
    def _non_empty_data_dir(cls, value: object) -> object:
        """空/纯空白会被 Path 解析成当前目录 '.'，必须显式拒绝。"""
        if isinstance(value, str) and not value.strip():
            raise ValueError("数据目录不能为空")
        return value

    @field_validator("admin_password", mode="before")
    @classmethod
    def _strip_admin_password(cls, value: object) -> str:
        return str(value or "").strip()

    @field_validator("trusted_proxies", mode="before")
    @classmethod
    def _split_trusted_proxies(cls, value: object) -> tuple[str, ...]:
        if isinstance(value, (tuple, list)):
            items = [str(item).strip() for item in value]
        else:
            items = [item.strip() for item in str(value or "").split(",")]
        cleaned: list[str] = []
        for item in items:
            if not item:
                continue
            if item == "*":
                raise ValueError("CSU_DK_TRUSTED_PROXIES 不支持 *：信任代理必须写明确的 IP 或 CIDR")
            try:
                ipaddress.ip_network(item, strict=False)
            except ValueError as error:
                raise ValueError(f"CSU_DK_TRUSTED_PROXIES 里有非法 IP/CIDR：{item}") from error
            cleaned.append(item)
        return tuple(dict.fromkeys(cleaned))

    @field_validator("tz")
    @classmethod
    def _known_tz(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except Exception as error:
            raise ValueError(f"CSU_DK_TZ 不是合法时区：{value}") from error
        return value

    @field_validator("checkin_start")
    @classmethod
    def _valid_checkin_time(cls, value: str) -> str:
        parse_hm(value)
        return value

    @model_validator(mode="after")
    def _consistency(self) -> Settings:
        if not self.host.strip():
            raise ValueError("CSU_DK_HOST 不能为空")
        return self


try:
    config = Settings()
except Exception as error:
    raise ConfigError(f"配置有问题，已拒绝启动：\n  - {error}") from error

DATA_DIR = config.data_dir
DB_PATH = DATA_DIR / "csu_dk.db"
MASTER_KEY_PATH = DATA_DIR / "master.key"

harden_dir(DATA_DIR, 0o700)


def validate_key(text: str) -> tuple[bool, str | None]:
    raw = str(text or "").strip()
    if not raw:
        return False, "文件为空"
    try:
        size = len(base64.b64decode(raw, validate=True))
    except Exception:  # noqa: BLE001 - binascii 抛什么类型不稳定，这里只关心能否解开
        return False, "不是合法的 base64"
    if size != KEY_BYTES:
        return False, f"应为 {KEY_BYTES} 字节（base64 44 字符），实际解出 {size} 字节"
    return True, None


class MasterKeyInfo:
    __slots__ = ("detail", "exists", "key", "valid")

    def __init__(self, exists: bool, valid: bool, detail: str | None, key: str | None):
        self.exists = exists
        self.valid = valid
        self.detail = detail
        self.key = key


def inspect_master_key() -> MasterKeyInfo:
    if not MASTER_KEY_PATH.exists():
        return MasterKeyInfo(False, False, "文件不存在", None)
    harden_file(MASTER_KEY_PATH, 0o600)
    raw = MASTER_KEY_PATH.read_text().strip()
    valid, detail = validate_key(raw)
    return MasterKeyInfo(True, valid, detail, raw if valid else None)


_cached_key: str | None = None


def read_master_key() -> str:
    global _cached_key
    if _cached_key:
        return _cached_key
    info = inspect_master_key()
    if not info.exists:
        raise MasterKeyMissingError(MASTER_KEY_PATH)
    if not info.valid or not info.key:
        raise MasterKeyInvalidError(MASTER_KEY_PATH, info.detail)
    _cached_key = info.key
    return _cached_key


def ensure_master_key() -> bool:
    """返回是否新建。密钥内容非法时拒绝覆盖：那可能是恢复错的密钥。"""
    global _cached_key
    info = inspect_master_key()
    if info.exists and info.valid and info.key:
        _cached_key = info.key
        return False
    if info.exists:
        raise MasterKeyInvalidError(MASTER_KEY_PATH, info.detail)

    key = base64.b64encode(secrets.token_bytes(KEY_BYTES)).decode()
    MASTER_KEY_PATH.write_text(key)
    harden_file(MASTER_KEY_PATH, 0o600)
    _cached_key = key
    return True


def reset_master_key_cache() -> None:
    global _cached_key
    _cached_key = None
