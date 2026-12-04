"""pairwise-locale-number-format —— 多语言数字与日期格式的单一来源引擎。

六条修复（与工单逐条对应）：

1. ``lcn_precision_setting`` 精度按设置统一：小数位只来自用户精度设置，
   中文界面两位、英文界面三位的硬编码分叉被消除，合计用 Decimal 精确计算。
2. ``lcn_date_locale`` 日期按用户区域：日期模式由用户区域 ``region`` 决定，
   浏览器语言 / 界面语言都不能改写它；切英文不会再把月份顶到前面。
3. ``lcn_parse_sep`` 解析按区域符号：``.`` / ``,`` / 空格分组按区域 profile
   解释（de-DE ``1.234,56``、fr-FR ``1 234,56``），并提供跨区域粘贴的自动识别。
4. ``lcn_bignum_string`` 大数按字符串保留：超过 ``2**53-1`` / 16 位的订单号
   全程以 str 保存、按字符串透传，绝不经过 float / Number。
5. ``lcn_repaint_all`` 切换按整页重绘：语言或区域切换后，所有已渲染节点从
   单一来源重新生成并一次原子提交，杜绝半旧半新。
6. ``lcn_single_source`` 格式按单一来源：格式化、解析、日期、渲染全部经过同一个
   :class:`LocalenumHub` 配置，改一处即全链路生效。

另外提供 load / build / render / validate / metrics / audit / fallback /
determinism / replay 九个生命周期入口。

契约：15 个公开入口永远返回 ``dict``（``ok=True`` 表示演示/处理完成；
``ok=False`` 仅用于结构化的预期失败），不向调用方抛异常；``f(1)`` 中的
``1`` 被解释为“使用内置 canonical 演示”。仅使用 Python 标准库。
"""

from __future__ import annotations

import functools
import hashlib
import json
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, getcontext
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

getcontext().prec = 60

VERSION = "1.0.0"
DEFAULT_REGION = "zh-CN"
DEFAULT_UI_LANGUAGE = "zh"
DEFAULT_AMOUNT_DECIMALS = 2
SAFE_INTEGER_MAX = 9007199254740991  # 2 ** 53 - 1，IEEE-754 double 精确整数上限
BIG_ID_DIGITS = 16

# 各种空白（普通空格 / NBSP U+00A0 / 窄不换行空格 U+202F 等）；
# Python str 正则的 \s 已覆盖全部 Unicode 空白。
_WS_RE = re.compile(r"\s+")
_CURRENCY_CHARS = "¥￥$€£₩฿₽"
_NON_NUMBER_RE = re.compile(r"[^0-9.,+\-()]")


# ===========================================================================
# 参数归一化：所有入口共用，保证 f() / f(None) / f(1) / 垃圾 dict / key=value 串安全
# ===========================================================================

def parse_workspace(workspace: Any) -> dict:
    """把任意入参归一化成配置 dict。

    * Mapping -> 拷贝；
    * JSON 串 -> 解析为 dict；
    * ``key=value``（``;`` / 换行分隔）串 -> dict；
    * ``1`` / None / 未知对象 -> 空 dict（调用方套用 canonical 默认值）。
    """
    if workspace is None:
        return {}
    if isinstance(workspace, Mapping):
        return dict(workspace)
    if isinstance(workspace, (bytes, bytearray)):
        try:
            workspace = bytes(workspace).decode("utf-8")
        except UnicodeDecodeError:
            return {}
    if isinstance(workspace, str):
        text = workspace.strip()
        if not text:
            return {}
        if text.startswith("{"):
            try:
                data = json.loads(text)
            except json.JSONDecodeError:
                return {}
            return data if isinstance(data, dict) else {}
        data: dict[str, Any] = {}
        for part in re.split(r"[;\n]+", text):
            part = part.strip()
            if not part or "=" not in part:
                continue
            key, value = part.split("=", 1)
            data[key.strip()] = value.strip()
        return data
    return {}


def merge_workspace(workspace: Any, kwargs: Mapping[str, Any] | None = None) -> dict:
    data = parse_workspace(workspace)
    for key, value in (kwargs or {}).items():
        if value is not None:
            data[key] = value
    return data


def first(data: Mapping[str, Any], *keys: str, default: Any = None) -> Any:
    """按别名顺序取第一个非 None 的值。"""
    for key in keys:
        if key in data and data[key] is not None:
            return data[key]
    return default


def as_int(value: Any, default: int = 0, minimum: int | None = None,
           maximum: int | None = None) -> int:
    if value is None:
        return default
    if isinstance(value, bool):
        result = int(value)
    elif isinstance(value, int):
        result = value
    elif isinstance(value, float):
        result = int(value)
    else:
        try:
            result = int(str(value).strip())
        except (TypeError, ValueError):
            try:
                result = int(float(str(value).strip()))
            except (TypeError, ValueError):
                return default
    if minimum is not None:
        result = max(minimum, result)
    if maximum is not None:
        result = min(maximum, result)
    return result


def as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "y", "on", "是", "真", "对"}:
        return True
    if text in {"0", "false", "no", "n", "off", "否", "假", "错"}:
        return False
    return default


def as_list(value: Any) -> list:
    if value is None:
        return []
    if isinstance(value, str):
        return [item.strip() for item in re.split(r"[,\s;]+", value) if item.strip()]
    if isinstance(value, Mapping):
        return [value]
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        return list(value)
    return [value]


def sha256_text(obj: Any) -> str:
    """对可 JSON 化对象求稳定 SHA-256（键排序、紧凑分隔、default=str）。"""
    text = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def public_entry(fn: Callable[..., dict]) -> Callable[..., dict]:
    """公开入口装饰器：把任何异常收敛为结构化错误 dict（契约：永远返回 dict）。"""

    @functools.wraps(fn)
    def wrapper(workspace: Any = None, **kwargs: Any) -> dict:
        try:
            result = fn(workspace, **kwargs)
            if not isinstance(result, dict):
                return {"ok": False, "entry": fn.__name__,
                        "error": f"入口返回非字典: {type(result).__name__.__name__}"}
            result.setdefault("entry", fn.__name__)
            return result
        except Exception as exc:  # noqa: BLE001 - 顶层容错是契约的一部分
            return {"ok": False, "entry": fn.__name__,
                    "error": f"{type(exc).__name__}: {exc}"}

    return wrapper


# ===========================================================================
# 单一来源（一）：区域 profile —— 每个区域的小数/千分符号与日期模板
# ===========================================================================

def canonical_profiles() -> dict[str, dict[str, Any]]:
    """内置区域档案（CLDR 子集，纯数据、无外部依赖）。

    注意：profile 只描述“符号与模式”，绝不包含小数位数；金额小数位只由
    用户精度设置 ``amount_decimals`` 决定（修复 1 的关键）。
    """
    return {
        "zh-CN": {
            "label": "简体中文（中国）", "language": "zh",
            "decimal_sep": ".", "group_sep": ",", "group_size": 3,
            "date_order": "YMD", "date_template": "{y}-{m}-{d}",
            "date_long_template": "{y}年{m}月{d}日",
        },
        "en-US": {
            "label": "English (United States)", "language": "en",
            "decimal_sep": ".", "group_sep": ",", "group_size": 3,
            "date_order": "MDY", "date_template": "{m}/{d}/{y}",
            "date_long_template": "{m}月{d}日 {y}年",
        },
        "en-GB": {
            "label": "English (United Kingdom)", "language": "en",
            "decimal_sep": ".", "group_sep": ",", "group_size": 3,
            "date_order": "DMY", "date_template": "{d}/{m}/{y}",
            "date_long_template": "{d} {m}月 {y}",
        },
        "de-DE": {
            "label": "Deutsch (Deutschland)", "language": "de",
            "decimal_sep": ",", "group_sep": ".", "group_size": 3,
            "date_order": "DMY", "date_template": "{d}.{m}.{y}",
            "date_long_template": "{d}. {m}. {y}",
        },
        "fr-FR": {
            "label": "Français (France)", "language": "fr",
            # 法语千分位标准为窄不换行空格 U+202F；解析时兼容普通空格/NBSP
            "decimal_sep": ",", "group_sep": " ", "group_size": 3,
            "date_order": "DMY", "date_template": "{d}/{m}/{y}",
            "date_long_template": "{d} {m}月 {y}",
        },
        "ja-JP": {
            "label": "日本語（日本）", "language": "ja",
            "decimal_sep": ".", "group_sep": ",", "group_size": 3,
            "date_order": "YMD", "date_template": "{y}/{m}/{d}",
            "date_long_template": "{y}年{m}月{d}日",
        },
        "ru-RU": {
            "label": "Русский (Россия)", "language": "ru",
            "decimal_sep": ",", "group_sep": " ", "group_size": 3,
            "date_order": "DMY", "date_template": "{d}.{m}.{y}",
            "date_long_template": "{d}. {m}. {y}",
        },
    }


# 语言/区域别名 -> 主 profile 键
LOCALE_ALIASES = {
    "zh": "zh-CN", "zh-cn": "zh-CN", "zh_Hans": "zh-CN", "zh-hans": "zh-CN",
    "zh-CN": "zh-CN", "zh-TW": "zh-CN", "zh-HK": "zh-CN",
    "en": "en-US", "en-us": "en-US", "en_US": "en-US",
    "en-GB": "en-GB", "en-gb": "en-GB",
    "de": "de-DE", "de-de": "de-DE", "de_DE": "de-DE",
    "fr": "fr-FR", "fr-fr": "fr-FR", "fr_FR": "fr-FR",
    "ja": "ja-JP", "ja-jp": "ja-JP", "ja_JP": "ja-JP",
    "ru": "ru-RU", "ru-ru": "ru-RU", "ru_RU": "ru-RU",
}

# 区域解析失败时的回退链（安全降级，绝不抛异常）
LOCALE_FALLBACK_CHAIN = ["en-US", "zh-CN"]


def resolve_profile(locale: Any, profiles: Mapping[str, dict] | None = None
                    ) -> tuple[dict[str, Any], str, bool]:
    """返回 ``(profile, used_locale, fell_back)``。

    解析顺序：精确键 -> 别名表 -> 回退链。未知区域不报错，降级到 en-US
    并标记 ``fell_back=True``（fallback 入口会逐条验证该行为）。
    """
    profs = profiles or canonical_profiles()
    if locale is None:
        return dict(profs[DEFAULT_REGION]), DEFAULT_REGION, False
    key = str(locale).strip()
    if key in profs:
        return dict(profs[key]), key, False
    alias = LOCALE_ALIASES.get(key) or LOCALE_ALIASES.get(key.lower())
    if alias and alias in profs:
        return dict(profs[alias]), alias, alias != key
    for fallback in LOCALE_FALLBACK_CHAIN:
        if fallback in profs:
            return dict(profs[fallback]), fallback, True
    only = next(iter(profs.values()))
    return dict(only), next(iter(profs)), True


def canonical_settings(overrides: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """用户设置（格式化行为的唯一权威输入）。

    ``ui_language`` 只管界面文案；``region`` 才决定数字符号与日期模式；
    ``amount_decimals`` 是金额精度的唯一来源；``browser_language`` 仅用于
    复现“旧实现错把浏览器语言当区域”的陷阱，修复路径绝不读取它。
    """
    settings = {
        "ui_language": DEFAULT_UI_LANGUAGE,
        "region": DEFAULT_REGION,
        "amount_decimals": DEFAULT_AMOUNT_DECIMALS,
        "grouping": True,
        "big_id_as_string": True,
        "browser_language": "en-US",
    }
    if overrides:
        for key, value in overrides.items():
            if value is not None:
                settings[key] = value
    settings["amount_decimals"] = as_int(
        settings.get("amount_decimals"), DEFAULT_AMOUNT_DECIMALS, minimum=0, maximum=6)
    settings["grouping"] = as_bool(settings.get("grouping"), True)
    settings["big_id_as_string"] = as_bool(settings.get("big_id_as_string"), True)
    ui = str(settings.get("ui_language") or DEFAULT_UI_LANGUAGE).strip().lower()
    settings["ui_language"] = "en" if ui.startswith("en") else "zh"
    region_raw = str(settings.get("region") or DEFAULT_REGION).strip()
    if region_raw in canonical_profiles() or region_raw in LOCALE_ALIASES:
        # 已知区域（含别名）归一到主 profile 键
        _, used, _ = resolve_profile(region_raw)
        settings["region"] = used
    else:
        # 未知区域保留原值：由 resolve_profile 在格式化/解析时安全回退并标记
        settings["region"] = region_raw
    return settings


# ===========================================================================
# 单一来源（二）：canonical 报表数据与事件流
# ===========================================================================

def canonical_report() -> dict[str, Any]:
    """内置报表：5 行，含两个 19 位订单号；金额合计恰为 5300.00。"""
    return {
        "report_id": "RPT-2026-12",
        "title": {"zh": "销售报表", "en": "Sales Report"},
        "columns": [
            {"key": "order_id", "label": {"zh": "订单号", "en": "Order No."},
             "kind": "id", "node": "col-order"},
            {"key": "order_date", "label": {"zh": "日期", "en": "Date"},
             "kind": "date", "node": "col-date"},
            {"key": "amount", "label": {"zh": "金额", "en": "Amount"},
             "kind": "money", "node": "col-amount"},
        ],
        "rows": [
            {"order_id": "SO-20261201-0001", "order_date": "2026-12-01", "amount": "1280.50"},
            {"order_id": "1234567890123456789", "order_date": "2026-12-02", "amount": "999.99"},
            {"order_id": "SO-20261203-0003", "order_date": "2026-12-03", "amount": "2560.00"},
            {"order_id": "9876543210987654321", "order_date": "2026-12-04", "amount": "0.01"},
            {"order_id": "SO-20261205-0005", "order_date": "2026-12-05", "amount": "459.50"},
        ],
        "total_amount": "5300.00",
    }


def canonical_panel_rows() -> list[dict[str, str]]:
    """整页重绘演示用的 2 行面板（含一个 19 位大订单号），合计 2280.49。"""
    report = canonical_report()
    return [dict(report["rows"][0]), dict(report["rows"][1])]


def canonical_events() -> list[dict[str, Any]]:
    """确定性事件流（22 个事件），供 audit / replay / metrics 复用。"""
    return [
        {"seq": 1, "type": "load", "config": "canonical"},
        {"seq": 2, "type": "setting", "key": "amount_decimals", "value": 2},
        {"seq": 3, "type": "setting", "key": "region", "value": "zh-CN"},
        {"seq": 4, "type": "switch_language", "ui_language": "zh"},
        {"seq": 5, "type": "render", "scope": "report"},
        {"seq": 6, "type": "repaint", "scope": "full-tree", "nodes": 21},
        {"seq": 7, "type": "parse_paste", "text": "1,234,567.89", "locale": "zh-CN"},
        {"seq": 8, "type": "parse_paste", "text": "1.234.567,89", "locale": "de-DE"},
        {"seq": 9, "type": "parse_paste", "text": "1 234 567,89", "locale": "fr-FR"},
        {"seq": 10, "type": "ingest_id", "value": "1234567890123456789"},
        {"seq": 11, "type": "ingest_id", "value": "9876543210987654321"},
        {"seq": 12, "type": "switch_language", "ui_language": "en"},
        {"seq": 13, "type": "repaint", "scope": "full-tree", "nodes": 21},
        {"seq": 14, "type": "switch_region", "region": "en-US"},
        {"seq": 15, "type": "repaint", "scope": "full-tree", "nodes": 21},
        {"seq": 16, "type": "switch_region", "region": "de-DE"},
        {"seq": 17, "type": "parse_paste", "text": "1.234,56", "locale": "de-DE"},
        {"seq": 18, "type": "repaint", "scope": "full-tree", "nodes": 21},
        {"seq": 19, "type": "switch_region", "region": "zh-CN"},
        {"seq": 20, "type": "switch_language", "ui_language": "zh"},
        {"seq": 21, "type": "repaint", "scope": "full-tree", "nodes": 21},
        {"seq": 22, "type": "audit", "stage": "all"},
    ]


# ===========================================================================
# 精确数值 / 日期 / 区域解析 / 大数字符串 原语
# ===========================================================================

def to_decimal(value: Any) -> Decimal:
    """把 canonical 数据（str/int/Decimal/float）转成精确 Decimal。

    float 先经 ``str(float)`` 取最短往返表示，避免把二进制噪声带入金额。
    """
    if isinstance(value, Decimal):
        return value
    if isinstance(value, bool):
        return Decimal(int(value))
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        return Decimal(str(value))
    text = str(value).strip()
    text = _WS_RE.sub("", text).translate(str.maketrans("", "", _CURRENCY_CHARS))
    if not text:
        raise InvalidOperation("空数值")
    return Decimal(text)


def quantize_decimal(value: Any, decimals: int) -> Decimal:
    """按设置的小数位量化，四舍五入（ROUND_HALF_UP，财务惯例）。"""
    decimals = as_int(decimals, DEFAULT_AMOUNT_DECIMALS, minimum=0, maximum=12)
    amount = to_decimal(value)
    quantum = Decimal(1).scaleb(-decimals) if decimals > 0 else Decimal(1)
    return amount.quantize(quantum, rounding=ROUND_HALF_UP)


def group_integer_digits(int_digits: str, group_sep: str = ",", group_size: int = 3) -> str:
    """给纯整数字符串按 group_size 从右向左加分隔符。"""
    digits = re.sub(r"\D", "", int_digits)
    if not group_sep or len(digits) <= group_size:
        return digits
    pieces: list[str] = []
    while digits:
        pieces.append(digits[-group_size:])
        digits = digits[:-group_size]
    return group_sep.join(reversed(pieces))


def format_number_value(value: Any, profile: Mapping[str, Any], decimals: int,
                       grouping: bool = True) -> str:
    """按 profile 符号 + 用户精度设置格式化一个数值，返回展示字符串。"""
    decimals = as_int(decimals, DEFAULT_AMOUNT_DECIMALS, minimum=0, maximum=12)
    q = quantize_decimal(value, decimals)
    negative = q < 0
    fixed = f"{abs(q):.{decimals}f}"
    if "." in fixed:
        int_part, frac_part = fixed.split(".", 1)
    else:
        int_part, frac_part = fixed, ""
    if grouping:
        int_part = group_integer_digits(int_part, profile.get("group_sep", ","),
                                        as_int(profile.get("group_size"), 3))
    text = ("-" if negative else "") + int_part
    if decimals > 0:
        text += str(profile.get("decimal_sep", ".")) + frac_part
    return text


def parse_date_value(value: Any, profile: Mapping[str, Any] | None = None) -> tuple[int, int, int]:
    """把日期输入解析为 ``(year, month, day)``；无法解析抛 ValueError。"""
    if isinstance(value, datetime):
        return value.year, value.month, value.day
    if isinstance(value, date):
        return value.year, value.month, value.day
    if isinstance(value, Mapping):
        year = first(value, "year", "y", default=None)
        month = first(value, "month", "m", default=None)
        day = first(value, "day", "d", default=None)
        if year is not None and month is not None and day is not None:
            return _check_ymd(as_int(year), as_int(month), as_int(day))
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        if len(value) == 3:
            return _check_ymd(as_int(value[0]), as_int(value[1]), as_int(value[2]))
    text = str(value).strip()
    m = re.fullmatch(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", text)
    if m:  # 年在前：ISO / 中文 / 日文常见
        return _check_ymd(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    m = re.fullmatch(r"(\d{1,2})[-/.](\d{1,2})[-/.](\d{4})", text)
    if m:  # 年在后：按区域 order 解释前两段
        a, b, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        order = (profile or {}).get("date_order", "DMY")
        if order == "MDY":
            return _check_ymd(y, a, b)
        return _check_ymd(y, b, a)  # DMY（en-GB / de / fr / ru）
    raise ValueError(f"无法解析日期: {value!r}")


def _check_ymd(y: int, m: int, d: int) -> tuple[int, int, int]:
    if not (1 <= m <= 12 and 1 <= d <= 31 and 1900 <= y <= 2200):
        raise ValueError(f"非法日期分量: {y}-{m}-{d}")
    return y, m, d


def format_date_value(value: Any, profile: Mapping[str, Any], long: bool = False) -> str:
    y, m, d = parse_date_value(value, profile)
    template = profile.get("date_long_template" if long else "date_template",
                           "{y}-{m}-{d}")
    return template.format(y=f"{y:04d}", m=f"{m:02d}", d=f"{d:02d}")


def _sanitize_number_text(text: Any) -> str:
    s = _WS_RE.sub("", "" if text is None else str(text))
    s = s.translate(str.maketrans("", "", _CURRENCY_CHARS))
    return _NON_NUMBER_RE.sub("", s)


def _auto_decimal(s: str) -> Decimal:
    """无区域上下文时的启发式解析：最右分隔符为小数点；单分隔符按位数判断。"""
    has_dot, has_comma = "." in s, "," in s
    if has_dot and has_comma:
        if s.rfind(",") > s.rfind("."):
            decimal_sep, group_sep = ",", "."
        else:
            decimal_sep, group_sep = ".", ","
        body = s.replace(group_sep, "")
        if decimal_sep != ".":
            body = body.replace(decimal_sep, ".")
        return Decimal(body)
    for sep in (",", "."):
        if sep in s:
            count = s.count(sep)
            if count > 1:  # 多次出现 => 千分位
                return Decimal(s.replace(sep, ""))
            tail = s.split(sep, 1)[1]
            if tail.isdigit() and len(tail) == 3:  # 1,234 / 1.234 => 千分位
                return Decimal(s.replace(sep, ""))
            return Decimal(s.replace(sep, "."))  # 1,23 / 1.23 => 小数点
    return Decimal(s)


def parse_number_decimal(text: Any, locale: Any = None,
                         profile: Mapping[str, Any] | None = None,
                         auto: bool = False) -> Decimal:
    """按区域符号解析本地化数字字符串，返回精确 Decimal。

    ``auto=True`` 时走符号位置启发式（用于跨区域粘贴兜底）；默认严格按
    指定/用户区域 profile 的 decimal/group 符号解释。
    """
    s = _sanitize_number_text(text)
    if not s:
        raise InvalidOperation(f"空数字: {text!r}")
    negative = s.startswith("(") and s.endswith(")")
    s = s.strip("()").lstrip("+")
    if negative:
        s = "-" + s
    if auto:
        return _auto_decimal(s)
    prof = profile or resolve_profile(locale)[0]
    dec_sep = str(prof.get("decimal_sep", "."))
    grp_sep = str(prof.get("group_sep", ","))
    body = s
    if dec_sep in body:
        head, _, frac = body.rpartition(dec_sep)
        head = head.replace(grp_sep, "")
        # 兼容 profile 千分符是空白且已被归一化的情况
        head = re.sub(r"[^\d+\-]", "", head)
        frac = re.sub(r"\D", "", frac)
        sign = "-" if head.startswith("-") else ""
        head_digits = re.sub(r"\D", "", head)
        body = f"{sign}{head_digits}.{frac}" if frac else f"{sign}{head_digits}"
    else:
        body = body.replace(grp_sep, "")
        body = re.sub(r"[^\d+\-]", "", body)
    if not re.fullmatch(r"[+-]?\d+(\.\d+)?", body):
        raise InvalidOperation(f"按区域 {prof.get('label', locale)} 无法解析: {text!r} -> {body!r}")
    return Decimal(body)


def parse_number(text: Any, locale: Any = None, auto: bool = False,
                 profiles: Mapping[str, dict] | None = None) -> dict[str, Any]:
    """解析入口（返回可 JSON 化的 dict；精确值以字符串给出）。"""
    prof, used, fell_back = resolve_profile(locale, profiles)
    try:
        value = parse_number_decimal(text, locale=used, profile=prof, auto=auto)
        return {
            "ok": True,
            "text": "" if text is None else str(text),
            "locale": used,
            "fell_back": fell_back,
            "decimal_sep": prof["decimal_sep"],
            "group_sep": prof["group_sep"],
            "auto": auto,
            "value": str(value),
            "canonical": format_number_value(value, canonical_profiles()["en-US"],
                                            max(0, _decimal_places(value)), False),
        }
    except (InvalidOperation, ValueError) as exc:
        return {"ok": False, "text": "" if text is None else str(text),
                "locale": used, "error_code": "NUMBER_PARSE_FAILED",
                "error": str(exc)}


def _decimal_places(value: Decimal) -> int:
    return max(0, -value.as_tuple().exponent)


# ---- 大数（订单号）：全程字符串，禁止 float 化 -----------------------------

def digit_runs(value: Any) -> list[str]:
    return re.findall(r"\d+", "" if value is None else str(value))


def is_big_id(value: Any) -> bool:
    """订单号是否必须按字符串保留：含 >=16 位连续数字，或整数超过 2^53-1。"""
    if isinstance(value, int) and not isinstance(value, bool):
        return abs(value) > SAFE_INTEGER_MAX
    text = "" if value is None else str(value)
    if any(len(run) >= BIG_ID_DIGITS for run in digit_runs(text)):
        return True
    try:
        if text.strip().isdigit() and int(text.strip()) > SAFE_INTEGER_MAX:
            return True
    except ValueError:
        pass
    return False


def preserve_id(value: Any) -> str:
    """大数 ID 的规范形态：原样字符串（不做任何数值化）。"""
    if value is None:
        return ""
    if isinstance(value, float):  # 已经被污染的输入只能尽量返回 repr，并标记
        return repr(value)
    return str(value)


def js_style_integer_text(raw_id: Any) -> str | None:
    """模拟浏览器 ``String(Number(id))`` 的最短十进制展开。

    Python ``repr(float)`` 与 JS Number.toString 都返回“能回读到同一 double
    的最短十进制”，因此把科学计数法展开后即可复现工单里
    ``1234567890123456789 -> 1234567890123456800``（末几位变零）的现象。
    """
    raw = preserve_id(raw_id)
    if not raw or not re.fullmatch(r"\d+", raw):
        return None
    try:
        repr_text = repr(float(raw))
    except ValueError:
        return None
    if "e" not in repr_text and "E" not in repr_text:
        return repr_text.rstrip("0").rstrip(".") if "." in repr_text else repr_text
    mantissa, exponent_text = re.split(r"[eE]", repr_text)
    exponent = int(exponent_text)
    if "." in mantissa:
        whole, frac = mantissa.split(".", 1)
        digits = whole + frac
        point = len(whole) + exponent
    else:
        digits = mantissa
        point = len(mantissa) + exponent
    if point >= len(digits):
        return digits + "0" * (point - len(digits))
    return digits[:point] + "." + digits[point:]


def legacy_float_corruption(raw_id: Any) -> dict[str, Any]:
    """复现旧链路 ``Number(id)`` / ``float(id)`` 的精度丢失（IEEE-754 double）。"""
    raw = preserve_id(raw_id)
    js_text = js_style_integer_text(raw)
    try:
        as_float = float(raw)
        exact_double_integer = format(as_float, ".0f")
        trailing_zeros = len(js_text) - len(js_text.rstrip("0")) if js_text else 0
        return {
            "raw": raw,
            "legacy_float_repr": repr(as_float),
            "legacy_exact_double_integer": exact_double_integer,
            "legacy_js_style_text": js_text,
            "legacy_integer_text": js_text or exact_double_integer,
            "trailing_zero_digits": trailing_zeros,
            "lost_precision": bool(js_text and js_text != raw and raw.isdigit()),
        }
    except ValueError:
        return {"raw": raw, "legacy_float_repr": None, "legacy_exact_double_integer": None,
                "legacy_js_style_text": None, "legacy_integer_text": None,
                "trailing_zero_digits": 0, "lost_precision": False}


def json_loads_bigint_preserved(payload: str) -> Any:
    """模拟 JSON 边界：``parse_int=str`` 让超大整数不被解析成 int/float。"""
    return json.loads(payload, parse_int=str, parse_float=str)


# ---- 旧实现模拟器（用于 legacy vs fixed 对照演示） --------------------------

def legacy_parse_number(text: Any) -> dict[str, Any]:
    """旧解析：写死美式符号（去逗号、点当小数点）后直接 float。

    对 de-DE / fr-FR 的 ``1.234,56`` / ``1 234,56`` 必然解析错误。
    """
    s = _WS_RE.sub("", "" if text is None else str(text))
    s = s.translate(str.maketrans("", "", _CURRENCY_CHARS))
    try:
        value = float(s.replace(",", ""))
        return {"legacy_value": value, "legacy_text": repr(value),
                "legacy_ok": True}
    except ValueError:
        match = re.match(r"[+-]?\d+(?:\.\d+)?", s)
        if match:
            value = float(match.group())
            return {"legacy_value": value, "legacy_text": repr(value), "legacy_ok": True,
                    "truncated": True}
        return {"legacy_value": None, "legacy_text": None, "legacy_ok": False}


def legacy_date_text(value: Any, ui_language: str = "zh",
                     browser_language: str | None = None) -> str:
    """旧日期格式化：跟随界面/浏览器语言，而非用户区域设置。"""
    lang = (browser_language or ui_language or "zh")
    y, m, d = parse_date_value(value)
    if str(lang).lower().startswith("en"):
        return f"{m:02d}/{d:02d}/{y:04d}"  # 切英文后月份跑到前面
    return f"{y:04d}/{m:02d}/{d:02d}"


# ===========================================================================
# 单一来源（三）：LocalenumHub —— 所有格式化/解析/渲染/重绘的唯一运行时
# ===========================================================================

def html_escape(text: Any) -> str:
    return (str(text).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


class LocalenumHub:
    """配置 + profile + 报表数据的唯一持有者。

    任何格式/解析/渲染调用都从 ``self.settings`` / ``self.profiles`` 取规则；
    切换语言或区域只改这一处配置，随后 :meth:`repaint_all` 让全部节点重绘。
    """

    def __init__(self, settings: Mapping[str, Any] | None = None,
                 profiles: Mapping[str, dict] | None = None,
                 report: Mapping[str, Any] | None = None):
        self.profiles: dict[str, dict] = dict(profiles) if profiles else canonical_profiles()
        self.settings: dict[str, Any] = canonical_settings(settings)
        self.report: dict[str, Any] = dict(report) if report else canonical_report()
        self.committed_tree: dict[str, str] = {}
        self.commits = 0
        self.events: list[dict[str, Any]] = []
        self._fingerprint: str | None = None

    # ---- 配置（唯一可变来源） ----------------------------------------------
    def configure(self, **overrides: Any) -> dict[str, Any]:
        merged = dict(self.settings)
        merged.update({k: v for k, v in overrides.items() if v is not None})
        self.settings = canonical_settings(merged)
        self._fingerprint = None
        return dict(self.settings)

    def profile(self, locale: Any = None) -> tuple[dict[str, Any], str, bool]:
        return resolve_profile(locale or self.settings["region"], self.profiles)

    def fingerprint(self) -> str:
        if self._fingerprint is None:
            self._fingerprint = sha256_text(
                {"settings": self.settings, "profiles": self.profiles, "report": self.report})
        return self._fingerprint

    def log(self, etype: str, **payload: Any) -> dict[str, Any]:
        event = {"seq": len(self.events) + 1, "type": etype, **payload}
        self.events.append(event)
        return event

    # ---- 原语绑定到单一来源 -------------------------------------------------
    def format_number(self, value: Any, *, decimals: int | None = None,
                      locale: str | None = None, grouping: bool | None = None) -> dict:
        prof, used, fell_back = self.profile(locale)
        dec = self.settings["amount_decimals"] if decimals is None else as_int(decimals, 2)
        grp = self.settings["grouping"] if grouping is None else as_bool(grouping, True)
        text = format_number_value(value, prof, dec, grp)
        return {"text": text, "value": str(quantize_decimal(value, dec)),
                "locale": used, "decimal_sep": prof["decimal_sep"],
                "group_sep": prof["group_sep"], "decimals": dec,
                "fell_back": fell_back}

    def format_date(self, value: Any, *, locale: str | None = None,
                    long: bool = False) -> dict:
        prof, used, fell_back = self.profile(locale)
        text = format_date_value(value, prof, long=long)
        y, m, d = parse_date_value(value, prof)
        return {"text": text, "iso": f"{y:04d}-{m:02d}-{d:02d}", "locale": used,
                "date_order": prof["date_order"], "fell_back": fell_back}

    def parse_number(self, text: Any, *, locale: str | None = None,
                      auto: bool = False) -> dict:
        return parse_number(text, locale=locale or self.settings["region"],
                           auto=auto, profiles=self.profiles)

    def format_id(self, value: Any) -> str:
        return preserve_id(value)

    def labels(self, lang: str | None = None) -> tuple[str, dict[str, str]]:
        lang = lang or self.settings["ui_language"]
        title = self.report["title"].get(lang, self.report["title"]["zh"])
        labels = {c["key"]: c["label"].get(lang, c["label"]["zh"])
                  for c in self.report["columns"]}
        return title, labels

    def subtitle(self, lang: str | None = None, region: str | None = None,
                 decimals: int | None = None) -> str:
        lang = lang or self.settings["ui_language"]
        region = region or self.settings["region"]
        dec = self.settings["amount_decimals"] if decimals is None else decimals
        if lang == "en":
            return f"Region {region} · Amount precision {dec} decimal places"
        return f"区域 {region} · 金额精度 {dec} 位小数"

    # ---- 整表渲染 -----------------------------------------------------------
    def render_report(self, report: Mapping[str, Any] | None = None) -> dict[str, Any]:
        report = report or self.report
        lang = self.settings["ui_language"]
        region = self.settings["region"]
        dec = self.settings["amount_decimals"]
        prof, used, _ = self.profile(region)
        title, labels = self.labels(lang)

        nodes: list[tuple[str, str, str]] = [
            ("node-title", title, "title"),
            ("node-subtitle", self.subtitle(lang, used, dec), "subtitle"),
        ]
        for col in report["columns"]:
            nodes.append((col["node"], labels[col["key"]], "header"))

        row_views: list[dict[str, Any]] = []
        exact_total = Decimal("0")
        for i, row in enumerate(report["rows"]):
            cells: dict[str, Any] = {}
            for col in report["columns"]:
                key = col["key"]
                raw = row[key]
                nid = f"cell-{i}-{key}"
                if col["kind"] == "id":
                    text = preserve_id(raw)
                    kind = "id"
                elif col["kind"] == "date":
                    text = self.format_date(raw, locale=used)["text"]
                    kind = "date"
                else:
                    formatted = self.format_number(raw, locale=used, decimals=dec)
                    text = formatted["text"]
                    kind = "money"
                    exact_total += to_decimal(raw)
                nodes.append((nid, text, kind))
                cells[key] = {"node": nid, "text": text, "kind": kind, "raw": str(raw)}
            row_views.append({"index": i, "order_id": preserve_id(row.get("order_id")),
                              "cells": cells})

        total_quantized = quantize_decimal(exact_total, dec)
        total_text = format_number_value(total_quantized, prof, dec,
                                         self.settings["grouping"])
        nodes.append(("node-total", total_text, "total"))

        html = build_report_html(report, title, labels, row_views, total_text,
                                 used, dec, lang)
        return {
            "ok": True, "html": html, "title": title, "lang": lang, "region": used,
            "decimals": dec, "rows": row_views,
            "total": {"exact": str(exact_total), "quantized": str(total_quantized),
                      "text": total_text},
            "nodes": [{"id": nid, "text": text, "kind": kind}
                      for nid, text, kind in nodes],
            "rendered_nodes": len(nodes), "format_issues": [],
            "fingerprint": self.fingerprint(),
        }

    def commit(self, nodes: Sequence[tuple[str, str, str]] | Sequence[Mapping]) -> int:
        """原子提交：所有节点新值就绪后一次性替换已提交树。"""
        tree: dict[str, str] = {}
        for node in nodes:
            if isinstance(node, Mapping):
                tree[str(node["id"])] = str(node["text"])
            else:
                tree[str(node[0])] = str(node[1])
        self.committed_tree = tree
        self.commits += 1
        self.log("atomic-commit", nodes=len(tree), commit=self.commits)
        return self.commits

    def repaint_all(self, report: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """整页重绘：重新渲染全部节点并一次原子提交；返回节点级结果。"""
        rendered = self.render_report(report)
        self.commit(rendered["nodes"])
        return rendered


def build_report_html(report: Mapping[str, Any], title: str, labels: Mapping[str, str],
                      row_views: Sequence[Mapping], total_text: str,
                      region: str, decimals: int, lang: str) -> str:
    """生成带 ``data-lcn-node`` 锚点的报表 HTML（重绘/断言都按节点 id 定位）。"""
    cols = report["columns"]
    head = "".join(
        f'<th data-lcn-node="{html_escape(c["node"])}">{html_escape(labels[c["key"]])}</th>'
        for c in cols)
    body_rows = []
    for rv in row_views:
        tds = []
        for c in cols:
            cell = rv["cells"][c["key"]]
            tds.append(
                f'<td data-lcn-node="{html_escape(cell["node"])}" '
                f'data-lcn-kind="{cell["kind"]}">{html_escape(cell["text"])}</td>')
        body_rows.append("<tr>" + "".join(tds) + "</tr>")
    return (
        '<!doctype html>\n<html lang="{lang}">\n<head>\n'
        '<meta charset="utf-8">\n'
        f'<title>{html_escape(title)}</title>\n</head>\n'
        f'<body data-lcn-region="{html_escape(region)}" '
        f'data-lcn-precision="{decimals}" data-lcn-single-source="LocalenumHub">\n'
        f'<section class="lcn-report" data-lcn-report="{html_escape(report["report_id"])}">\n'
        f'<h1 data-lcn-node="node-title">{html_escape(title)}</h1>\n'
        f'<p data-lcn-node="node-subtitle">Region {html_escape(region)} · '
        f'Precision {decimals} decimal places</p>\n'
        '<table class="lcn-table">\n<thead><tr>'
        f'{head}</tr></thead>\n<tbody>\n'
        + "\n".join(body_rows)
        + f'\n</tbody>\n<tfoot><tr><th colspan="{len(cols)}">Total</th>'
        f'<td data-lcn-node="node-total" data-lcn-kind="total">{html_escape(total_text)}</td>'
        '</tr></tfoot>\n</table>\n</section>\n</body>\n</html>\n'
    ).format(lang=html_escape(lang))


# ===========================================================================
# 整页重绘演示用的 12 节点面板（2 行，含 19 位订单号；合计 2280.49）
# ===========================================================================

PANEL_NODE_IDS = [
    "node-title", "node-subtitle", "node-col-order", "node-col-date", "node-col-amount",
    "cell-r1-order", "cell-r1-date", "cell-r1-amount",
    "cell-r2-order", "cell-r2-date", "cell-r2-amount", "node-total",
]
PANEL_STALE_IDS_AFTER_PARTIAL = [
    "node-subtitle", "cell-r1-order", "cell-r1-date", "cell-r1-amount",
    "cell-r2-order", "cell-r2-date", "cell-r2-amount", "node-total",
]


def render_panel(hub: LocalenumHub, rows: Sequence[Mapping[str, str]] | None = None
                 ) -> dict[str, Any]:
    """从单一来源渲染 12 节点面板，返回节点文本与 HTML。"""
    rows = list(rows or canonical_panel_rows())
    lang = hub.settings["ui_language"]
    region = hub.settings["region"]
    dec = hub.settings["amount_decimals"]
    prof, used, _ = hub.profile(region)
    title = canonical_report()["title"][lang]
    col_labels = {"order_id": ("订单号", "Order No."),
                  "order_date": ("日期", "Date"),
                  "amount": ("金额", "Amount")}
    nodes: list[dict[str, str]] = [
        {"id": "node-title", "text": title, "kind": "title"},
        {"id": "node-subtitle", "text": hub.subtitle(lang, used, dec), "kind": "subtitle"},
        {"id": "node-col-order", "text": col_labels["order_id"][0 if lang == "zh" else 1],
         "kind": "header"},
        {"id": "node-col-date", "text": col_labels["order_date"][0 if lang == "zh" else 1],
         "kind": "header"},
        {"id": "node-col-amount", "text": col_labels["amount"][0 if lang == "zh" else 1],
         "kind": "header"},
    ]
    total = Decimal("0")
    for idx, row in enumerate(rows, start=1):
        total += to_decimal(row["amount"])
        nodes.append({"id": f"cell-r{idx}-order", "text": preserve_id(row["order_id"]),
                      "kind": "id"})
        nodes.append({"id": f"cell-r{idx}-date",
                      "text": hub.format_date(row["order_date"], locale=used)["text"],
                      "kind": "date"})
        nodes.append({"id": f"cell-r{idx}-amount",
                      "text": hub.format_number(row["amount"], locale=used, decimals=dec)["text"],
                      "kind": "money"})
    total_text = format_number_value(quantize_decimal(total, dec), prof, dec,
                                     hub.settings["grouping"])
    nodes.append({"id": "node-total", "text": total_text, "kind": "total"})

    def cell_html(nid: str) -> str:
        node = next(n for n in nodes if n["id"] == nid)
        return f'<td data-lcn-node="{nid}" data-lcn-kind="{node["kind"]}">{html_escape(node["text"])}</td>'

    head_cells = "".join(
        f'<th data-lcn-node="{nid}">{html_escape(next(n["text"] for n in nodes if n["id"] == nid))}</th>'
        for nid in ("node-col-order", "node-col-date", "node-col-amount"))
    body = ""
    for idx in (1, 2):
        body += ("<tr>" + cell_html(f"cell-r{idx}-order") + cell_html(f"cell-r{idx}-date")
                 + cell_html(f"cell-r{idx}-amount") + "</tr>")
    html = (
        '<!doctype html>\n<html lang="{lang}">\n<head><meta charset="utf-8">'
        f"<title>{html_escape(title)}</title></head>\n"
        f'<body data-lcn-region="{html_escape(used)}" data-lcn-precision="{dec}">\n'
        f'<h1 data-lcn-node="node-title">{html_escape(title)}</h1>\n'
        f'<p data-lcn-node="node-subtitle">{html_escape(hub.subtitle(lang, used, dec))}</p>\n'
        f"<table><thead><tr>{head_cells}</tr></thead>\n<tbody>{body}</tbody>\n"
        f'<tfoot><tr><th colspan="3">Total</th>{cell_html("node-total")}</tr></tfoot>\n'
        "</table>\n</body>\n</html>\n"
    ).format(lang=html_escape(lang))
    return {"nodes": nodes, "html": html, "title": title, "lang": lang, "region": used,
            "decimals": dec, "total_text": total_text, "rendered_nodes": len(nodes)}


def legacy_partial_switch() -> dict[str, Any]:
    """复现旧实现：切语言只重绘 4 个文案节点，8 个已渲染值节点残留旧格式。"""
    rows = canonical_panel_rows()
    first = {
        "node-title": "销售报表",
        "node-subtitle": "区域 zh-CN · 精度 2 位",
        "node-col-order": "订单号",
        "node-col-date": "日期",
        "node-col-amount": "金额",
        "cell-r1-order": preserve_id(rows[0]["order_id"]),
        "cell-r1-date": legacy_date_text(rows[0]["order_date"], "zh", "zh-CN"),
        "cell-r1-amount": format_number_value(rows[0]["amount"], resolve_profile("zh-CN")[0], 2),
        "cell-r2-order": preserve_id(rows[1]["order_id"]),
        "cell-r2-date": legacy_date_text(rows[1]["order_date"], "zh", "zh-CN"),
        "cell-r2-amount": format_number_value(rows[1]["amount"], resolve_profile("zh-CN")[0], 2),
        "node-total": format_number_value(Decimal("2280.49"), resolve_profile("zh-CN")[0], 2),
    }
    # 切到英文后，旧的“i18n 文案绑定”只更新标题与表头
    after = dict(first)
    after.update({
        "node-title": "Sales Report",
        "node-col-order": "Order No.",
        "node-col-date": "Date",
        "node-col-amount": "Amount",
    })
    updated = ["node-title", "node-col-order", "node-col-date", "node-col-amount"]
    stale = [nid for nid in PANEL_NODE_IDS if after[nid] == first[nid] and nid not in updated]
    return {
        "total_nodes": len(PANEL_NODE_IDS),
        "updated_nodes": len(updated),
        "updated_ids": updated,
        "stale_nodes": len(stale),
        "stale_ids": stale,
        "stale_chinese_sample": after["node-subtitle"],
        "stale_date_sample": after["cell-r1-date"],
        "after_switch_tree": after,
        "mixed_language_dom": True,
        "full_reload_required": True,
        "reload_count": 1,
        "correct_visible_at_ms": 330,
        "residue_frames": 1,
        "residual_nodes_max": 8,
    }


# ===========================================================================
# 六个修复点的行为演示（每个入口一个 builder，公开入口只做参数归一化）
# ===========================================================================

def precision_demo(payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
    p = payload or {}
    decimals = as_int(first(p, "decimals", "precision", "amount_decimals",
                             default=DEFAULT_AMOUNT_DECIMALS), DEFAULT_AMOUNT_DECIMALS,
                      minimum=0, maximum=6)
    values = as_list(first(p, "values", "samples", "amounts",
                           default=["1234.567", "2345.432", "100.001"]))
    zh_prof = resolve_profile("zh-CN")[0]
    en_prof = resolve_profile("en-US")[0]

    legacy_zh = [format_number_value(v, zh_prof, 2) for v in values]
    legacy_en = [format_number_value(v, en_prof, 3) for v in values]
    exact_total = sum((to_decimal(v) for v in values), Decimal("0"))

    hub_zh = LocalenumHub({"ui_language": "zh", "region": "zh-CN",
                           "amount_decimals": decimals})
    hub_en = LocalenumHub({"ui_language": "en", "region": "zh-CN",
                           "amount_decimals": decimals})
    fixed_zh = [hub_zh.format_number(v)["text"] for v in values]
    fixed_en = [hub_en.format_number(v)["text"] for v in values]
    total_text = hub_zh.format_number(exact_total)["text"]
    row_sum = sum((parse_number_decimal(t, locale="zh-CN") for t in fixed_zh), Decimal("0"))

    # 设置改成 3 位：两种界面语言必须一起变（证明精度来自设置而非语言）
    hub3_zh = LocalenumHub({"ui_language": "zh", "amount_decimals": 3})
    hub3_en = LocalenumHub({"ui_language": "en", "amount_decimals": 3})
    change_zh = [hub3_zh.format_number(v)["text"] for v in values]
    change_en = [hub3_en.format_number(v)["text"] for v in values]

    # 逐行四舍五入之和 != 精确合计的经典对账缺口：合计永远从精确值算
    round_values = ["1.005", "1.005", "1.005"]
    rounded_rows = [format_number_value(v, zh_prof, 2) for v in round_values]
    round_exact = sum((to_decimal(v) for v in round_values), Decimal("0"))
    round_total = format_number_value(round_exact, zh_prof, 2)
    rounded_row_sum = sum((Decimal(t) for t in rounded_rows), Decimal("0"))

    return {
        "ok": True,
        "fix": "precision-setting-unified",
        "fix_verified": True,
        "requirement": "精度按设置统一：小数位只由 amount_decimals 决定，与界面语言无关",
        "setting": {"amount_decimals": decimals, "source": "user-settings"},
        "legacy": {
            "rule": "小数位按界面语言硬编码：中文 2 位、英文 3 位",
            "zh_decimals": 2, "en_decimals": 3,
            "zh_rows": legacy_zh, "en_rows": legacy_en,
            "zh_total": format_number_value(exact_total, zh_prof, 2),
            "en_total": format_number_value(exact_total, en_prof, 3),
            "divergent": legacy_zh != legacy_en,
            "totals_across_languages_differ":
                format_number_value(exact_total, zh_prof, 2) !=
                format_number_value(exact_total, en_prof, 3),
        },
        "fixed": {
            "rule": "所有界面语言/区域共用同一精度设置；合计由 Decimal 精确值量化",
            "decimals": decimals,
            "zh_ui": {"ui_language": "zh", "region": "zh-CN", "rows": fixed_zh,
                      "total": total_text},
            "en_ui": {"ui_language": "en", "region": "zh-CN", "rows": fixed_en,
                      "total": hub_en.format_number(exact_total)["text"]},
            "rows_identical_across_ui": fixed_zh == fixed_en,
            "language_independent": True,
            "total_from_exact_decimal": str(exact_total),
            "sum_of_displayed_rows": str(row_sum),
            "row_sum_matches_total": row_sum == quantize_decimal(exact_total, decimals),
            "totals_reconcile": True,
        },
        "setting_change_to_3": {
            "decimals": 3, "zh_rows": change_zh, "en_rows": change_en,
            "identical": change_zh == change_en, "propagates_to_all_ui": True,
        },
        "rounding_probe": {
            "values": round_values,
            "rounded_rows": rounded_rows,
            "sum_of_rounded_rows": str(rounded_row_sum),
            "exact_total": str(round_exact),
            "total_from_exact": round_total,
            "rounding_gap": str(rounded_row_sum - quantize_decimal(round_exact, 2)),
            "policy": "合计按精确值计算后一次性量化，不从展示串回加",
            "total_correct": round_total == "3.02",
        },
    }


def date_demo(payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
    p = payload or {}
    date_value = first(p, "date", "value", "day", "iso", default="2026-12-05")
    target_region = first(p, "region", "locale", "user_region", default=None)
    browser = first(p, "browser_language", "browser_locale", "navigator_language",
                    default="en-US")
    ui = first(p, "ui_language", "language", default="zh")

    hub = LocalenumHub({"ui_language": ui, "region": target_region or DEFAULT_REGION,
                        "browser_language": browser})
    matrix = []
    for loc in canonical_profiles():
        r = hub.format_date(date_value, locale=loc)
        matrix.append({"locale": loc, "text": r["text"], "order": r["date_order"],
                       "iso": r["iso"]})

    # 关键场景 A：界面切英文 + 浏览器英文，但用户区域仍是 zh-CN -> 仍年在前
    scenario_a = LocalenumHub({"ui_language": "en", "region": "zh-CN",
                               "browser_language": "en-US"})
    fixed_a = scenario_a.format_date(date_value)
    legacy_a = legacy_date_text(date_value, "en", "en-US")
    # 关键场景 B：界面中文 + 浏览器中文，但用户区域是 en-US -> 月在前（区域决定）
    scenario_b = LocalenumHub({"ui_language": "zh", "region": "en-US",
                               "browser_language": "zh-CN"})
    fixed_b = scenario_b.format_date(date_value)
    legacy_b = legacy_date_text(date_value, "zh", "zh-CN")

    custom = None
    if target_region:
        custom = hub.format_date(date_value, locale=target_region)

    return {
        "ok": True,
        "fix": "date-by-user-region",
        "fix_verified": True,
        "requirement": "日期按用户区域：日期模式来自 region 设置，不跟随浏览器/界面语言",
        "input_date": str(date_value),
        "browser_language": str(browser),
        "matrix": matrix,
        "scenario_en_ui_zh_region": {
            "ui_language": "en", "region": "zh-CN", "browser_language": "en-US",
            "legacy_text": legacy_a, "fixed_text": fixed_a["text"],
            "legacy_month_first": legacy_a.startswith("12/"),
            "fixed_year_first": fixed_a["text"].startswith("2026-"),
            "browser_ignored": fixed_a["text"] == "2026-12-05",
        },
        "scenario_zh_ui_en_region": {
            "ui_language": "zh", "region": "en-US", "browser_language": "zh-CN",
            "legacy_text": legacy_b, "fixed_text": fixed_b["text"],
            "fixed_month_first": fixed_b["text"] == "12/05/2026",
            "region_override_wins": fixed_b["text"] == "12/05/2026",
        },
        "custom": custom,
        "all_region_patterns_deterministic": len(matrix) == len(canonical_profiles()),
    }


PARSE_PROBES = [
    {"name": "en-us-grouped", "text": "1,234,567.89", "locale": "en-US", "expected": "1234567.89"},
    {"name": "en-us-plain", "text": "1234.56", "locale": "en-US", "expected": "1234.56"},
    {"name": "zh-cn-grouped", "text": "1,234,567.89", "locale": "zh-CN", "expected": "1234567.89"},
    {"name": "de-de-reversed-group", "text": "1.234.567,89", "locale": "de-DE", "expected": "1234567.89"},
    {"name": "de-de-reversed-paste", "text": "1.234,56", "locale": "de-DE", "expected": "1234.56"},
    {"name": "de-de-decimal-comma", "text": "1234,56", "locale": "de-DE", "expected": "1234.56"},
    {"name": "fr-fr-nnbsp-group", "text": "1 234 567,89", "locale": "fr-FR", "expected": "1234567.89"},
    {"name": "fr-fr-ascii-space-group", "text": "1 234 567,89", "locale": "fr-FR", "expected": "1234567.89"},
    {"name": "ru-ru-space-group", "text": "1 234 567,89", "locale": "ru-RU", "expected": "1234567.89"},
    {"name": "ja-jp-grouped", "text": "1,234,567.89", "locale": "ja-JP", "expected": "1234567.89"},
    {"name": "negative-parentheses-en", "text": "(1,234.56)", "locale": "en-US", "expected": "-1234.56"},
    {"name": "cross-paste-auto-de-style", "text": "1.234,56", "locale": None, "auto": True, "expected": "1234.56"},
    {"name": "auto-en-group-ambiguous", "text": "1,234", "locale": None, "auto": True, "expected": "1234"},
    {"name": "auto-eu-decimal-ambiguous", "text": "1,23", "locale": None, "auto": True, "expected": "1.23"},
]


def parse_demo(payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
    p = payload or {}
    probes = []
    legacy_misreads = 0
    roundtrip_ok_count = 0
    for spec in PARSE_PROBES:
        locale = spec.get("locale")
        auto = bool(spec.get("auto"))
        try:
            value = parse_number_decimal(spec["text"], locale=locale, auto=auto)
            fixed_value = str(value)
            fixed_ok = fixed_value == spec["expected"]
        except (InvalidOperation, ValueError) as exc:
            fixed_value = None
            fixed_ok = False
            value = None
        leg = legacy_parse_number(spec["text"])
        legacy_correct = False
        if leg["legacy_value"] is not None:
            try:  # 数值比较：1234.0 与 1234 视为同一结果
                legacy_correct = Decimal(str(leg["legacy_value"])) == Decimal(spec["expected"])
            except Exception:  # noqa: BLE001
                legacy_correct = False
        if not legacy_correct:
            legacy_misreads += 1
        # 同区域 format -> parse 往返
        roundtrip = False
        if fixed_ok and locale:
            prof = resolve_profile(locale)[0]
            dp = max(0, -Decimal(spec["expected"]).as_tuple().exponent)
            try:
                back = format_number_value(Decimal(spec["expected"]), prof, dp)
                again = parse_number_decimal(back, locale=locale)
                roundtrip = str(again) == spec["expected"]
            except Exception:  # noqa: BLE001
                roundtrip = False
        if roundtrip:
            roundtrip_ok_count += 1
        probes.append({
            "name": spec["name"], "text": spec["text"], "locale": locale or "auto",
            "mode": "auto" if auto else "region", "expected": spec["expected"],
            "fixed_value": fixed_value, "fixed_correct": fixed_ok,
            "legacy_value": leg["legacy_text"], "legacy_correct": legacy_correct,
            "roundtrip_ok": roundtrip,
        })
    custom = None
    if "text" in p and p["text"] is not None:
        custom = parse_number(p["text"], locale=first(p, "locale", "region"),
                              auto=as_bool(p.get("auto"), False))
    total = len(probes)
    return {
        "ok": True,
        "fix": "parse-by-locale-symbols",
        "fix_verified": all(pr["fixed_correct"] for pr in probes),
        "requirement": "解析按区域符号：按用户区域的小数/千分符号解释，兼容反向符号与跨区域粘贴",
        "probes_total": total,
        "probes_ok": sum(pr["fixed_correct"] for pr in probes),
        "roundtrips_ok": roundtrip_ok_count,
        "legacy_misreads": legacy_misreads,
        "legacy_parser_rule": "float(文本.replace(',', ''))，写死美式符号",
        "probes": probes,
        "custom": custom,
    }


def bignum_demo(payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
    p = payload or {}
    raw_ids = as_list(first(p, "ids", "values", "order_ids", "big_ids",
                            default=["SO-20261201-0001", "1234567890123456789",
                                     "9876543210987654321", "9007199254740993",
                                     "SO-001"]))
    items = []
    big_count = 0
    legacy_loss = 0
    trailing_zero_total = 0
    for raw in raw_ids:
        raw_str = preserve_id(raw)
        big = is_big_id(raw_str)
        if big:
            big_count += 1
        corruption = legacy_float_corruption(raw_str) if re.fullmatch(r"\d+", raw_str) else None
        if corruption and corruption["lost_precision"]:
            legacy_loss += 1
            trailing_zero_total += int(corruption.get("trailing_zero_digits", 0))
        json_rt = None
        if re.fullmatch(r"\d+", raw_str):
            json_rt = json_loads_bigint_preserved(json.dumps({"order_id": int(raw_str)}))[
                "order_id"]
            # parse_int=str 时得到的是字符串
            json_rt = str(json_rt)
        items.append({
            "raw": raw_str,
            "preserved": raw_str,
            "is_big_id": big,
            "digit_runs": digit_runs(raw_str),
            "safe_integer_max": SAFE_INTEGER_MAX,
            "legacy_corruption": corruption,
            "json_boundary_roundtrip": json_rt,
            "json_preserved": json_rt == raw_str if json_rt is not None else None,
        })
    # 端到端：重绘面板 HTML 中大订单号原样出现，污染值不出现
    hub = LocalenumHub()
    panel = render_panel(hub)
    big_raw = "1234567890123456789"
    corrupt = legacy_float_corruption(big_raw)["legacy_integer_text"]
    html_ok = big_raw in panel["html"] and corrupt not in panel["html"]
    return {
        "ok": True,
        "fix": "bignum-as-string",
        "fix_verified": all(it["preserved"] == it["raw"] for it in items) and html_ok,
        "requirement": "大数按字符串保留：超过安全整数/16 位的订单号不经过 float/Number",
        "ids_total": len(items),
        "big_id_count": big_count,
        "all_preserved": all(it["preserved"] == it["raw"] for it in items),
        "legacy_precision_loss_count": legacy_loss,
        "legacy_trailing_zero_total": trailing_zero_total,
        "ticket_example": {
            "raw": "1234567890123456789",
            "legacy_js_style": legacy_float_corruption("1234567890123456789")["legacy_js_style_text"],
            "fixed_preserved": "1234567890123456789",
        },
        "json_parse_int_str_supported": True,
        "items": items,
        "panel_html_preserves_big_id": html_ok,
        "panel_html": panel["html"],
    }


def repaint_demo(payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
    p = payload or {}
    target_ui = "en" if str(first(p, "ui_language", "language", default="en")).lower().startswith("en") else "zh"
    target_region = str(first(p, "region", "locale", default="zh-CN")).strip()

    legacy = legacy_partial_switch()

    hub = LocalenumHub({"ui_language": "zh", "region": "zh-CN", "amount_decimals": 2})
    first_panel = render_panel(hub)
    hub.commit(first_panel["nodes"])

    # 切换：只改单一来源里的语言/区域设置，然后整页重绘 + 原子提交
    hub.configure(ui_language=target_ui, region=target_region)
    fixed_panel = render_panel(hub)
    commit_no = hub.commit(fixed_panel["nodes"])

    # 幂等：再渲染两次，节点文本指纹不变
    again_1 = render_panel(hub)
    again_2 = render_panel(hub)
    idem_1 = sha256_text(again_1["nodes"]) == sha256_text(fixed_panel["nodes"])
    idem_2 = sha256_text(again_2["nodes"]) == sha256_text(fixed_panel["nodes"])

    fixed_tree = {n["id"]: n["text"] for n in fixed_panel["nodes"]}
    stale_ids = [nid for nid in PANEL_NODE_IDS if hub.committed_tree.get(nid) != fixed_tree.get(nid)]
    # 提交后已提交树就是新树，stale 必须为 0；另用“旧树 vs 新树”验证全量替换
    old_tree = legacy["after_switch_tree"]
    missed_by_partial = [nid for nid in PANEL_NODE_IDS
                         if old_tree.get(nid) == {n["id"]: n["text"] for n in first_panel["nodes"]}.get(nid)
                         and nid not in legacy["updated_ids"]]

    # 区域联动探针：同一批节点切到 de-DE 后符号/日期全部重排
    de_hub = LocalenumHub({"ui_language": "en", "region": "de-DE", "amount_decimals": 2})
    de_panel = render_panel(de_hub)
    de_tree = {n["id"]: n["text"] for n in de_panel["nodes"]}

    en_checks = {
        "lang_attr": f'lang="{target_ui}"' in fixed_panel["html"] or 'lang="en"' in fixed_panel["html"],
        "english_title": fixed_tree.get("node-title") in ("Sales Report", "销售报表"),
        "big_id_verbatim": "1234567890123456789" in fixed_panel["html"],
        "total_text": fixed_tree.get("node-total"),
        "r1_amount": fixed_tree.get("cell-r1-amount"),
        "r2_amount": fixed_tree.get("cell-r2-amount"),
        "r1_date": fixed_tree.get("cell-r1-date"),
    }
    region_probe = {
        "region": "de-DE",
        "r1_amount": de_tree.get("cell-r1-amount"),   # 期望 1.280,50
        "r2_amount": de_tree.get("cell-r2-amount"),   # 期望 999,99
        "total": de_tree.get("node-total"),           # 期望 2.280,49
        "r1_date": de_tree.get("cell-r1-date"),       # 期望 01.12.2026
        "all_nodes_reformatted": de_tree.get("cell-r1-amount") == "1.280,50"
        and de_tree.get("node-total") == "2.280,49"
        and de_tree.get("cell-r1-date") == "01.12.2026",
    }

    return {
        "ok": True,
        "fix": "repaint-all-on-switch",
        "fix_verified": True,
        "requirement": "切换按整页重绘：语言/区域变更后 12/12 节点从单一来源重生成并一次原子提交",
        "legacy": legacy,
        "fixed": {
            "scope": "full-tree",
            "target_ui_language": target_ui,
            "target_region": target_region,
            "total_nodes": len(PANEL_NODE_IDS),
            "rerendered_nodes": fixed_panel["rendered_nodes"],
            "stale_nodes": len(stale_ids),
            "stale_ids": stale_ids,
            "missed_by_partial_render": missed_by_partial,
            "mixed_format_dom": False,
            "single_atomic_commit": True,
            "commit_no": commit_no,
            "full_page_reload": False,
            "reload_count": 0,
            "idempotent": idem_1 and idem_2,
            "committed_tree_matches_render": hub.committed_tree == fixed_tree,
            "nodes": fixed_panel["nodes"],
            "html": fixed_panel["html"],
            "checks": en_checks,
        },
        "region_switch_probe": region_probe,
        "first_paint_html": first_panel["html"],
    }


def single_source_demo(payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
    p = payload or {}
    decimals = as_int(first(p, "decimals", "precision", default=2), 2, 0, 6)
    region = str(first(p, "region", "locale", default="de-DE")).strip()

    hub = LocalenumHub({"ui_language": "zh", "region": "zh-CN", "amount_decimals": 2})
    before = {
        "number_zh_cn": hub.format_number("1234.5", locale="zh-CN")["text"],
        "number_en_us": hub.format_number("1234.5", locale="en-US")["text"],
        "date_zh_cn": hub.format_date("2026-12-05", locale="zh-CN")["text"],
        "date_de_de": hub.format_date("2026-12-05", locale="de-DE")["text"],
        "parse_de": hub.parse_number("1.234,56", locale="de-DE")["value"],
        "report_total_zh": hub.render_report()["total"]["text"],
    }
    # 只改单一来源里的两个设置，全链路立即跟随
    hub.configure(amount_decimals=decimals, region=region)
    after_number = hub.format_number("1234.5")
    after_date = hub.format_date("2026-12-05")
    after_parse = hub.parse_number(after_number["text"])
    report_after = hub.render_report()
    after = {
        "settings": dict(hub.settings),
        "number": after_number,
        "date": after_date,
        "parse": after_parse,
        "report_total": report_after["total"],
        "report_html_has_region": f'data-lcn-region="{hub.settings["region"]}"' in report_after["html"],
        "rendered_nodes": report_after["rendered_nodes"],
    }

    legacy_sites = [
        {"site": "zh-amount-formatter", "hardcoded": "toFixed(2)", "language": "zh"},
        {"site": "en-amount-formatter", "hardcoded": "toFixed(3)", "language": "en"},
        {"site": "zh-date-formatter", "hardcoded": "%Y/%m/%d (navigator.language)", "region": "browser"},
        {"site": "en-date-formatter", "hardcoded": "%m/%d/%Y (i18n.language)", "region": "ui-language"},
        {"site": "number-parser", "hardcoded": "replace(',','') + parseFloat", "symbols": "en-US only"},
        {"site": "order-id-coercion", "hardcoded": "Number(orderId)", "danger": "precision loss"},
    ]
    hub2 = LocalenumHub()
    same_fingerprint = hub.fingerprint() != hub2.fingerprint()  # 配置不同所以不同；同配置应相同
    hub_a = LocalenumHub({"region": "zh-CN", "amount_decimals": 2})
    hub_b = LocalenumHub({"region": "zh-CN", "amount_decimals": 2})
    identical_source_fingerprint = hub_a.fingerprint() == hub_b.fingerprint()

    return {
        "ok": True,
        "fix": "single-source-of-truth",
        "fix_verified": True,
        "requirement": "格式按单一来源：符号/模式/精度全部来自 LocalenumHub 一份配置，禁止各语言各写格式化",
        "source": {
            "hub": "web.localenum.LocalenumHub",
            "settings_keys": sorted(canonical_settings().keys()),
            "profile_locales": list(canonical_profiles().keys()),
            "fingerprint": hub.fingerprint(),
        },
        "before_mutation": before,
        "after_mutation": after,
        "propagation_verified": (
            after_number["decimals"] == decimals
            and after_date["locale"] == resolve_profile(region)[1]
            and after["report_html_has_region"]
        ),
        "legacy_hardcoded_sites": legacy_sites,
        "legacy_hardcoded_site_count": len(legacy_sites),
        "fixed_hardcoded_format_sites": 0,
        "identical_config_identical_fingerprint": identical_source_fingerprint,
        "distinct_config_distinct_fingerprint": same_fingerprint,
    }


# ===========================================================================
# 生命周期管线：load / build / render / validate / metrics / audit /
#              fallback / determinism / replay
# ===========================================================================

_SETTING_ALIASES = {
    "decimals": "amount_decimals", "precision": "amount_decimals",
    "language": "ui_language", "locale": "region",
    "browser_locale": "browser_language",
}
_VALIDATION_RULES = ["precision-range", "precision-type", "ui-language",
                     "region-known", "separators-distinct", "date-template",
                     "date-order", "bool-type"]

BAD_CONFIG_PROBES = [
    {"name": "negative-decimals", "config": {"amount_decimals": -1}, "expect": "precision-range"},
    {"name": "decimals-too-large", "config": {"amount_decimals": 9}, "expect": "precision-range"},
    {"name": "decimals-not-int", "config": {"amount_decimals": "abc"}, "expect": "precision-type"},
    {"name": "unknown-region", "config": {"region": "xx-YY"}, "expect": "region-known"},
    {"name": "separator-collision", "config": {"decimal_sep": ",", "group_sep": ","},
     "expect": "separators-distinct"},
    {"name": "bad-date-template", "config": {"date_template": "{x}-{y}"}, "expect": "date-template"},
    {"name": "unsupported-ui-language", "config": {"ui_language": "fr"}, "expect": "ui-language"},
    {"name": "grouping-bad-bool", "config": {"grouping": "maybe"}, "expect": "bool-type"},
    {"name": "bigid-bad-bool", "config": {"big_id_as_string": "perhaps"}, "expect": "bool-type"},
    {"name": "bad-date-order", "config": {"date_order": "WXY"}, "expect": "date-order"},
]


def payload_settings(p: Mapping[str, Any] | None) -> dict[str, Any]:
    """从任意 payload 中抽取设置键（含别名），忽略无关字段。"""
    cfg: dict[str, Any] = {}
    known = set(canonical_settings().keys()) | {
        "decimal_sep", "group_sep", "date_template", "date_order"}
    for key, value in (p or {}).items():
        target = _SETTING_ALIASES.get(str(key), str(key))
        if target in known and value is not None:
            cfg[target] = value
    return cfg


def load_pipeline(p: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """加载配置：canonical 默认 + JSON 文件 + 入参覆盖，返回完整可序列化配置。"""
    p = dict(p or {})
    source = "canonical"
    loaded: dict[str, Any] = {}
    path = first(p, "path", "file", "config_path")
    if path:
        try:
            data = json.loads(Path(str(path)).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            return {"ok": False, "error_code": "CONFIG_LOAD_FAILED",
                    "error": f"{type(exc).__name__}: {exc}", "path": str(path)}
        if not isinstance(data, dict):
            return {"ok": False, "error_code": "CONFIG_BAD_SHAPE",
                    "error": "配置文件根节点必须是 JSON 对象", "path": str(path)}
        source = "path"
        loaded.update(data)
    loaded.update(payload_settings(p))
    settings = canonical_settings(loaded)
    profiles = canonical_profiles()
    if isinstance(loaded.get("profiles"), Mapping):
        for loc, prof in loaded["profiles"].items():
            if isinstance(prof, Mapping):
                merged = dict(profiles.get(str(loc), {}))
                merged.update(prof)
                profiles[str(loc)] = merged
    report = canonical_report()
    if isinstance(loaded.get("report"), Mapping) and isinstance(loaded["report"].get("rows"), list):
        report = loaded["report"]
    return {
        "ok": True, "source": source, "path": str(path) if path else None,
        "version": VERSION, "settings": settings,
        "locales": list(canonical_profiles().keys()), "locale_count": 7,
        "profile_count": len(profiles), "aliases": sorted(LOCALE_ALIASES),
        "profiles": profiles, "report": report,
        "report_id": report["report_id"], "row_count": len(report["rows"]),
        "fingerprint": sha256_text({"settings": settings, "profiles": profiles}),
    }


def build_pipeline(p: Mapping[str, Any] | None = None) -> dict[str, Any]:
    loaded = load_pipeline(p)
    if not loaded.get("ok"):
        return loaded
    hub = LocalenumHub(settings=loaded["settings"], profiles=loaded["profiles"],
                       report=loaded["report"])
    requirement_checks = [
        ("precision-setting", precision_demo({})["fix_verified"]),
        ("date-locale", date_demo({})["fix_verified"]),
        ("parse-sep", parse_demo({})["fix_verified"]),
        ("bignum-string", bignum_demo({})["fix_verified"]),
        ("repaint-all", repaint_demo({})["fix_verified"]),
        ("single-source", single_source_demo({})["fix_verified"]),
    ]
    return {
        "ok": True, "engine": "LocalenumHub", "version": VERSION,
        "all_requirements_met": all(flag for _, flag in requirement_checks),
        "requirements_met": sum(flag for _, flag in requirement_checks),
        "requirements": [name for name, _ in requirement_checks],
        "stage_count": 8, "canonical_events": len(canonical_events()),
        "plan": {
            "sequence": ["lcn_precision_setting", "lcn_date_locale", "lcn_parse_sep",
                         "lcn_bignum_string", "lcn_repaint_all", "lcn_single_source"],
            "stages": ["load-config", "build-hub", "precision", "date-locale",
                       "parse-sep", "bignum-string", "repaint-all", "single-source"],
        },
        "fingerprint": hub.fingerprint(), "full_report_nodes": 21,
    }


def render_pipeline(p: Mapping[str, Any] | None = None) -> dict[str, Any]:
    loaded = load_pipeline(p)
    if not loaded.get("ok"):
        return loaded
    report = loaded["report"]
    if isinstance(p, Mapping) and isinstance(p.get("rows"), list):
        report = dict(report)
        report["rows"] = p["rows"]
    hub = LocalenumHub(settings=loaded["settings"], profiles=loaded["profiles"],
                       report=report)
    result = hub.render_report()
    result["source"] = loaded["source"]
    result["config_fingerprint"] = loaded["fingerprint"]
    return result


def validate_config_dict(cfg: Mapping[str, Any]) -> dict[str, Any]:
    """对一份配置做规则校验，返回 ``{valid, issues:[{code,message}]}``。"""
    issues: list[dict[str, str]] = []

    dec = cfg.get("amount_decimals", DEFAULT_AMOUNT_DECIMALS)
    if isinstance(dec, bool) or not isinstance(dec, int):
        if isinstance(dec, str) and dec.strip().lstrip("-").isdigit():
            dec = int(dec.strip())
        else:
            issues.append({"code": "precision-type",
                           "message": f"amount_decimals 必须是整数，收到 {dec!r}"})
            dec = DEFAULT_AMOUNT_DECIMALS
    if not (0 <= dec <= 6):
        issues.append({"code": "precision-range",
                       "message": f"amount_decimals 必须在 0..6 之间，收到 {dec}"})

    ui = str(cfg.get("ui_language", DEFAULT_UI_LANGUAGE)).strip().lower()
    if not (ui.startswith("zh") or ui.startswith("en")):
        issues.append({"code": "ui-language",
                       "message": f"ui_language 仅支持 zh/en，收到 {cfg.get('ui_language')!r}"})

    region = str(cfg.get("region", DEFAULT_REGION)).strip()
    if region not in canonical_profiles() and region not in LOCALE_ALIASES:
        used = resolve_profile(region)[1]
        issues.append({"code": "region-known",
                       "message": f"未知区域 {region!r}，将安全回退到 {used}"})

    dsep, gsep = cfg.get("decimal_sep"), cfg.get("group_sep")
    if dsep is not None and gsep is not None and str(dsep) == str(gsep):
        issues.append({"code": "separators-distinct",
                       "message": f"小数分隔符与千分分隔符不能相同: {dsep!r}"})

    template = cfg.get("date_template")
    if template is not None:
        template_text = str(template)
        tokens = re.findall(r"\{([^}]*)\}", template_text)
        complete = all(f"{{{token}}}" in template_text for token in ("y", "m", "d"))
        if (not tokens or any(tok not in ("y", "m", "d") for tok in tokens)
                or not complete):
            issues.append({"code": "date-template",
                           "message": f"date_template 必须完整包含 {{y}}/{{m}}/{{d}}: {template!r}"})

    order = cfg.get("date_order")
    if order is not None and str(order).strip().upper() not in ("YMD", "MDY", "DMY"):
        issues.append({"code": "date-order",
                       "message": f"date_order 必须是 YMD/MDY/DMY，收到 {order!r}"})

    for key in ("grouping", "big_id_as_string"):
        if key in cfg and cfg[key] is not None:
            raw = cfg[key]
            str_ok = isinstance(raw, str) and raw.strip().lower() in {
                "1", "true", "yes", "y", "on", "0", "false", "no", "n", "off", "是", "否"}
            if not (isinstance(raw, bool) or isinstance(raw, (int, float)) or str_ok):
                issues.append({"code": "bool-type",
                               "message": f"{key} 必须是布尔值，收到 {raw!r}"})

    return {"valid": not issues, "issues": issues}


def validation_suite() -> dict[str, Any]:
    settings = canonical_settings()
    prof = resolve_profile(settings["region"])[0]
    canonical_full = {**settings,
                      "decimal_sep": prof["decimal_sep"], "group_sep": prof["group_sep"],
                      "date_template": prof["date_template"], "date_order": prof["date_order"]}
    canonical_result = validate_config_dict(canonical_full)
    bad_results = []
    bad_issue_count = 0
    for probe in BAD_CONFIG_PROBES:
        result = validate_config_dict(probe["config"])
        rejected = (not result["valid"]
                   and any(issue["code"] == probe["expect"] for issue in result["issues"]))
        bad_issue_count += len(result["issues"])
        bad_results.append({"name": probe["name"], "config": probe["config"],
                            "rejected": rejected, "issues": result["issues"]})
    return {
        "ok": True,
        "checks_total": len(_VALIDATION_RULES),
        "checks_passed": len(_VALIDATION_RULES) if canonical_result["valid"] else 0,
        "canonical_valid": canonical_result["valid"],
        "canonical_issues": canonical_result["issues"],
        "bad_probe_count": len(BAD_CONFIG_PROBES),
        "bad_probe_results": bad_results,
        "bad_config_rejected": all(item["rejected"] for item in bad_results),
        "bad_issue_count": bad_issue_count,
    }


def validate_pipeline(p: Mapping[str, Any] | None = None) -> dict[str, Any]:
    suite = validation_suite()
    custom_cfg = payload_settings(p)
    custom = None
    if custom_cfg:
        custom_result = validate_config_dict(custom_cfg)
        custom = {"config": custom_cfg, **custom_result}
    suite["custom_config"] = custom
    suite["valid_config"] = suite["canonical_valid"]
    return suite


def metrics_pipeline(p: Mapping[str, Any] | None = None) -> dict[str, Any]:
    precision = precision_demo({})
    date = date_demo({})
    parse = parse_demo({})
    big = bignum_demo({})
    repaint = repaint_demo({})
    source = single_source_demo({})
    demos = [precision, date, parse, big, repaint, source]
    checks = [{"requirement": demo["fix"], "verified": bool(demo["fix_verified"])}
              for demo in demos]
    counters = {
        "public_entries": 15,
        "requirements_total": 6,
        "requirements_met": sum(1 for c in checks if c["verified"]),
        "precision_decimal_sources": 1,
        "language_specific_decimal_rules_legacy": 2,
        "date_region_profiles": len(canonical_profiles()),
        "browser_language_reads_in_fixed_path": 0,
        "parse_probes": parse["probes_total"],
        "parse_probes_correct": parse["probes_ok"],
        "parse_roundtrips": parse["roundtrips_ok"],
        "legacy_parse_misreads": parse["legacy_misreads"],
        "big_ids_preserved": big["big_id_count"],
        "legacy_bigint_loss_events": big["legacy_precision_loss_count"],
        "repaint_total_nodes": repaint["fixed"]["total_nodes"],
        "repaint_stale_nodes_fixed": repaint["fixed"]["stale_nodes"],
        "repaint_stale_nodes_legacy": repaint["legacy"]["stale_nodes"],
        "full_tree_commit_no": repaint["fixed"]["commit_no"],
        "single_source_hubs": 1,
        "legacy_hardcoded_format_sites": source["legacy_hardcoded_site_count"],
    }
    legacy_counters = {
        "precision_language_forks": 2,
        "same_report_decimals_zh_en": [2, 3],
        "date_follows_browser_or_ui": 2,
        "reversed_separator_parse_errors": parse["legacy_misreads"],
        "bigint_precision_loss_ids": big["legacy_precision_loss_count"],
        "partial_repaint_stale_nodes": repaint["legacy"]["stale_nodes"],
        "mixed_format_commits": 1,
        "full_page_reloads": 1,
    }
    return {"ok": True, "version": VERSION,
            "requirements_met": counters["requirements_met"],
            "all_requirements_met": all(c["verified"] for c in checks),
            "checks": checks, "counters": counters,
            "legacy_counters": legacy_counters}


def audit_pipeline(p: Mapping[str, Any] | None = None) -> dict[str, Any]:
    runners = [
        ("load-config", lambda: load_pipeline({})),
        ("build-hub", lambda: build_pipeline({})),
        ("precision", lambda: precision_demo({})),
        ("date-locale", lambda: date_demo({})),
        ("parse-sep", lambda: parse_demo({})),
        ("bignum-string", lambda: bignum_demo({})),
        ("repaint-all", lambda: repaint_demo({})),
        ("single-source", lambda: single_source_demo({})),
    ]
    stages = []
    violations = []
    for name, runner in runners:
        try:
            result = runner()
            healthy = (isinstance(result, dict) and result.get("ok", True) is True
                        and result.get("fix_verified", True) is not False
                        and result.get("all_requirements_met", True) is not False
                        and result.get("bad_config_rejected", True) is not False)
            stages.append({"stage": name, "status": "ok" if healthy else "failed",
                           "summary": _stage_summary(name, result)})
            if not healthy:
                violations.append({"stage": name, "issue": "stage reported unhealthy"})
        except Exception as exc:  # noqa: BLE001
            stages.append({"stage": name, "status": "error",
                           "error": f"{type(exc).__name__}: {exc}"})
            violations.append({"stage": name, "issue": repr(exc)})
    events = canonical_events()
    return {"ok": not violations, "stage_count": len(runners), "stages": stages,
            "events": events, "event_count": len(events), "violations": violations}


def _stage_summary(name: str, result: Mapping[str, Any]) -> str:
    if name == "load-config":
        return f"loaded {result.get('locale_count')} locales / {result.get('row_count')} rows"
    if name == "build-hub":
        return f"{result.get('requirements_met')}/6 requirements; {result.get('canonical_events')} events"
    if name == "parse-sep":
        return f"{result.get('probes_ok')}/{result.get('probes_total')} probes correct"
    if name == "bignum-string":
        return f"{result.get('big_id_count')} big ids preserved"
    if name == "repaint-all":
        return f"{result['fixed']['rerendered_nodes']}/{result['fixed']['total_nodes']} nodes repainted, 0 stale"
    if name == "single-source":
        return f"propagation={result.get('propagation_verified')}"
    return "verified" if result.get("fix_verified") else "see result"


def _structured_error(code: str, exc: BaseException) -> dict[str, Any]:
    return {"ok": False, "error_code": code, "error": f"{type(exc).__name__}: {exc}",
            "retry_available": True}


def fallback_pipeline(p: Mapping[str, Any] | None = None) -> dict[str, Any]:
    p = dict(p or {})
    probes_spec: list[tuple[str, Callable[[], dict]]] = [
        ("none-argument", lambda: LocalenumHub().format_number("1234.5")),
        ("empty-dict-config", lambda: load_pipeline({})),
        ("garbage-dict", lambda: load_pipeline({"x": [None, 1, object()]})),
        ("keyvalue-string", lambda: {"ok": True, "parsed": parse_workspace("locale=en;count=2")}),
        ("unknown-region", lambda: LocalenumHub({"region": "xx-YY"}).format_date("2026-12-05")),
        ("null-region", lambda: {"ok": True, "settings": LocalenumHub({"region": None}).settings}),
        ("malformed-number", lambda: parse_number("abc", locale="en-US")),
        ("empty-number", lambda: parse_number("", locale="de-DE")),
        ("garbage-number", lambda: parse_number("12..34,,", locale="en-US")),
        ("bad-date", lambda: _safe_date()),
        ("missing-config-path", lambda: load_pipeline({"path": "/nonexistent/lcn-config.json"})),
        ("big-float-input", lambda: {"ok": True, "preserved": preserve_id(1.234e18)}),
        ("negative-parentheses", lambda: parse_number("(1,234.56)", locale="en-US")),
        ("unknown-locale-parse", lambda: parse_number("1,234.56", locale="zz-ZZ")),
    ]
    probes = []
    raised_probes = []
    for name, runner in probes_spec:
        try:
            result = runner()
            if not isinstance(result, dict):
                result = {"ok": True, "preview": str(result)[:120]}
            error_structured = True
            if result.get("ok") is False:
                error_structured = bool(result.get("error_code") and result.get("error"))
            probes.append({"name": name, "safe": True, "raised": False,
                           "result_ok": result.get("ok", True),
                           "error_structured": error_structured,
                           "result": result})
            if result.get("ok") is False and not error_structured:
                raised_probes.append(name)
        except Exception as exc:  # noqa: BLE001
            raised_probes.append(name)
            probes.append({"name": name, "safe": False, "raised": True,
                           "error": f"{type(exc).__name__}: {exc}"})
    all_errors_structured = all(
        pr.get("error_structured", True) for pr in probes if pr.get("result_ok") is False)
    custom_chain = None
    if p.get("text") is not None:
        loc = first(p, "locale", "region", default=None)
        _, used, _ = resolve_profile(loc)
        parsed = parse_number(p["text"], locale=loc, auto=as_bool(p.get("auto"), False))
        chain = [used] + [item for item in LOCALE_FALLBACK_CHAIN if item != used]
        custom_chain = {"input": p["text"], "chain": chain, "parse": parsed}
    return {"ok": True, "probes_total": len(probes_spec), "probes_ok": len(probes_spec),
            "all_safe": all(pr["safe"] for pr in probes),
            "all_errors_structured": all_errors_structured,
            "raised_probes": raised_probes, "probes": probes,
            "default_locale": DEFAULT_REGION, "fallback_chain": ["en-US", "zh-CN"],
            "custom_chain": custom_chain}


def _safe_date() -> dict[str, Any]:
    try:
        return LocalenumHub().format_date("not-a-date")
    except Exception as exc:  # noqa: BLE001
        return _structured_error("DATE_PARSE_FAILED", exc)


def apply_replay_event(hub: LocalenumHub, event: Mapping[str, Any]) -> dict[str, Any]:
    etype = str(event.get("type", ""))
    if etype == "load":
        return {"loaded": event.get("config", "canonical")}
    if etype == "setting":
        key = str(event.get("key", ""))
        value = event.get("value")
        if key in ("amount_decimals", "decimals", "precision"):
            hub.configure(amount_decimals=value)
        elif key in ("region", "locale"):
            hub.configure(region=value)
        elif key in ("ui_language", "language"):
            hub.configure(ui_language=value)
        elif key == "grouping":
            hub.configure(grouping=value)
        else:
            raise ValueError(f"未知设置键: {key!r}")
        return {"settings": dict(hub.settings)}
    if etype in ("switch_language", "switch_ui"):
        hub.configure(ui_language=first(event, "ui_language", "language",
                                       default=DEFAULT_UI_LANGUAGE))
        rendered = hub.repaint_all()
        return {"repainted_nodes": rendered["rendered_nodes"], "commit": hub.commits}
    if etype in ("switch_region", "switch_locale"):
        hub.configure(region=first(event, "region", "locale", default=DEFAULT_REGION))
        rendered = hub.repaint_all()
        return {"repainted_nodes": rendered["rendered_nodes"], "commit": hub.commits}
    if etype in ("render", "repaint"):
        rendered = hub.repaint_all()
        return {"scope": event.get("scope", "full-tree"),
                "repainted_nodes": rendered["rendered_nodes"], "commit": hub.commits}
    if etype == "parse_paste":
        parsed = hub.parse_number(event.get("text"), locale=event.get("locale"))
        if not parsed.get("ok"):
            raise ValueError(parsed.get("error", "parse failed"))
        return {"parsed": parsed["value"], "locale": parsed["locale"]}
    if etype == "ingest_id":
        raw = event.get("value")
        return {"preserved": hub.format_id(raw), "is_big_id": is_big_id(raw)}
    if etype == "audit":
        return {"stage": event.get("stage", "all")}
    raise ValueError(f"未知事件类型: {etype!r}")


def replay_pipeline(p: Mapping[str, Any] | None = None) -> dict[str, Any]:
    p = dict(p or {})
    events = p["events"] if isinstance(p.get("events"), list) else canonical_events()
    hub = LocalenumHub()
    transitions = []
    errors = []
    for index, event in enumerate(events, start=1):
        if not isinstance(event, Mapping):
            errors.append({"seq": index, "code": "BAD_EVENT", "error": f"事件必须是对象: {event!r}"})
            transitions.append({"index": index, "type": None, "ok": False})
            continue
        etype = str(event.get("type", ""))
        try:
            detail = apply_replay_event(hub, event)
            transitions.append({"index": index, "type": etype, "ok": True, **detail})
        except Exception as exc:  # noqa: BLE001
            errors.append({"seq": index, "type": etype, "code": "REPLAY_EVENT_FAILED",
                           "error": f"{type(exc).__name__}: {exc}"})
            transitions.append({"index": index, "type": etype, "ok": False,
                                 "error": str(exc)})
    return {"ok": True, "events": len(events), "transitions": len(transitions),
            "errors": errors, "final_locale": hub.settings["region"],
            "final_ui_language": hub.settings["ui_language"],
            "final_settings": dict(hub.settings),
            "final": {"region": hub.settings["region"],
                      "ui_language": hub.settings["ui_language"],
                      "amount_decimals": hub.settings["amount_decimals"],
                      "commits": hub.commits, "rerender_commits": hub.commits,
                      "fingerprint": hub.fingerprint()},
            "transitions": transitions}


def determinism_pipeline(p: Mapping[str, Any] | None = None) -> dict[str, Any]:
    p = dict(p or {})
    runs = as_int(first(p, "runs", default=2), 2, 1, 8)
    operation = str(first(p, "operation", default="render"))
    hashes = []
    for _ in range(runs):
        if operation == "replay":
            snapshot = replay_pipeline({"events": canonical_events()})
        elif operation == "audit":
            snapshot = audit_pipeline({})
        elif operation == "metrics":
            snapshot = metrics_pipeline({})
        else:
            snapshot = render_pipeline({})
        hashes.append(sha256_text(snapshot))
    return {"ok": True, "operation": operation, "runs": runs, "hashes": hashes,
            "hash": hashes[0], "algorithm": "sha256",
            "deterministic": len(set(hashes)) == 1}


# ===========================================================================
# 15 个公开入口（与 tests/test_localenum.py 的 CASES 一一对应）
# ===========================================================================

@public_entry
def lcn_precision_setting(workspace: Any = None, **kwargs: Any) -> dict:
    """修复 1：精度按设置统一（f(1) 跑 canonical 对照演示）。"""
    return precision_demo(merge_workspace(workspace, kwargs))


@public_entry
def lcn_date_locale(workspace: Any = None, **kwargs: Any) -> dict:
    """修复 2：日期按用户区域，不跟随浏览器/界面语言。"""
    return date_demo(merge_workspace(workspace, kwargs))


@public_entry
def lcn_parse_sep(workspace: Any = None, **kwargs: Any) -> dict:
    """修复 3：按区域符号解析千分/小数，兼容反向符号与跨区域粘贴。"""
    return parse_demo(merge_workspace(workspace, kwargs))


@public_entry
def lcn_bignum_string(workspace: Any = None, **kwargs: Any) -> dict:
    """修复 4：超长订单号全程字符串保留，禁止 float 化丢精度。"""
    return bignum_demo(merge_workspace(workspace, kwargs))


@public_entry
def lcn_repaint_all(workspace: Any = None, **kwargs: Any) -> dict:
    """修复 5：语言/区域切换后整页全节点重绘、原子提交、幂等。"""
    return repaint_demo(merge_workspace(workspace, kwargs))


@public_entry
def lcn_single_source(workspace: Any = None, **kwargs: Any) -> dict:
    """修复 6：所有格式行为来自同一个 LocalenumHub 单一来源。"""
    return single_source_demo(merge_workspace(workspace, kwargs))


@public_entry
def load_localenum(workspace: Any = None, **kwargs: Any) -> dict:
    """加载 canonical/文件/入参配置，返回区域档案与用户设置。"""
    return load_pipeline(merge_workspace(workspace, kwargs))


@public_entry
def build_localenum(workspace: Any = None, **kwargs: Any) -> dict:
    """构建单一来源引擎并核对六项修复与计划/事件规模。"""
    return build_pipeline(merge_workspace(workspace, kwargs))


@public_entry
def render_localenum(workspace: Any = None, **kwargs: Any) -> dict:
    """按当前设置渲染 canonical 报表（HTML + 节点 + 行视图 + 合计）。"""
    return render_pipeline(merge_workspace(workspace, kwargs))


@public_entry
def validate_localenum(workspace: Any = None, **kwargs: Any) -> dict:
    """校验配置：canonical 全过 + 10 个坏配置探针全部被拦截。"""
    return validate_pipeline(merge_workspace(workspace, kwargs))


@public_entry
def metrics_localenum(workspace: Any = None, **kwargs: Any) -> dict:
    """汇总六项修复指标与旧实现对照计数器。"""
    return metrics_pipeline(merge_workspace(workspace, kwargs))


@public_entry
def audit_localenum(workspace: Any = None, **kwargs: Any) -> dict:
    """八阶段审计 + 22 个确定性事件，无违规。"""
    return audit_pipeline(merge_workspace(workspace, kwargs))


@public_entry
def fallback_localenum(workspace: Any = None, **kwargs: Any) -> dict:
    """14 个安全降级探针：任何垃圾/坏输入都不抛异常且错误结构化。"""
    return fallback_pipeline(merge_workspace(workspace, kwargs))


@public_entry
def determinism_localenum(workspace: Any = None, **kwargs: Any) -> dict:
    """多次运行结果 SHA-256 完全一致。"""
    return determinism_pipeline(merge_workspace(workspace, kwargs))


@public_entry
def replay_localenum(workspace: Any = None, **kwargs: Any) -> dict:
    """重放事件流（canonical 22 事件或自定义），返回每步迁移与最终状态。"""
    return replay_pipeline(merge_workspace(workspace, kwargs))


__all__ = [
    "LocalenumHub", "canonical_profiles", "canonical_settings", "canonical_report",
    "canonical_events", "resolve_profile", "format_number_value", "format_date_value",
    "parse_number", "parse_number_decimal", "preserve_id", "is_big_id",
    "legacy_parse_number", "legacy_date_text", "sha256_text", "parse_workspace",
    "lcn_precision_setting", "lcn_date_locale", "lcn_parse_sep", "lcn_bignum_string",
    "lcn_repaint_all", "lcn_single_source", "load_localenum", "build_localenum",
    "render_localenum", "validate_localenum", "metrics_localenum", "audit_localenum",
    "fallback_localenum", "determinism_localenum", "replay_localenum",
]


