# csu-dk（单机版）

一个妙妙道具：在同一台机器上跑服务，浏览器里托管学号密码后，系统每天在学校打卡时段自动完成
CAS 登录、定位校验、提交打卡与结果复核；没打上卡会自动重试，失败记录直接显示在 dashboard。

基于 Python 3.14+、FastAPI、SQLite、Jinja2 和 htmx。

> 这是单机改造版：没有邮箱验证码（改为管理员口令登录）、没有校园网代理（本机直连学校）、
> 没有邮件服务。Windows 开机自启与每日备份见 [deploy/windows/README.md](deploy/windows/README.md)。

## 启动

```bash
uv sync
cp .env.example .env      # 至少填 CSU_DK_ADMIN_PASSWORD
uv run python -m app      # 浏览器打开 http://127.0.0.1:8443
```

配置见 [`.env.example`](.env.example)。

## 工作原理

- 本机进程里同时跑 FastAPI 和 APScheduler：HTTP 提供 dashboard/API，后台线程每 5 秒调度。
- 账号密码用 AES-256-GCM 加密保存（密钥是 `data/master.key`），登录态（token/cookies）同样加密。
- 到 `CSU_DK_CHECKIN_START`（默认 18:00）后，按账号自己的学校时段与“不早于”设置逐个打卡：
  CAS 登录 → 智慧学工查打卡状态 → 楼栋定位/坐标抖动 → 提交打卡 → 二次查询复核。
- 提交结果不确定时进入“待复核”队列（每 30 秒复查、最多 3 轮）；确定的失败每 5 分钟自动重试，
  直到成功或离开学校打卡时段。
- 打卡结果写入 `records` 表，dashboard 的“最近失败记录”卡片每 30 秒自动刷新。

## 项目结构

```text
.
├── app/
│   ├── main.py / ui.py        API 与网页入口
│   ├── auth.py                管理员口令登录与会话
│   ├── accounts.py / checkin.py  账号管理与学校登录、打卡
│   ├── scheduler.py           自动调度、失败重试与维护
│   ├── stats.py               公开统计
│   ├── buildings.py           楼栋定位与坐标缓存
│   ├── db.py / schema.sql     数据访问与表结构
│   ├── config.py / crypto.py  配置与凭据加密
│   ├── csu/                   学校接口客户端（CAS / 智慧学工）
│   ├── templates/             页面模板
│   └── static/                样式与脚本
├── deploy/windows/            Windows 开机自启 / 备份脚本与手册
├── test/                      测试
└── tools/                     工具
```

## 测试

```bash
uv run pytest
uv run ruff check .
```

## 致谢

- CAS 登录流程参考自 [@Dislink](https://github.com/Dislink)
- 管理界面使用 [htmx 4.0.0](https://htmx.org/)（MIT License）

## 许可证

[MIT](LICENSE)
