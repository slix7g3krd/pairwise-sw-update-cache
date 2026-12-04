# pairwise-sw-update-cache

## 领域

应用开发

## 主题

离线缓存与版本更新

## 说明

生效按等待接管、失败按整体回滚、缓存按旧版本清理。

## 目录

- `web/__init__.py`
- `web/swupdate.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_swupdate.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
