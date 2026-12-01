"""网络出口：单机版直连学校。

原项目通过 CSU_DK_PROXIES 轮询校园网代理；本单机版运行在校园网内，所有请求直连。
保留 current/available/mark_frozen/summary 这几个接口，让打卡引擎的重试与
“IP 被冻结就暂停登录”逻辑保持原样。
"""
from __future__ import annotations

from .log import log_event

DIRECT = ""


def label(exit_: str) -> str:
    return exit_ or "direct"


def current() -> str:
    """当前出口；单机版始终直连。"""
    return DIRECT


def available() -> bool:
    return True


def summary() -> dict[str, int]:
    """健康出口数/总数。直连视为 1 个可用出口，打卡重试循环据此至少尝试一次。"""
    return {"healthy": 1, "total": 1}


def mark_frozen(frozen: str, reason: str = "") -> str | None:
    """学校冻结学校出口：单机版没有备用出口，返回 None 让调用方暂停登录。"""
    log_event("exit.frozen", level="warning", exit=label(frozen), reason=reason[:120],
              switched_to="", direct=True)
    return None


def mark_unreachable(broken: str) -> None:
    """直连失败（断网/学校不可达）：只记日志，后续由打卡引擎按出口重试语义处理。"""
    log_event("exit.unreachable", level="warning", exit=label(broken), direct=True)


def reset() -> None:
    """兼容旧调用；单机版无出口状态。"""
