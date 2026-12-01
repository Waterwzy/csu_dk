"""静态资源的健壮性：JS 必须能被解析。"""
from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
STATIC = PROJECT_ROOT / "app" / "static"
TEMPLATES = PROJECT_ROOT / "app" / "templates"
# login.js 随验证码登录一起删除；剩下的自有脚本都要过语法/事件名检查。
OUR_SCRIPTS = ["form.js"]
HTMX_VERSION = "4.0.0"


def read_text(path: Path) -> str:
    # 项目文件统一 UTF-8；Windows 默认编码不是 UTF-8，必须显式指定。
    return path.read_text(encoding="utf-8")


def test_vendored_htmx_version_is_pinned():
    found = re.search(r'version="([0-9.]+)"', read_text(STATIC / "htmx.min.js"))
    assert found, "内置 htmx 里找不到 version 标记"
    assert found.group(1) == HTMX_VERSION, f"内置 htmx 是 {found.group(1)}，这里钉的是 {HTMX_VERSION}"


def test_script_htmx_event_names_exist_in_vendored_htmx():
    vendor = read_text(STATIC / "htmx.min.js")
    used = set()
    for name in OUR_SCRIPTS:
        used |= set(re.findall(r"['\"](htmx:[A-Za-z:]+)['\"]", read_text(STATIC / name)))
    missing = sorted(e for e in used if f'"{e}"' not in vendor and f"'{e}'" not in vendor)
    assert not missing, f"这些 htmx 事件名在内置 htmx 里不存在（版本改名了？）：{missing}"


@pytest.mark.skipif(shutil.which("node") is None, reason="需要 node 做语法检查")
@pytest.mark.parametrize("name", OUR_SCRIPTS)
def test_static_script_parses(name: str):
    result = subprocess.run(["node", "--check", str(STATIC / name)], capture_output=True, text=True)
    assert result.returncode == 0, f"{name} 语法错误：{result.stderr}"


@pytest.mark.parametrize("name", [*OUR_SCRIPTS, "app.css"])
def test_comments_are_balanced(name: str):
    text = read_text(STATIC / name)
    assert text.count("/*") == text.count("*/"), f"{name} 的块注释不配平（多半是被删注释的脚本删坏了）"


def test_templates_reference_existing_assets():
    referenced = set()
    for path in TEMPLATES.rglob("*.html"):
        for chunk in read_text(path).split('src="')[1:]:
            if chunk.startswith("/static/"):
                referenced.add(chunk.split('"')[0].split("/")[-1])
    for asset in referenced:
        assert (STATIC / asset).exists(), f"模板引用了不存在的静态文件：{asset}"


def test_removed_login_script_is_not_referenced():
    """验证码登录删掉后，登录页只靠 htmx 表单，不应再引用 login.js。"""
    assert not (STATIC / "login.js").exists(), "login.js 应随验证码登录一起删除"
    html = "\n".join(read_text(path) for path in TEMPLATES.rglob("*.html"))
    assert "login.js" not in html, "模板仍引用已删除的 login.js"


def test_css_id_selectors_exist_in_templates():
    css = read_text(STATIC / "app.css")
    ids = {
        match for match in re.findall(r"#([a-zA-Z][\w-]*)", css)
        if not re.fullmatch(r"[0-9a-fA-F]{3,8}", match)  # 排掉 #fff / #c62828 这类颜色
    }
    html = "\n".join(read_text(path) for path in TEMPLATES.rglob("*.html"))
    missing = sorted(item for item in ids if f'id="{item}"' not in html)
    assert not missing, f"CSS 里有用到但在模板中不存在的 id：{missing}"


def test_mobile_records_drop_the_year_only():
    css = read_text(STATIC / "app.css")
    wide, mobile = css.split("@media (max-width: 720px)")
    assert ".ts-short { display: none; }" in wide, "默认藏起短格式，且要写在媒体查询之前"
    assert "#records th, #records td { white-space: normal; }" in mobile, "保持原来的列表样式"
    assert "#records td:nth-child(1) { white-space: normal; width: 1%; }" in mobile, \
        "时间要收缩成两行（月-日 / 时:分），给说明列腾地方"
    assert ".ts-full { display: none; }" in mobile
    assert ".ts-short { display: inline; }" in mobile
