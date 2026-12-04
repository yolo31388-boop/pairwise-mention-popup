# pairwise-mention-popup

## 领域

应用开发

## 主题

富文本 @ 提及候选

## 说明

插入按结构化节点、定位按光标矩形、退格按浮层优先。

## 目录

- `web/__init__.py`
- `web/mention.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_mention.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
