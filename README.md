# pairwise-sw-update-cache

## 领域

应用开发

## 主题

离线缓存与版本更新

## 说明

用纯 Python 对 Service Worker 离线包更新生命周期建模，落实六条修复规则。
模型完全确定性：不读墙钟时间，时间戳仅作元数据、不参与版本指纹。

### 故障 → 修复规则 → 实现函数

| 原故障 | 修复规则 | 实现函数 |
| --- | --- | --- |
| 更新后仍看旧页面，要刷两次 | 生效按等待接管：新版本安装后进 `waiting`，不抢占已打开页面；客户端全部退出或用户确认后才接管 | `swu_waiting_takeover` / `install_waiting` / `activate_waiting` |
| SW 激活清空正在填写的表单 | 激活按页面提示：页面先弹非阻塞提示，用户确认才 `skipWaiting`；刷新只换受控版本，表单快照随审计事件保留 | `swu_activate_prompt` / `reload_client` / `render_swupdate` |
| 预缓存失败一半、图片裂开、无回滚 | 失败按整体回滚：先写独立暂存缓存，任一文件失败整包丢弃、原子转正；激活后运行期失败回退上一版本 | `swu_rollback` / `precache` / `rollback_activate` / `validate_swupdate` |
| 旧标签被旧 Worker 代理、返回旧数据结构 | 请求按当前版本：每个客户端被接管时的版本钉住，请求只查该版本缓存/同版本网络，禁止跨版本取数据 | `swu_request_version` / `serve_request` / `fallback_swupdate` |
| 版本号按构建时间写、同构建两产物版本不同 | 版本按构建指纹：版本号 = 全部 `(url, sha256(内容))` 的规范哈希，与构建时间和文件顺序无关 | `swu_build_fingerprint` / `build_swupdate` / `determinism_swupdate` |
| 旧缓存无限堆积或误删在用缓存 | 缓存按旧版本清理：只删确认无客户端控制的版本缓存；旧标签未排空时保留其缓存，回滚所需缓存不误删 | `swu_cache_purge` |

### 配套能力

- `load_swupdate`：下载并整包校验，不写缓存、不动激活版本。
- `metrics_swupdate`：从审计日志汇总预缓存失败率、回滚次数、缓存占用等指标。
- `audit_swupdate`：哈希链审计日志，逐事件重算链上哈希验证未被篡改。
- `replay_swupdate`：仅凭审计日志重放整个生命周期，逐字节复现状态（含表单）。

## 目录

- `web/__init__.py`
- `web/swupdate.py`：15 个公共入口 + 生命周期内部函数
- `tests/test_swupdate.py`：15 个参数化契约用例
- `tests/verify_rules.py`：六条规则的端到端断言（24 项检查）
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q          # 15 个契约用例
python tests/verify_rules.py # 六条修复规则的端到端验证
```
