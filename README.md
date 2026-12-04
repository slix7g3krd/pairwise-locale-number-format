# pairwise-locale-number-format

## 领域

应用开发

## 主题

多语言数字与日期格式

## 说明

精度按设置统一、日期按用户区域、大数按字符串保留。

## 目录

- `web/__init__.py`
- `web/localenum.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_localenum.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
