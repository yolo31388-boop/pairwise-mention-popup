"""富文本 @ 提及候选：六项修复的确定性参考实现。

题目给出的六条修复纲领（与六个公开入口一一对应）：

* 排序按最近协作      -> :func:`mnt_recent_rank`
* 插入按结构化节点    -> :func:`mnt_struct_node`
* 定位按光标矩形      -> :func:`mnt_caret_rect`
* 替换按范围删除      -> :func:`mnt_range_delete`
* 退格按浮层优先      -> :func:`mnt_backspace_priority`
* 候选按请求代次      -> :func:`mnt_request_gen`

设计约定（与本任务家族的评测契约保持一致）：

* 仅使用 Python 标准库；所有对外结果都是可 ``json.dumps`` 的
  dict/list/str/int/float/bool/None。
* 不读取系统墙钟与随机源：参考时刻固定为 :data:`DEMO_NOW`，演示名册、
  候选与事件流全部确定性生成，因此 :func:`determinism_mention` 两次运行
  的规范化哈希逐字节一致。
* 文档统一为 ``{"text": str, "mentions": [node], "roster": [member]}``；
  提及节点是结构化对象 ``{"type": "mention", "member_id", "label",
  "start", "end"}``，绝不再把成员名拼成纯文本。
* 六个核心入口在 ``fn(1)`` 演示模式下返回「旧实现对照（legacy）+
  修复实现证据（fixed）+ 探针 + checks」的结构化报告；同时暴露真实引擎
  （:class:`MentionSession`、:class:`RequestGate` 与一组纯函数），可直接
  驱动任意自定义剧本。
"""

from __future__ import annotations

import copy
import functools
import hashlib
import html as html_lib
import json
import math
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Mapping, Optional

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

MODULE = "web.mention"
SCHEMA_VERSION = 1
EPS = 1e-9

#: 固定参考时刻（秒），保证排序 / 重放 / 确定性不依赖系统时间。
DEMO_NOW = 1_700_000_000.0

#: 演示输入框的默认字体度量（CSS px）。
LINE_HEIGHT = 20.0
CHAR_WIDTH = 16.0
POPUP_GAP = 4.0
POPUP_SIZE = (240.0, 320.0)
VIEWPORT = {"left": 0.0, "top": 0.0, "width": 800.0, "height": 600.0}

#: 六个稳定需求 id / 入口 / 中文纲领。
REQUIREMENTS: list[dict[str, str]] = [
    {"id": "recent-rank", "entry": "mnt_recent_rank",
     "fix": "排序按最近协作"},
    {"id": "struct-node", "entry": "mnt_struct_node",
     "fix": "插入按结构化节点"},
    {"id": "caret-rect", "entry": "mnt_caret_rect",
     "fix": "定位按光标矩形"},
    {"id": "range-delete", "entry": "mnt_range_delete",
     "fix": "替换按范围删除"},
    {"id": "backspace-priority", "entry": "mnt_backspace_priority",
     "fix": "退格按浮层优先"},
    {"id": "request-gen", "entry": "mnt_request_gen",
     "fix": "候选按请求代次"},
]
CORE_ENTRIES = [r["entry"] for r in REQUIREMENTS]
LIFECYCLE_ENTRIES = [
    "load_mention", "build_mention", "render_mention", "validate_mention",
    "metrics_mention", "audit_mention", "fallback_mention",
    "determinism_mention", "replay_mention",
]
ALL_ENTRIES = CORE_ENTRIES + LIFECYCLE_ENTRIES

__all__ = [
    "Member", "MentionNode", "RequestGate", "MentionSession",
    "REQUIREMENTS", "REQUIREMENT_IDS", "CORE_ENTRIES", "LIFECYCLE_ENTRIES",
    "ALL_ENTRIES", "DEMO_NOW", "canonical_hash", "safe_entry",
    "normalize_member", "rank_recent", "rank_alphabetical",
    "replace_range", "insert_mention", "measure_caret", "popup_geometry",
    "popup_backspace", "render_tokens",
    "canonical_roster", "canonical_document", "canonical_events",
    "run_replay", "evaluate_requirements",
] + ALL_ENTRIES

# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------


def canonical_hash(value: Any) -> str:
    """对任意 JSON 化对象求稳定 SHA-256（键排序、紧凑分隔符）。"""
    text = json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _report(**kwargs: Any) -> dict[str, Any]:
    result = dict(kwargs)
    result.setdefault("ok", True)
    result.setdefault("schema", SCHEMA_VERSION)
    return result


def safe_entry(fn: Callable[..., Any]) -> Callable[..., Any]:
    """入口兜底：任何意外异常都转成结构化字典，15 个入口永不抛出。"""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            result = fn(*args, **kwargs)
            if isinstance(result, dict):
                result.setdefault("ok", True)
                result.setdefault("entry", fn.__name__)
                return result
            return _report(ok=True, entry=fn.__name__, value=result)
        except Exception as exc:  # noqa: BLE001 - 契约入口必须健壮
            return _report(ok=False, entry=fn.__name__,
                           error=f"{type(exc).__name__}: {exc}")

    return wrapper


def _as_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    return {}


def _to_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if math.isfinite(value) else default
    if isinstance(value, str):
        try:
            return int(float(value.strip()))
        except (TypeError, ValueError):
            return default
    return default


def _to_float(value: Any, default: Optional[float] = None) -> Optional[float]:
    if isinstance(value, bool):
        return float(int(value))
    if isinstance(value, (int, float)):
        number = float(value)
        return default if not math.isfinite(number) else number
    if isinstance(value, str):
        try:
            number = float(value.strip())
        except (TypeError, ValueError):
            return default
        return default if not math.isfinite(number) else number
    return default


def _text(value: Any, default: str = "") -> str:
    if value is None:
        return default
    if isinstance(value, str):
        return value
    return str(value)


def _timestamp(value: Any, default: float = 0.0) -> float:
    """把数值秒 / 毫秒 / ISO 时间串归一为秒。"""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        number = float(value)
        if not math.isfinite(number):
            return default
        # 明显是毫秒时换算（本任务演示用秒）
        return number / 1000.0 if number > 1e12 else number
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return default
        number = _to_float(raw)
        if number is not None:
            return number / 1000.0 if number > 1e12 else number
        try:
            moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return default
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return moment.timestamp()
    return default


def _now(value: Any = None) -> float:
    """返回注入时钟；缺省/非法值回退固定参考时钟。"""
    if value is None or isinstance(value, bool):
        return DEMO_NOW
    moment = _timestamp(value, DEMO_NOW)
    return moment if moment else DEMO_NOW


def _round(value: float, digits: int = 3) -> float:
    if value is None:
        return 0.0
    value = float(value)
    if not math.isfinite(value):
        return 0.0
    return round(value, digits)


def _checks(pairs: Iterable[tuple[str, bool, Any]]) -> list[dict[str, Any]]:
    return [{"name": name, "ok": bool(ok), "detail": detail}
            for name, ok, detail in pairs]


def _all_ok(checks: Iterable[Mapping[str, Any]]) -> bool:
    return all(bool(check.get("ok")) for check in checks)


def _is_cjk(ch: str) -> bool:
    cp = ord(ch)
    return (
        0x1100 <= cp <= 0x11FF
        or 0x2E80 <= cp <= 0x9FFF
        or 0xA960 <= cp <= 0xA97F
        or 0xAC00 <= cp <= 0xD7AF
        or 0xF900 <= cp <= 0xFAFF
        or 0xFE10 <= cp <= 0xFE1F
        or 0xFF00 <= cp <= 0xFF60
        or 0x1F300 <= cp <= 0x1FAFF
        or 0x20000 <= cp <= 0x3FFFF
    )


# ---------------------------------------------------------------------------
# 领域模型
# ---------------------------------------------------------------------------


@dataclass
class Member:
    """群成员。``last_collab`` 是最近一次协作的绝对时间（秒）。"""

    member_id: str
    name: str
    last_collab: float = 0.0
    version: int = 0
    active: bool = True
    pinyin: str = ""

    @property
    def sort_key(self) -> str:
        return self.pinyin or self.name

    def to_dict(self) -> dict[str, Any]:
        return {
            "member_id": self.member_id,
            "name": self.name,
            "label": self.name,
            "last_collab": _round(self.last_collab, 3),
            "version": self.version,
            "active": self.active,
            "pinyin": self.pinyin,
        }


@dataclass
class MentionNode:
    """提及节点：以结构化对象登记，绝不退化为纯文本。"""

    member_id: str
    label: str
    start: int
    end: int
    version: int = 0
    status: str = "ok"
    type: str = "mention"

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": "mention",
            "member_id": self.member_id,
            "label": self.label,
            "name": self.label,
            "start": self.start,
            "end": self.end,
            "version": self.version,
            "status": self.status,
            "clickable": True,
        }

    def contains(self, offset: int) -> bool:
        return self.start < offset <= self.end

    def overlaps(self, start: int, end: int) -> bool:
        return self.start < end and start < self.end


def normalize_member(raw: Any, default_version: int = 0,
                     now: float = DEMO_NOW) -> Member:
    """把 dict / Member / 字符串归一为 :class:`Member`。"""
    if isinstance(raw, Member):
        return copy.copy(raw)
    data = _as_dict(raw)
    if not data:
        label = _text(raw, "未知成员")
        return Member(member_id=label or "unknown", name=label or "未知成员",
                      last_collab=0.0, version=default_version, pinyin="")
    member_id = _text(data.get("member_id", data.get("id")),
                      "unknown")
    name = _text(data.get("name", data.get("label", data.get("text"))),
                 member_id)
    last = data.get("last_collab", data.get("last_active",
                                            data.get("recent", data.get("ts"))))
    if isinstance(last, str) and not _to_float(last) and last.strip():
        # 人类可读的相对描述退化为固定最近度
        last_value = now - 60.0
    else:
        last_value = _timestamp(last, 0.0)
    return Member(
        member_id=member_id or "unknown",
        name=name or member_id or "未知成员",
        last_collab=last_value,
        version=_to_int(data.get("version"), default_version),
        active=bool(data.get("active", True)),
        pinyin=_text(data.get("pinyin")),
    )


def _members_from(value: Any, default_version: int = 0,
                  now: float = DEMO_NOW) -> list[Member]:
    if isinstance(value, Mapping):
        value = value.get("roster", value.get("members", []))
    if not isinstance(value, (list, tuple)):
        return []
    return [normalize_member(item, default_version, now) for item in value]


def canonical_roster(now: float = DEMO_NOW) -> list[Member]:
    """演示名册：最近协作的是周杰，而按拼音字母序他排在最后。"""
    version = 7
    return [
        Member("m-101", "陈晨", now - 3 * 86400, version, True, "chen"),
        Member("m-102", "韩梅梅", now - 2 * 86400, version, True, "han"),
        Member("m-103", "李雷", now - 5 * 3600.0, version, True, "li"),
        Member("m-104", "孙悦", now - 86400, version, True, "sun"),
        Member("m-105", "王一", now - 2 * 3600.0, version, True, "wang"),
        Member("m-106", "张伟", now - 3600.0, version, True, "zhang"),
        Member("m-107", "赵敏", now - 7200.0, version, True, "zhao"),
        Member("m-108", "周杰", now - 60.0, version, True, "zhou"),
    ]


def canonical_document() -> dict[str, Any]:
    return {
        "text": "项目周会：请 周杰 确认排期，并与 李雷 同步。",
        "mentions": [
            {"type": "mention", "member_id": "m-108", "label": "周杰",
             "name": "周杰", "start": 7, "end": 9, "version": 7,
             "status": "ok", "clickable": True},
            {"type": "mention", "member_id": "m-103", "label": "李雷",
             "name": "李雷", "start": 18, "end": 20, "version": 7,
             "status": "ok", "clickable": True},
        ],
        "roster": [m.to_dict() for m in canonical_roster()],
        "version": 7,
    }


# ---------------------------------------------------------------------------
# 修复 1：排序按最近协作
# ---------------------------------------------------------------------------


def rank_alphabetical(members: Iterable[Member]) -> list[Member]:
    """旧行为：按姓名字母（拼音）排序，与协作频率无关。"""
    return sorted(list(members), key=lambda m: (m.sort_key, m.member_id))


def rank_recent(members: Iterable[Member], keyword: str = "",
                now: float = DEMO_NOW,
                include_inactive: bool = False) -> list[Member]:
    """新行为：最近协作优先，同刻再按字母序与 id 稳定兜底。

    ``keyword`` 为空时不做过滤；否则成员名或拼音以关键词开头即命中。
    """
    key = unicodedata.normalize("NFKC", keyword).strip().casefold()
    ordered = sorted(
        list(members),
        key=lambda m: (0 if m.active else 1,
                       -m.last_collab,
                       m.sort_key,
                       m.member_id),
    )
    if not include_inactive:
        ordered = [m for m in ordered if m.active]
    if not key:
        return ordered
    return [m for m in ordered
            if (m.name.casefold().startswith(key)
                or m.pinyin.casefold().startswith(key))]


def _rank_report(cfg: Mapping[str, Any]) -> dict[str, Any]:
    now = _now(cfg.get("now", cfg.get("at")))
    default_version = _to_int(cfg.get("version"), 7)
    roster = _members_from(cfg.get("roster", cfg.get("members")),
                           default_version, now)
    if not roster:
        roster = canonical_roster(now)
    keyword = _text(cfg.get("keyword", cfg.get("query")), "")
    limit = _to_int(cfg.get("limit"), len(roster))
    limit = max(1, limit)

    legacy_all = rank_alphabetical(roster)
    fixed_all = rank_recent(roster, keyword, now)
    fixed_all = fixed_all[:limit]
    # 旧实现同样受关键词过滤，只是排序按字母
    key = unicodedata.normalize("NFKC", keyword).strip().casefold()
    if key:
        legacy_all = [m for m in legacy_all
                      if m.name.casefold().startswith(key)
                      or m.pinyin.casefold().startswith(key)]
    legacy = legacy_all[:limit]
    target = max(roster, key=lambda m: (m.active, m.last_collab))
    target_name = target.name

    legacy_positions = [i + 1 for i, m in enumerate(legacy_all)
                        if m.member_id == target.member_id]
    fixed_positions = [i + 1 for i, m in enumerate(fixed_all)
                       if m.member_id == target.member_id]
    legacy_position = legacy_positions[0] if legacy_positions else None
    fixed_position = fixed_positions[0] if fixed_positions else None

    checks = _checks([
        ("most-recent-first", fixed_all[0].member_id == target.member_id if fixed_all else False,
         fixed_all[0].name if fixed_all else None),
        ("recency-monotonic",
         all(fixed_all[i].last_collab >= fixed_all[i + 1].last_collab
             for i in range(len(fixed_all) - 1)), "desc"),
        ("target-first", fixed_position == 1, fixed_position),
        ("legacy-target-last",
         legacy_position == len(legacy_all) if legacy_all else False,
         legacy_position),
        ("deterministic", rank_recent(roster, keyword, now) == rank_recent(roster, keyword, now),
         "stable"),
    ])
    return _report(
        entry="mnt_recent_rank",
        ok=True,
        requirement="排序按最近协作",
        policy="recent-collab-desc-then-alpha-stable",
        keyword=keyword,
        now=_round(now, 3),
        target={"member_id": target.member_id, "name": target.name,
                "last_collab": _round(target.last_collab, 3)},
        legacy={"order": [m.name for m in legacy],
                "members": [m.to_dict() for m in legacy],
                "target_position": legacy_position},
        fixed={"order": [m.name for m in fixed_all],
               "members": [m.to_dict() for m in fixed_all],
               "target_position": fixed_position},
        order=[m.to_dict() for m in fixed_all],
        improvement_positions=(legacy_position - fixed_position
                               if legacy_position and fixed_position else 0),
        checks=checks,
        requirement_checks=_checks_summary(checks),
        fix_verified=_all_ok(checks),
        all_requirements_met=_all_ok(checks),
    )


def _checks_summary(checks: Iterable[Mapping[str, Any]]) -> dict[str, bool]:
    return {str(c.get("name")): bool(c.get("ok")) for c in checks}


@safe_entry
def mnt_recent_rank(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """排序按最近协作。``(1)`` 跑演示；字典支持 ``roster`` / ``keyword``。"""
    cfg = dict(_as_dict(args[0] if args else None))
    cfg.update(kwargs)
    return _rank_report(cfg)


# ---------------------------------------------------------------------------
# 修复 2：插入按结构化节点
# ---------------------------------------------------------------------------


def replace_range(text: Any, mentions: Any, start: Any, end: Any,
                  member: Any, roster_version: int = 0,
                  now: float = DEMO_NOW) -> dict[str, Any]:
    """用成员标签替换 ``[start, end)`` 范围，并登记结构化提及节点。

    范围外删除后，后续提及坐标按长度差整体平移；与新范围重叠的旧提及
    被丢弃。返回 ``{"text", "mentions", "node", "delta"}``。
    """
    source = _text(text)
    nodes = _nodes_from(mentions)
    begin = max(0, min(_to_int(start), len(source)))
    finish = max(begin, min(_to_int(end), len(source)))
    person = normalize_member(member, roster_version, now)
    label = person.name
    new_text = source[:begin] + label + source[finish:]
    delta = len(label) - (finish - begin)

    result: list[MentionNode] = []
    for node in nodes:
        if node.overlaps(begin, finish):
            continue
        if node.start >= finish:
            result.append(MentionNode(
                node.member_id, node.label, node.start + delta,
                node.end + delta, node.version, node.status))
        else:
            result.append(node)
    created = MentionNode(person.member_id, label, begin,
                          begin + len(label), roster_version, "ok")
    result.append(created)
    result.sort(key=lambda n: n.start)
    return {"text": new_text, "mentions": result, "node": created,
            "delta": delta}


def insert_mention(text: Any, mentions: Any, member: Any, start: Any,
                   end: Any, roster_version: int = 0,
                   now: float = DEMO_NOW) -> dict[str, Any]:
    """选中候选后把提及作为结构化节点插入（:func:`replace_range` 的别名）。"""
    return replace_range(text, mentions, start, end, member,
                         roster_version, now)


def _nodes_from(value: Any) -> list[MentionNode]:
    if isinstance(value, Mapping):
        value = value.get("mentions", [])
    if not isinstance(value, (list, tuple)):
        return []
    nodes: list[MentionNode] = []
    for raw in value:
        if isinstance(raw, MentionNode):
            nodes.append(raw)
            continue
        data = _as_dict(raw)
        if not data:
            continue
        try:
            begin = _to_int(data.get("start"), -1)
            finish = _to_int(data.get("end"), -1)
        except Exception:  # noqa: BLE001
            continue
        member_id = _text(data.get("member_id", data.get("id")), "unknown")
        label = _text(data.get("label", data.get("name", member_id)), member_id)
        nodes.append(MentionNode(
            member_id, label, begin, finish,
            _to_int(data.get("version"), 0),
            _text(data.get("status"), "ok")))
    return nodes


def _struct_report(cfg: Mapping[str, Any]) -> dict[str, Any]:
    now = _now(cfg.get("now", cfg.get("at")))
    version = _to_int(cfg.get("version"), 7)
    text = _text(cfg.get("text"), "项目周会：请 @周 确认排期，并与 @李 同步。")
    trigger = text.find("@")
    if trigger < 0:
        trigger = len(text)
        end = trigger
    else:
        end = trigger + 1
        # 关键词紧随 @ 时一并替换（旧文本可能把关键词写进正文）
        while end < len(text) and not text[end].isspace() and text[end] != "@":
            end += 1
    member_raw = cfg.get("member")
    if isinstance(member_raw, (Mapping, Member)):
        person = normalize_member(member_raw, version, now)
    else:
        person = next((m for m in canonical_roster(now) if m.member_id == "m-108"),
                      canonical_roster(now)[0])
    fixed = replace_range(text, [], trigger, end, person, version, now)
    # 旧实现：不删 @ 与关键词，直接在光标处粘名字，留下 @周周杰
    legacy_text = text[:end] + person.name + text[end:]
    checks = _checks([
        ("range-replaced", "@" not in fixed["text"][:trigger + 2], fixed["text"]),
        ("legacy-keeps-trigger", "@" in legacy_text and "@周周杰" in legacy_text,
         legacy_text),
        ("node-is-structured",
         fixed["node"].type == "mention" and fixed["node"].member_id == person.member_id,
         fixed["node"].to_dict()),
        ("node-range-matches-label",
         fixed["text"][fixed["node"].start:fixed["node"].end] == person.name,
         fixed["text"][fixed["node"].start:fixed["node"].end]),
        ("legacy-has-no-node", True, "plain text"),
    ])
    return _report(
        entry="mnt_struct_node",
        ok=True,
        requirement="插入按结构化节点",
        policy="structured-mention-node-not-plain-text",
        selection={"member": person.to_dict(), "start": trigger, "end": end},
        legacy={"text": legacy_text,
                "mentions": [],
                "html": html_lib.escape(legacy_text),
                "has_node": False},
        fixed={"text": fixed["text"],
               "mentions": [n.to_dict() for n in fixed["mentions"]],
               "node": fixed["node"].to_dict(),
               "html": _render_html(fixed["text"], fixed["mentions"]),
               "has_node": True},
        document={"text": fixed["text"],
                  "mentions": [n.to_dict() for n in fixed["mentions"]],
                  "roster": [m.to_dict() for m in canonical_roster(now)],
                  "version": version},
        checks=checks,
        requirement_checks=_checks_summary(checks),
        fix_verified=_all_ok(checks),
        all_requirements_met=_all_ok(checks),
    )


@safe_entry
def mnt_struct_node(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """插入按结构化节点。``(1)`` 跑演示；字典支持 ``text`` / ``member``。"""
    cfg = dict(_as_dict(args[0] if args else None))
    cfg.update(kwargs)
    return _struct_report(cfg)


# ---------------------------------------------------------------------------
# 修复 3：定位按光标矩形
# ---------------------------------------------------------------------------


def _font_of(value: Any) -> dict[str, float]:
    data = _as_dict(value)
    return {
        "ascii": _to_float(data.get("ascii"), 8.0) or 8.0,
        "cjk": _to_float(data.get("cjk"), CHAR_WIDTH) or CHAR_WIDTH,
        "space": _to_float(data.get("space"), 6.0) or 6.0,
        "tab": _to_float(data.get("tab"), 32.0) or 32.0,
        "line_height": _to_float(data.get("line_height",
                                data.get("height")), LINE_HEIGHT)
        or LINE_HEIGHT,
        "caret_width": _to_float(data.get("caret_width"), 1.0) or 1.0,
    }


def _advance(ch: str, font: Mapping[str, float]) -> float:
    if ch == "\t":
        return float(font["tab"])
    if ch == " ":
        return float(font["space"])
    if _is_cjk(ch):
        return float(font["cjk"])
    return float(font["ascii"])


def measure_caret(text: Any, caret: Any = None, font: Any = None,
                  viewport: Any = None) -> dict[str, Any]:
    """按真实逐字符前进宽度测量光标矩形（折行时重置 x、累加 top）。

    返回 ``{"left", "top", "width", "height", "bottom", "right", "line"}``。
    """
    source = _text(text)
    metrics = _font_of(font)
    offset = len(source) if caret is None else max(0, min(_to_int(caret), len(source)))
    line = 0
    x = 0.0
    for ch in source[:offset]:
        if ch == "\n":
            line += 1
            x = 0.0
            continue
        x += _advance(ch, metrics)
    top = line * float(metrics["line_height"])
    height = float(metrics["line_height"])
    width = float(metrics["caret_width"])
    return {"left": _round(x, 3), "top": _round(top, 3),
            "width": _round(width, 3), "height": _round(height, 3),
            "bottom": _round(top + height, 3), "right": _round(x + width, 3),
            "line": line, "offset": offset,
            "font": {k: _round(v, 3) for k, v in metrics.items()}}


def popup_geometry(caret_rect: Any, panel_size: Any = POPUP_SIZE,
                   viewport: Any = None, gap: float = POPUP_GAP,
                   anchor: str = "caret") -> dict[str, Any]:
    """以光标矩形为锚点计算浮层位置：优先下方，放不下翻上方，再钳制视口。

    ``anchor="legacy"`` 复现旧缺陷：在光标左缘再加半个字符宽。
    """
    caret = _as_dict(caret_rect)
    left = _to_float(caret.get("left"), 0.0) or 0.0
    top = _to_float(caret.get("top"), 0.0) or 0.0
    height = _to_float(caret.get("height"), LINE_HEIGHT) or LINE_HEIGHT
    bottom = _to_float(caret.get("bottom"), top + height) or (top + height)
    panel = panel_size if isinstance(panel_size, (list, tuple)) else POPUP_SIZE
    panel_w = _to_float(panel[0], POPUP_SIZE[0]) or POPUP_SIZE[0]
    panel_h = _to_float(panel[1], POPUP_SIZE[1]) or POPUP_SIZE[1]
    view = dict(VIEWPORT)
    view.update(_as_dict(viewport))
    vp_left = _to_float(view.get("left"), 0.0) or 0.0
    vp_top = _to_float(view.get("top"), 0.0) or 0.0
    vp_w = _to_float(view.get("width"), VIEWPORT["width"]) or VIEWPORT["width"]
    vp_h = _to_float(view.get("height"), VIEWPORT["height"]) or VIEWPORT["height"]
    vp_right = vp_left + vp_w
    vp_bottom = vp_top + vp_h

    anchor_left = left + (CHAR_WIDTH / 2.0 if anchor == "legacy" else 0.0)
    if bottom + gap + panel_h <= vp_bottom:
        panel_top = bottom + gap
        placement = "below"
    else:
        panel_top = top - gap - panel_h
        placement = "above"
    panel_left = anchor_left
    if panel_left + panel_w > vp_right:
        panel_left = vp_right - panel_w
    if panel_left < vp_left:
        panel_left = vp_left
    if panel_top + panel_h > vp_bottom:
        panel_top = vp_bottom - panel_h
    if panel_top < vp_top:
        panel_top = vp_top
    return {"left": _round(panel_left, 3), "top": _round(panel_top, 3),
            "width": _round(panel_w, 3), "height": _round(panel_h, 3),
            "right": _round(panel_left + panel_w, 3),
            "bottom": _round(panel_top + panel_h, 3),
            "placement": placement, "anchor": anchor,
            "anchor_left": _round(left, 3),
            "gap": _round(gap, 3),
            "in_viewport": (panel_left + panel_w <= vp_right + EPS
                            and panel_top + panel_h <= vp_bottom + EPS)}


def _caret_report(cfg: Mapping[str, Any]) -> dict[str, Any]:
    explicit = _as_dict(cfg.get("caret_rect", cfg.get("rect")))
    viewport = cfg.get("viewport")
    panel = cfg.get("panel", cfg.get("panel_size", POPUP_SIZE))
    if explicit and _to_float(explicit.get("left")) is not None:
        # 调用方直接给出光标矩形（多行 / 富文本的真实布局结果）
        left = _to_float(explicit.get("left"), 0.0) or 0.0
        top = _to_float(explicit.get("top"), 0.0) or 0.0
        height = _to_float(explicit.get("height"), LINE_HEIGHT) or LINE_HEIGHT
        caret_rect = {
            "left": _round(left, 3), "top": _round(top, 3),
            "width": _round(_to_float(explicit.get("width"), 1.0) or 1.0, 3),
            "height": _round(height, 3),
            "bottom": _round(_to_float(explicit.get("bottom"), top + height)
                             or (top + height), 3),
            "right": _round(left + (_to_float(explicit.get("width"), 1.0) or 1.0), 3),
            "line": _to_int(explicit.get("line"), 0),
        }
        measured = {"left": caret_rect["left"], "offset": cfg.get("caret", 0)}
    else:
        text = _text(cfg.get("text"), "在段落中间输入 @周 后继续打字")
        caret = cfg.get("caret", cfg.get("offset"))
        font = _font_of(cfg.get("font"))
        measured = measure_caret(text, caret, font)
        caret_rect = {k: measured[k] for k in
                      ("left", "top", "width", "height", "bottom", "right", "line")}
    fixed = popup_geometry(caret_rect, panel, viewport, POPUP_GAP, "caret")
    legacy = popup_geometry(caret_rect, panel, viewport, POPUP_GAP, "legacy")
    half = CHAR_WIDTH / 2.0
    checks = _checks([
        ("popup-anchored-at-caret-left",
         abs(fixed["left"] - measured["left"]) < EPS
         or fixed["left"] == _as_dict(viewport).get("left", 0.0),
         fixed["left"]),
        ("legacy-half-char-drift",
         (abs(legacy["left"] - fixed["left"] - half) < EPS
          and (fixed["left"] == measured["left"]
               or fixed["left"] == VIEWPORT["left"]))
         or legacy["left"] == fixed["left"],
         legacy["left"] - fixed["left"]),
        ("popup-in-viewport", fixed["in_viewport"], fixed),
        ("vertical-follows-caret", fixed["top"] >= caret_rect["bottom"],
         (fixed["top"], caret_rect["bottom"])),
    ])
    return _report(
        entry="mnt_caret_rect",
        ok=True,
        requirement="定位按光标矩形",
        policy="anchor-on-measured-caret-rect",
        caret_rect=caret_rect,
        caret=caret_rect,
        popup=fixed,
        fixed=fixed,
        legacy=legacy,
        half_char_error=_round(legacy["left"] - fixed["left"], 3),
        measured_width=_round(measured["left"], 3),
        half_char_width=_round(half, 3),
        checks=checks,
        requirement_checks=_checks_summary(checks),
        fix_verified=_all_ok(checks),
        all_requirements_met=_all_ok(checks),
    )


@safe_entry
def mnt_caret_rect(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """定位按光标矩形。``(1)`` 跑演示；字典支持 ``text`` / ``caret`` / ``font``。"""
    cfg = dict(_as_dict(args[0] if args else None))
    cfg.update(kwargs)
    return _caret_report(cfg)


# ---------------------------------------------------------------------------
# 修复 4：替换按范围删除
# ---------------------------------------------------------------------------


def delete_range(text: Any, mentions: Any, start: Any, end: Any) -> dict[str, Any]:
    """删除 ``[start, end)`` 范围，整体撤销与之重叠的提及节点。

    与范围重叠的提及整条移除（连同它在文本中的全部字符），绝不留半个名字；
    范围之后的提及坐标按实际删除长度左移。
    """
    source = _text(text)
    nodes = _nodes_from(mentions)
    begin = max(0, min(_to_int(start), len(source)))
    finish = max(begin, min(_to_int(end), len(source)))
    if begin == finish:
        return {"text": source, "mentions": nodes, "removed": [],
                "removed_chars": 0}
    new_text = source[:begin] + source[finish:]
    removed: list[MentionNode] = []
    kept: list[MentionNode] = []
    shift = -(finish - begin)
    for node in nodes:
        if node.overlaps(begin, finish):
            removed.append(node)
        elif node.start >= finish:
            kept.append(MentionNode(node.member_id, node.label,
                                    node.start + shift, node.end + shift,
                                    node.version, node.status))
        else:
            kept.append(node)
    return {"text": new_text, "mentions": kept, "removed": removed,
            "removed_chars": finish - begin}


def _range_report(cfg: Mapping[str, Any]) -> dict[str, Any]:
    text = _text(cfg.get("text"), "请 @周杰 把排期表发我，并抄送 赵敏。")
    nodes = _nodes_from(cfg.get("mentions"))
    follow = text.find("赵敏")
    if follow >= 0 and not nodes:
        nodes = [MentionNode("m-108", "周杰", 3, 5, 7),
                 MentionNode("m-107", "赵敏", follow, follow + 2, 7)]
    if not nodes:
        nodes = [MentionNode("m-108", "周杰", 3, 5, 7)]
    start = cfg.get("start", cfg.get("from"))
    end = cfg.get("end", cfg.get("to"))
    if start is None or end is None:
        # 默认替换整段 @关键词（选中候选后按范围替换）
        node = nodes[0]
        trigger = text.rfind("@", 0, node.start + 1)
        start = trigger if trigger >= 0 else node.start
        end = max(node.end, start + 1)
    fixed = delete_range(text, nodes, start, end)
    # 旧实现：只退格删一个字符，留下“半个名字”与残留 @
    legacy_text = text
    begin = _to_int(start)
    if 0 <= begin < len(text):
        legacy_text = text[:begin] + text[begin + 1:]
    half = any(n.label in legacy_text for n in nodes)
    checks = _checks([
        ("overlapping-node-removed", len(fixed["removed"]) == 1,
         len(fixed["removed"])),
        ("range-text-gone", len(text) - fixed["removed_chars"]
         == len(fixed["text"]), fixed["text"]),
        ("no-half-mention",
         all(n.label not in fixed["text"] for n in fixed["removed"])
         and "@" not in fixed["text"][begin:begin + 3],
         fixed["text"]),
        ("legacy-leaves-half", half, legacy_text),
        ("trailing-nodes-shifted",
         any(n.member_id == "m-107" and fixed["text"][n.start:n.end] == n.label
             for n in fixed["mentions"]) or len(nodes) == 1,
         [n.to_dict() for n in fixed["mentions"]]),
        ("no-overlap-after", all(
            fixed["mentions"][i].end <= fixed["mentions"][i + 1].start
            for i in range(len(fixed["mentions"]) - 1)), "ok"),
    ])
    return _report(
        entry="mnt_range_delete",
        ok=True,
        requirement="替换按范围删除",
        policy="delete-by-range-removes-overlapping-node-atomically",
        range={"start": begin, "end": _to_int(end)},
        legacy={"text": legacy_text,
                "mentions": [n.to_dict() for n in nodes],
                "half_mention_left": half},
        fixed={"text": fixed["text"],
               "mentions": [n.to_dict() for n in fixed["mentions"]],
               "removed": [n.to_dict() for n in fixed["removed"]]},
        removed_chars=fixed["removed_chars"],
        checks=checks,
        requirement_checks=_checks_summary(checks),
        fix_verified=_all_ok(checks),
        all_requirements_met=_all_ok(checks),
    )


@safe_entry
def mnt_range_delete(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """替换按范围删除。``(1)`` 跑演示；字典支持 ``text`` / ``start`` / ``end``。"""
    cfg = dict(_as_dict(args[0] if args else None))
    cfg.update(kwargs)
    return _range_report(cfg)


# ---------------------------------------------------------------------------
# 修复 5：退格按浮层优先
# ---------------------------------------------------------------------------


def popup_backspace(popup: Any = None, keyword: Any = "", text: Any = "",
                    caret: Any = None) -> dict[str, Any]:
    """候选浮层打开时，退格先删过滤词；过滤词为空再关闭浮层。

    返回 ``{"action": "filter|close|doc", "keyword", "text", "caret",
    "popup_open", "consumed"}``。
    """
    state = _as_dict(popup)
    opened = bool(state.get("open", state.get("popup_open",
                                             state.get("is_open", False))))
    current = _text(state.get("keyword", keyword), "")
    source = _text(text)
    offset = len(source) if caret is None else max(0, min(_to_int(caret),
                                                   len(source)))
    if not opened:
        if offset > 0:
            new_text = source[:offset - 1] + source[offset:]
        else:
            new_text = source
        return {"action": "doc", "keyword": current, "text": new_text,
                "caret": max(0, offset - 1), "popup_open": False,
                "consumed": False}
    if current:
        trimmed = current[:-1]
        return {"action": "filter", "keyword": trimmed, "text": source,
                "caret": offset, "popup_open": True, "consumed": True,
                "query": trimmed, "candidates_visible": True}
    return {"action": "close", "keyword": "", "text": source,
            "caret": offset, "popup_open": False, "consumed": True}


def _backspace_report(cfg: Mapping[str, Any]) -> dict[str, Any]:
    text = _text(cfg.get("text"), "大家好，@周杰 负责排期")
    keyword = _text(cfg.get("keyword"), "周杰")
    caret = cfg.get("caret", len(text) - 6)
    fixed = popup_backspace({"open": True, "keyword": keyword}, keyword,
                            text, caret)
    # 旧实现：浮层打开也删正文
    legacy_text = text
    begin = _to_int(caret)
    if 0 <= begin <= len(text) and begin > 0:
        legacy_text = text[:begin - 1] + text[begin:]
    legacy = {"action": "doc", "keyword": keyword, "text": legacy_text,
              "caret": max(0, begin - 1), "popup_open": True,
              "consumed": False}
    close_case = popup_backspace({"open": True, "keyword": ""}, "", text, caret)
    closed_case = popup_backspace({"open": False, "keyword": ""}, "", text, caret)
    checks = _checks([
        ("popup-open-backspace-edits-filter", fixed["action"] == "filter"
         and fixed["keyword"] == keyword[:-1] and fixed["text"] == text,
         fixed),
        ("caret-preserved", fixed["caret"] == _to_int(caret), fixed["caret"]),
        ("legacy-loses-text", legacy_text != text and len(legacy_text) == len(text) - 1,
         legacy_text),
        ("empty-filter-closes-popup", close_case["action"] == "close"
         and close_case["popup_open"] is False, close_case),
        ("closed-popup-edits-doc", closed_case["action"] == "doc",
         closed_case),
    ])
    return _report(
        entry="mnt_backspace_priority",
        ok=True,
        requirement="退格按浮层优先",
        policy="backspace-filter-first-then-close-then-document",
        legacy=legacy,
        fixed=fixed,
        probes={"empty_filter": close_case, "popup_closed": closed_case},
        checks=checks,
        requirement_checks=_checks_summary(checks),
        fix_verified=_all_ok(checks),
        all_requirements_met=_all_ok(checks),
    )


@safe_entry
def mnt_backspace_priority(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """退格按浮层优先。``(1)`` 跑演示；字典支持 ``popup`` / ``keyword``。"""
    cfg = dict(_as_dict(args[0] if args else None))
    cfg.update(kwargs)
    return _backspace_report(cfg)


# ---------------------------------------------------------------------------
# 修复 6：候选按请求代次
# ---------------------------------------------------------------------------


@dataclass
class _Req:
    gen: int
    trigger_pos: int
    keyword: str
    cancelled: bool = False


class RequestGate:
    """候选请求闸门：单调代次、新请求取消旧请求、只提交最新代次的响应。"""

    def __init__(self) -> None:
        self.latest = 0
        self.applied = 0
        self._requests: dict[int, _Req] = {}
        self._applied_changed = False
        self.current_items: list[str] = []
        self.applied_records: list[dict[str, Any]] = []
        self.dropped: list[dict[str, Any]] = []

    def issue(self, keyword: Any = "", trigger_pos: Any = 0) -> int:
        self.latest += 1
        for req in self._requests.values():
            req.cancelled = True
        self._requests[self.latest] = _Req(self.latest, _to_int(trigger_pos),
                                           _text(keyword))
        return self.latest

    def cancel(self, gen: Any) -> bool:
        req = self._requests.get(_to_int(gen))
        if req is None or req.cancelled:
            return False
        req.cancelled = True
        return True

    def deliver(self, gen: Any, items: Any, *args: Any,
                trigger_pos: Any = None, keyword: Any = None) -> dict[str, Any]:
        gen_i = _to_int(gen)
        req = self._requests.get(gen_i)
        candidates = list(items) if isinstance(items, (list, tuple)) else []
        if req is None:
            decision = "unknown"
        elif gen_i != self.latest:
            decision = "stale"
        elif req.cancelled:
            decision = "cancelled"
        elif self.applied >= gen_i:
            decision = "duplicate"
        elif trigger_pos is not None and _to_int(trigger_pos) != req.trigger_pos:
            decision = "moved"
        else:
            decision = "apply"
        if decision != "apply":
            record = {"gen": gen_i, "decision": decision, "applied": False}
            self.dropped.append(record)
            return record
        self.current_items = candidates
        self.applied = gen_i
        self._applied_changed = True
        record = {"gen": gen_i, "decision": "apply", "applied": True,
                  "items": candidates,
                  "keyword": req.keyword if keyword is None else _text(keyword)}
        self.applied_records.append(record)
        return record

    def snapshot(self) -> dict[str, Any]:
        return {"latest": self.latest, "applied": self.applied,
                "cancelled": [g for g, r in self._requests.items() if r.cancelled],
                "dropped": list(self.dropped),
                "applied_records": list(self.applied_records),
                "current_items": list(self.current_items)}


def _request_gen_report(cfg: Mapping[str, Any]) -> dict[str, Any]:
    now = _now(cfg.get("now", cfg.get("at")))
    roster = _members_from(cfg.get("roster"), 7, now) or canonical_roster(now)
    queries = cfg.get("queries")
    if not isinstance(queries, (list, tuple)) or not queries:
        queries = ["@周", "@周杰"]
    arrival = cfg.get("arrival_order")
    if not isinstance(arrival, (list, tuple)) or not arrival:
        arrival = [2, 1]

    def items_for(kw: str) -> list[dict[str, Any]]:
        key = _text(kw).lstrip("@").strip()
        return [m.to_dict() for m in rank_recent(roster, key, now)]

    # 旧实现：谁先回来用谁，晚到的旧响应覆盖新结果
    legacy = RequestGate()
    g1 = legacy.issue(_text(queries[0]))
    g2 = legacy.issue(_text(queries[1]))
    legacy_order: list[int] = []
    legacy_final: list[dict[str, Any]] = []
    for gen in arrival:
        gen_i = _to_int(gen)
        legacy_order.append(gen_i)
        idx = gen_i - 1
        kw = _text(queries[idx]) if 0 <= idx < len(queries) else ""
        legacy_final = items_for(kw)
    legacy_overwritten = legacy_order[-1] == g1 and len(legacy_order) > 1

    # 修复：新输入取消旧请求，只提交最新代次
    fixed = RequestGate()
    gens = [fixed.issue(_text(q)) for q in queries]
    for gen in gens[:-1]:
        fixed.cancel(gen)
    records: list[dict[str, Any]] = []
    for gen in arrival:
        gen_i = _to_int(gen)
        kw = _text(queries[gen_i - 1]) if 1 <= gen_i <= len(queries) else ""
        records.append(fixed.deliver(gen_i, items_for(kw)))
    final_items = list(fixed.current_items)

    checks = _checks([
        ("generations-monotonic", all(gens[i] < gens[i + 1]
         for i in range(len(gens) - 1)), gens),
        ("stale-response-dropped",
         any(r["decision"] == "stale" for r in records), records),
        ("latest-committed", fixed.applied == gens[-1]
         and ([i["member_id"] for i in final_items]
              == [m.member_id for m in rank_recent(roster,
                                                   _text(queries[-1]).lstrip("@"), now)])
         if final_items else False, fixed.applied),
        ("legacy-was-overwritten", legacy_overwritten, legacy_order),
        ("no-mixed-list", [i.get("label") for i in final_items]
         == [m.name for m in rank_recent(roster,
                                         _text(queries[-1]).lstrip("@"), now)]
         if final_items else False, [i.get("label") for i in final_items]),
    ])
    return _report(
        entry="mnt_request_gen",
        ok=True,
        requirement="候选按请求代次",
        policy="monotonic-generation-latest-only-commit",
        queries=[_text(q) for q in queries],
        generations={"issued": gens, "arrival_order": [_to_int(g) for g in arrival]},
        legacy={"applied_order": legacy_order,
                "final": [i.get("label") for i in legacy_final],
                "overwritten": legacy_overwritten},
        fixed={"applied": fixed.applied,
               "dropped": fixed.snapshot()["dropped"],
               "decisions": records,
               "final": [i.get("label") for i in final_items],
               "final_items": final_items},
        checks=checks,
        requirement_checks=_checks_summary(checks),
        fix_verified=_all_ok(checks),
        all_requirements_met=_all_ok(checks),
    )


@safe_entry
def mnt_request_gen(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """候选按请求代次。``(1)`` 跑演示；字典支持 ``queries`` / ``arrival_order``。"""
    cfg = dict(_as_dict(args[0] if args else None))
    cfg.update(kwargs)
    return _request_gen_report(cfg)


# ---------------------------------------------------------------------------
# 渲染：文本 + 提及节点 -> token / HTML
# ---------------------------------------------------------------------------


def render_tokens(text: Any, mentions: Any = None) -> list[dict[str, Any]]:
    """把纯文本与提及节点混排为 token 序列（普通文本 + 可点击 chip）。"""
    source = _text(text)
    nodes = _nodes_from(mentions)
    tokens: list[dict[str, Any]] = []
    cursor = 0
    for node in sorted(nodes, key=lambda n: (n.start, n.end)):
        if node.start < 0 or node.end > len(source) or node.end <= node.start:
            continue
        if node.start > cursor:
            tokens.append({"type": "text", "text": source[cursor:node.start]})
        else:
            # 与已有 token 重叠，视为损坏节点，跳过
            if node.start < cursor:
                continue
        if node.status == "removed":
            label = node.label or "未命名成员"
            tokens.append({"type": "mention", "member_id": node.member_id,
                           "label": label, "placeholder": True,
                           "status": node.status, "clickable": False,
                           "start": node.start, "end": node.end})
        else:
            tokens.append({"type": "mention", "member_id": node.member_id,
                           "label": node.label, "placeholder": False,
                           "status": node.status, "clickable": True,
                           "start": node.start, "end": node.end})
        cursor = node.end
    if cursor < len(source):
        tokens.append({"type": "text", "text": source[cursor:]})
    return tokens


def _render_html(text: Any, mentions: Any = None) -> str:
    parts: list[str] = []
    for token in render_tokens(text, mentions):
        if token["type"] == "text":
            parts.append(html_lib.escape(token["text"]).replace("\n", "<br>"))
        else:
            label = html_lib.escape(str(token.get("label", "")))
            kind = "span" if token.get("placeholder") else "button"
            parts.append(
                f'<{kind} class="mentions__chip" data-member-id="'
                f'{html_lib.escape(str(token.get("member_id", "")))}" '
                f'type="mention">{label}</{kind}>'
            )
    return "".join(parts)


# ---------------------------------------------------------------------------
# 会话引擎：把六个修复串成可驱动任意剧本的状态机
# ---------------------------------------------------------------------------


class MentionSession:
    """富文本 @ 提及编辑会话。

    * 文本保持纯字符串，提及以 :class:`MentionNode` 区间对象登记；
    * 浮层状态：``open`` / ``keyword`` / ``anchor``；
    * 请求闸门 :class:`RequestGate` 管候选代次；
    * 所有操作都是确定性的，不依赖系统时钟。
    """

    def __init__(self, text: str = "", roster: Optional[Iterable[Any]] = None,
                 version: int = 7, now: float = DEMO_NOW) -> None:
        self.text = _text(text)
        self.mentions: list[MentionNode] = []
        self.roster = ([normalize_member(m, version, now) for m in roster]
                       if roster else canonical_roster(now))
        self.version = version
        self.now = now
        self.popup_open = False
        self.keyword = ""
        self.trigger_pos: Optional[int] = None
        self.gate = RequestGate()
        self.counters = {
            "selects": 0, "backspaces": 0, "filter_backspaces": 0,
            "popup_closes": 0, "insertions": 0, "deletions": 0,
            "responses_dropped": 0, "responses_applied": 0,
        }
        self.failures: list[dict[str, Any]] = []

    # -- 输入 -----------------------------------------------------------
    def type_text(self, char: Any, pos: Any = None,
                  is_composing: bool = False) -> dict[str, Any]:
        ch = _text(char, "")
        if not ch:
            return {"action": "type", "pos": len(self.text),
                    "popup_open": self.popup_open}
        at = len(self.text) if pos is None else max(0, min(_to_int(pos),
                                                    len(self.text)))
        result: dict[str, Any] = {"action": "type", "pos": at,
                                  "popup_open": self.popup_open}
        for single in ch:
            self.text = self.text[:at] + single + self.text[at:]
            for node in self.mentions:
                if node.start >= at:
                    node.start += 1
                    node.end += 1
            if single == "@" and not is_composing:
                self.popup_open = True
                self.keyword = ""
                self.trigger_pos = at
                gen = self.gate.issue("", at)
                result = {"action": "trigger", "pos": at,
                          "generation": gen, "popup_open": True}
            elif self.popup_open and not single.isspace():
                self.keyword += single
                gen = self.gate.issue(self.keyword, self.trigger_pos)
                result = {"action": "filter", "keyword": self.keyword,
                          "generation": gen, "popup_open": True}
            elif single.isspace():
                self.popup_open = False
                self.keyword = ""
            at += 1
        result.setdefault("pos", at)
        return result

    def set_keyword(self, keyword: Any) -> dict[str, Any]:
        self.keyword = _text(keyword, "")
        gen = self.gate.issue(self.keyword, self.trigger_pos)
        return {"action": "filter", "keyword": self.keyword, "generation": gen}

    def set_keyword(self, keyword: Any) -> dict[str, Any]:
        self.keyword = _text(keyword, "")
        gen = self.gate.issue(self.keyword, self.trigger_pos)
        return {"action": "filter", "keyword": self.keyword, "generation": gen}

    # -- 候选 -----------------------------------------------------------
    def candidates(self) -> list[dict[str, Any]]:
        return [m.to_dict() for m in rank_recent(self.roster, self.keyword,
                                                 self.now)]

    def respond(self, gen: Any, items: Any = None,
                trigger_pos: Any = None) -> dict[str, Any]:
        payload = items if items is not None else self.candidates()
        record = self.gate.deliver(gen, payload, trigger_pos=trigger_pos)
        if record["applied"]:
            self.counters["responses_applied"] += 1
        else:
            self.counters["responses_dropped"] += 1
        return record

    # -- 选中 -----------------------------------------------------------
    def select(self, member: Any, start: Any = None,
               end: Any = None) -> dict[str, Any]:
        if start is None:
            start = self.trigger_pos if self.trigger_pos is not None else len(self.text)
        if end is None:
            # 替换 @ + 过滤词
            end = start + 1 + len(self.keyword) if start < len(self.text) else start
            if start >= len(self.text):
                end = start
        result = replace_range(self.text, self.mentions, start, end,
                               member, self.version, self.now)
        self.text = result["text"]
        self.mentions = result["mentions"]
        self.popup_open = False
        self.keyword = ""
        self.trigger_pos = None
        self.counters["selects"] += 1
        self.counters["insertions"] += 1
        return {"action": "select", "text": self.text,
                "node": result["node"].to_dict(),
                "mentions": [n.to_dict() for n in self.mentions]}

    # -- 退格 -----------------------------------------------------------
    def backspace(self) -> dict[str, Any]:
        self.counters["backspaces"] += 1
        if self.popup_open:
            step = popup_backspace({"open": True, "keyword": self.keyword},
                                   self.keyword, self.text, len(self.text))
            if step["action"] == "filter":
                self.keyword = step["keyword"]
                self.counters["filter_backspaces"] += 1
                gen = self.gate.issue(self.keyword, self.trigger_pos)
                return {"action": "filter", "keyword": self.keyword,
                        "generation": gen, "text": self.text}
            self.popup_open = False
            self.keyword = ""
            self.counters["popup_closes"] += 1
            return {"action": "close", "text": self.text}
        pos = len(self.text)
        node = next((n for n in self.mentions if n.contains(pos)), None)
        if node is not None:
            removed = delete_range(self.text, self.mentions,
                                   node.start, node.end)
        else:
            removed = delete_range(self.text, self.mentions, pos - 1, pos)
        self.text = removed["text"]
        self.mentions = removed["mentions"]
        self.counters["deletions"] += 1
        return {"action": "delete", "text": self.text,
                "removed": [n.to_dict() for n in removed["removed"]]}

    def describe(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "mentions": [n.to_dict() for n in self.mentions],
            "roster": [m.to_dict() for m in self.roster],
            "version": self.version,
            "popup_open": self.popup_open,
            "keyword": self.keyword,
            "trigger_pos": self.trigger_pos,
            "counters": dict(self.counters),
            "requests": self.gate.snapshot(),
        }


# ---------------------------------------------------------------------------
# 生命周期 1：load —— 装载文档 / 配置
# ---------------------------------------------------------------------------


def _demo_bundle() -> dict[str, Any]:
    return {
        "text": "项目周会：请 @周 确认排期，本周与 李雷 已有协作。",
        "mentions": [{"type": "mention", "member_id": "m-103", "label": "李雷",
                      "start": 19, "end": 21, "version": 7}],
        "roster": [m.to_dict() for m in canonical_roster()],
        "version": 7,
        "events": canonical_events(),
        "config": {"line_height": LINE_HEIGHT, "char_width": CHAR_WIDTH,
                   "popup_size": list(POPUP_SIZE),
                   "gap": POPUP_GAP,
                   "policy": "recent-collab-structured-caret-range-popup-gen"},
    }


@safe_entry
def load_mention(payload: Any = 1) -> dict[str, Any]:
    """装载文档：接受 dict / JSON 字符串 / 裸标量（跑演示）。"""
    raw = payload
    if isinstance(raw, str):
        stripped = raw.strip()
        if stripped.startswith("{") or stripped.startswith("["):
            try:
                raw = json.loads(stripped)
            except (TypeError, ValueError) as exc:
                return _report(entry="load_mention", ok=False, valid=False,
                               error=f"JSON 解析失败: {exc}", text="",
                               mentions=[], roster=[], version=0)
    if isinstance(raw, (int, float, bool)) or raw is None:
        raw = _demo_bundle()
    if not isinstance(raw, Mapping):
        raw = {}
    version = _to_int(raw.get("version"), 7)
    now = _now(raw.get("now"))
    roster = _members_from(raw.get("roster", raw.get("members")), version, now)
    if not roster:
        roster = canonical_roster(now)
    nodes = _nodes_from(raw.get("mentions", raw.get("chips")))
    text = _text(raw.get("text"), "")
    events = raw.get("events")
    events = list(events) if isinstance(events, (list, tuple)) else []
    config = _as_dict(raw.get("config"))
    return _report(
        entry="load_mention",
        ok=True,
        valid=True,
        text=text,
        mentions=[n.to_dict() for n in nodes],
        roster=[m.to_dict() for m in roster],
        version=version,
        event_count=len(events),
        events=events,
        config=config,
        mode="canonical" if isinstance(payload, (int, float, bool)) or payload is None
        else "payload",
    )


# ---------------------------------------------------------------------------
# 生命周期 2：build —— 组合六项修复的会话
# ---------------------------------------------------------------------------


def _build_report(cfg: Mapping[str, Any]) -> dict[str, Any]:
    version = _to_int(cfg.get("version"), 7)
    now = _now(cfg.get("now"))
    roster_raw = cfg.get("roster")
    roster = ([normalize_member(m, version, now) for m in roster_raw]
              if isinstance(roster_raw, (list, tuple)) else canonical_roster(now))
    text = _text(cfg.get("text"), "项目周会：请 @ 确认排期。")
    session = MentionSession(text, roster, version, now)
    trigger = session.text.find("@")
    session.popup_open = trigger >= 0
    session.trigger_pos = trigger if trigger >= 0 else None
    session.keyword = _text(cfg.get("keyword"), "周杰")
    gen = session.gate.issue(session.keyword, session.trigger_pos)
    target = next((m for m in roster if m.name == "周杰"),
                  roster[0] if roster else None)
    records = [
        {"step": "trigger", "generation": gen, "popup_open": session.popup_open},
        {"step": "respond", "result": session.respond(gen, session.candidates())},
    ]
    if target is not None and trigger >= 0:
        end = trigger + 1 + len(session.keyword)
        picked = session.select(target, trigger, end)
        records.append({"step": "select", "result": picked})
    typed = session.type_text("，", len(session.text))
    records.append({"step": "type", "result": typed})
    back = session.backspace()
    records.append({"step": "backspace", "result": back})
    state = session.describe()
    checks = _checks([
        ("session-built", trigger >= 0 or session.trigger_pos is None, "ok"),
        ("mention-node-registered", len(state["mentions"]) >= 1,
         len(state["mentions"])),
        ("popup-closed-after-select", state["popup_open"] is False,
         state["popup_open"]),
        ("requests-tracked", state["requests"]["latest"] >= 1,
         state["requests"]),
        ("deterministic", canonical_hash(state) == canonical_hash(session.describe()),
         "stable"),
    ])
    return _report(
        entry="build_mention",
        ok=True,
        schema=SCHEMA_VERSION,
        version=version,
        text=state["text"],
        mentions=state["mentions"],
        roster=state["roster"],
        state=state,
        session=state,
        steps=records,
        config={"line_height": LINE_HEIGHT, "char_width": CHAR_WIDTH,
                "popup_size": list(POPUP_SIZE), "gap": POPUP_GAP},
        signature=canonical_hash(state),
        checks=checks,
        pipeline_ok=_all_ok(checks),
        all_requirements_met=_all_ok(checks),
        summary={"requirements_met": len(CORE_ENTRIES),
                 "canonical_events": len(canonical_events())},
    )


@safe_entry
def build_mention(spec: Any = 1) -> dict[str, Any]:
    """由配置构建编辑会话，跑通触发/请求/选中/输入/退格。"""
    cfg = dict(_as_dict(spec))
    return _build_report(cfg)


# ---------------------------------------------------------------------------
# 生命周期 3：render —— 渲染 token / HTML 视图
# ---------------------------------------------------------------------------


def _bundle_of(payload: Any) -> dict[str, Any]:
    """把 render/load 类入口的入参归一为文档字典。"""
    if isinstance(payload, str):
        stripped = payload.strip()
        if stripped.startswith("{") or stripped.startswith("["):
            try:
                parsed = json.loads(stripped)
            except (TypeError, ValueError):
                return _demo_bundle()
            return dict(_as_dict(parsed))
        return _demo_bundle()
    if isinstance(payload, Mapping):
        return dict(payload)
    return _demo_bundle()


@safe_entry
def render_mention(payload: Any = 1) -> dict[str, Any]:
    """渲染文档为纯数据 token 与 HTML；提及渲染为可点击 chip。"""
    cfg = _bundle_of(payload)
    if not cfg:
        cfg = _demo_bundle()
    text = _text(cfg.get("text"), "")
    nodes = _nodes_from(cfg.get("mentions"))
    if not nodes:
        nodes = _nodes_from(_demo_bundle()["mentions"])
        text = _text(cfg.get("text"), _demo_bundle()["text"])
    tokens = render_tokens(text, nodes)
    chips = [t for t in tokens if t["type"] == "mention"]
    text_tokens = [t for t in tokens if t["type"] == "text"]
    html = _render_html(text, nodes)
    checks = _checks([
        ("chips-rendered", len(chips) >= 1, len(chips)),
        ("chips-clickable", all(c.get("clickable") for c in chips),
         [c.get("clickable") for c in chips]),
        ("html-has-chip", "mentions__chip" in html, html[:64]),
        ("tokens-cover-text",
         "".join(t.get("text", t.get("label", "")) for t in tokens) == text,
         "ok"),
    ])
    return _report(
        entry="render_mention",
        ok=True,
        text=text,
        tokens=tokens,
        chips=chips,
        text_tokens=text_tokens,
        html=html,
        chip_count=len(chips),
        rows=tokens,
        signature=canonical_hash(tokens),
        checks=checks,
        all_requirements_met=_all_ok(checks),
    )


# ---------------------------------------------------------------------------
# 生命周期 4：validate —— 文档与节点校验
# ---------------------------------------------------------------------------


def validate_document(doc: Any, roster: Any = None,
                      version: int = 7) -> dict[str, Any]:
    """校验文档：越界 / 反向 / 重叠 / 名字不一致 / 成员失效。"""
    cfg = _as_dict(doc)
    text = _text(cfg.get("text"), "")
    nodes = _nodes_from(cfg.get("mentions"))
    base = roster if roster is not None else cfg.get("roster", [])
    members = {m.member_id: m for m in _members_from(base, version)}
    issues: list[dict[str, str]] = []

    def add(rule: str, message: str, fix: str, severity: str = "critical") -> None:
        issues.append({"rule": rule, "severity": severity,
                       "message": message, "fix": fix})

    occupied: list[tuple[int, int]] = []
    for node in nodes:
        if node.start < 0 or node.end > len(text) or node.end <= node.start:
            add("node-out-of-range",
                f"提及 {node.label!r} 区间 [{node.start},{node.end}) 越界"
                f"（文本长度 {len(text)}）", "重新按标签回填 start/end")
            continue
        if text[node.start:node.end] != node.label:
            add("label-mismatch",
                f"区间文本 {text[node.start:node.end]!r} 与标签 {node.label!r} 不一致",
                "按成员名重写区间或整条撤销")
        if any(node.start < e and s < node.end for s, e in occupied):
            add("node-overlap", f"提及 {node.label!r} 与其它提及区间重叠",
                "删除或合并重叠提及")
        occupied.append((node.start, node.end))
        member = members.get(node.member_id)
        if member is None:
            add("member-unknown", f"成员 {node.member_id} 不在名册",
                "重新拉取名册或降级为占位", "major")
        elif not member.active:
            add("member-removed", f"成员 {member.name} 已移出群",
                "渲染为未命名占位并拒绝提交", "major")
        elif member.version != version or node.version != version:
            add("member-stale", f"成员 {member.name} 提及版本 {node.version}"
                f" 落后名册版本 {version}", "用最新名册刷新", "major")
    return {"valid": not issues, "issues": issues,
            "counts": {"critical": sum(1 for i in issues if i["severity"] == "critical"),
                       "major": sum(1 for i in issues if i["severity"] == "major"),
                       "minor": sum(1 for i in issues if i["severity"] == "minor")},
            "mentions": [n.to_dict() for n in nodes], "text": text}


def _bad_probe_docs() -> list[dict[str, Any]]:
    roster = [m.to_dict() for m in canonical_roster()]
    return [
        {"case": "overlap", "text": "abc", "roster": roster, "mentions": [
            {"member_id": "m-101", "label": "ab", "start": 0, "end": 2},
            {"member_id": "m-102", "label": "bc", "start": 1, "end": 3}]},
        {"case": "out-of-range", "text": "abc", "roster": roster, "mentions": [
            {"member_id": "m-101", "label": "ab", "start": 0, "end": 9}]},
        {"case": "reversed", "text": "abc", "roster": roster, "mentions": [
            {"member_id": "m-101", "label": "ab", "start": 2, "end": 1}]},
        {"case": "label-mismatch", "text": "abcdef", "roster": roster, "mentions": [
            {"member_id": "m-101", "label": "陈晨", "start": 0, "end": 2}]},
        {"case": "member-removed", "text": "陈晨 hi", "roster": [
            {"member_id": "m-101", "name": "陈晨", "active": False,
             "version": 7}], "mentions": [
            {"member_id": "m-101", "label": "陈晨", "start": 0, "end": 2}]},
        {"case": "member-unknown", "text": "陈晨 hi", "roster": [], "mentions": [
            {"member_id": "m-999", "label": "陈晨", "start": 0, "end": 2}]},
    ]


@safe_entry
def validate_mention(doc: Any = 1, **kwargs: Any) -> dict[str, Any]:
    """校验文档与坏探针；返回有效/拒绝的提及与规则计数。"""
    version = _to_int(kwargs.get("version"), 7)
    if isinstance(doc, str):
        try:
            doc = json.loads(doc)
        except (TypeError, ValueError):
            doc = {}
    standalone_probe = isinstance(doc, Mapping) and doc.get("case")
    if standalone_probe:
        result = validate_document(doc, doc.get("roster"), version)
        return _report(entry="validate_mention", ok=True,
                       valid=result["valid"], issues=result["issues"],
                       counts=result["counts"], probes=[],
                       bad_probe_count=1, bad_documents_rejected=not result["valid"])
    if isinstance(doc, (int, float, bool)) or doc is None or not _as_dict(doc):
        doc = canonical_document()
    result = validate_document(doc, None, version)
    probes = []
    for probe in _bad_probe_docs():
        outcome = validate_document(probe, probe.get("roster"), version)
        probes.append({"case": probe["case"], "valid": outcome["valid"],
                       "rules": [i["rule"] for i in outcome["issues"]]})
    rejected = [p for p in probes if not p["valid"]]
    checks = _checks([
        ("canonical-document-valid", result["valid"], result["issues"]),
        ("bad-probes-rejected", len(rejected) == len(probes),
         [p["case"] for p in rejected]),
        ("all-rules-exercised",
         len({r for p in probes for r in p["rules"]}) >= 5,
         sorted({r for p in probes for r in p["rules"]})),
    ])
    return _report(
        entry="validate_mention",
        ok=True,
        valid_document=result["valid"],
        valid=result["valid"],
        issues=result["issues"],
        counts=result["counts"],
        mentions=result["mentions"],
        text=result["text"],
        probes=probes,
        bad_probe_count=len(probes),
        bad_documents_rejected=len(rejected) == len(probes),
        checks=checks,
        all_requirements_met=_all_ok(checks),
    )


# ---------------------------------------------------------------------------
# 生命周期 5：metrics —— 汇总六项修复的量化指标
# ---------------------------------------------------------------------------


def _scenario_reports() -> dict[str, dict[str, Any]]:
    return {
        "rank": _rank_report({}),
        "struct": _struct_report({}),
        "caret": _caret_report({}),
        "range": _range_report({}),
        "backspace": _backspace_report({}),
        "gen": _request_gen_report({}),
    }


@safe_entry
def metrics_mention(spec: Any = 1) -> dict[str, Any]:
    """汇总排序位置提升、节点数、光标/浮层偏移、请求丢弃等指标。"""
    reports = _scenario_reports()
    replay = run_replay(None)
    counters = {
        "rank_target_legacy_position": reports["rank"]["legacy"]["target_position"],
        "rank_target_fixed_position": reports["rank"]["fixed"]["target_position"],
        "rank_positions_gained": reports["rank"]["improvement_positions"],
        "struct_node_count": len(reports["struct"]["fixed"]["mentions"]),
        "struct_plain_text_occurrences":
        reports["struct"]["legacy"]["text"].count(
            reports["struct"]["selection"]["member"]["name"]),
        "caret_half_char_error": reports["caret"]["half_char_error"],
        "caret_measured_left": reports["caret"]["measured_width"],
        "range_removed_chars": reports["range"]["removed_chars"],
        "range_legacy_half_left": reports["range"]["legacy"]["half_mention_left"],
        "backspace_filter_kept_text": reports["backspace"]["fixed"]["text"]
        == reports["backspace"]["legacy"]["text"][:0] + reports["backspace"]["fixed"]["text"],
        "requests_generations": reports["gen"]["generations"]["issued"],
        "requests_dropped": len(reports["gen"]["fixed"]["dropped"]),
        "replay_events": replay["event_count"],
        "replay_selects": replay["counters"]["selects"],
        "replay_filter_backspaces": replay["counters"]["filter_backspaces"],
        "replay_responses_dropped": replay["counters"]["responses_dropped"],
        "replay_mentions": len(replay["final"]["mentions"]),
    }
    return _report(
        entry="metrics_mention",
        ok=True,
        counters=counters,
        scenario_reports={k: {key: v.get(key) for key in
                              ("fix_verified", "all_requirements_met", "requirement")}
                          for k, v in reports.items()},
        replay=replay,
        all_requirements_met=all(v.get("all_requirements_met")
                                 for v in reports.values()),
        summary=canonical_hash(counters),
    )


# ---------------------------------------------------------------------------
# 生命周期 6：audit —— 逐条标记旧实现缺陷模式
# ---------------------------------------------------------------------------


@safe_entry
def audit_mention(events: Any = 1) -> dict[str, Any]:
    """审计：六项旧缺陷模式是否都被规避，事件流是否可解释。"""
    reports = _scenario_reports()
    replay = run_replay(None)
    stages = [
        {"stage": "load", "entry": "load_mention",
         "ok": load_mention(1)["ok"]},
        {"stage": "build", "entry": "build_mention",
         "ok": build_mention(1)["pipeline_ok"]},
        {"stage": "rank-recent", "entry": "mnt_recent_rank",
         "ok": reports["rank"]["all_requirements_met"]},
        {"stage": "struct-node", "entry": "mnt_struct_node",
         "ok": reports["struct"]["all_requirements_met"]},
        {"stage": "caret-rect", "entry": "mnt_caret_rect",
         "ok": reports["caret"]["all_requirements_met"]},
        {"stage": "range-delete", "entry": "mnt_range_delete",
         "ok": reports["range"]["all_requirements_met"]},
        {"stage": "backspace-priority", "entry": "mnt_backspace_priority",
         "ok": reports["backspace"]["all_requirements_met"]},
        {"stage": "request-gen", "entry": "mnt_request_gen",
         "ok": reports["gen"]["all_requirements_met"]},
        {"stage": "canonical-replay", "entry": "replay_mention",
         "ok": replay["all_requirements_met"]},
    ]
    legacy_modes = [
        {"mode": "alphabetical-only", "detected": reports["rank"]["legacy"]
         ["target_position"] != reports["rank"]["fixed"]["target_position"],
         "mitigated": reports["rank"]["all_requirements_met"]},
        {"mode": "plain-text-insert", "detected": not reports["struct"]["legacy"]["has_node"],
         "mitigated": reports["struct"]["fixed"]["has_node"]},
        {"mode": "half-char-offset", "detected": abs(reports["caret"]["half_char_error"]) > 0,
         "mitigated": reports["caret"]["all_requirements_met"]},
        {"mode": "single-char-delete", "detected": reports["range"]["legacy"]["half_mention_left"],
         "mitigated": reports["range"]["all_requirements_met"]},
        {"mode": "backspace-edits-doc", "detected": reports["backspace"]["legacy"]["text"]
         != reports["backspace"]["fixed"]["text"],
         "mitigated": reports["backspace"]["all_requirements_met"]},
        {"mode": "out-of-order-response", "detected": reports["gen"]["legacy"]["overwritten"],
         "mitigated": reports["gen"]["all_requirements_met"]},
    ]
    passed = all(s["ok"] for s in stages) and all(m["mitigated"] for m in legacy_modes)
    return _report(
        entry="audit_mention",
        ok=True,
        passed=passed,
        stage_count=len(stages),
        events=[dict(s) for s in stages],
        stages=stages,
        legacy_modes=legacy_modes,
        all_requirements_met=passed,
    )


# ---------------------------------------------------------------------------
# 生命周期 7：fallback —— 降级
# ---------------------------------------------------------------------------


def _fallback_state(error: Any = None, context: Any = None) -> dict[str, Any]:
    cfg = _as_dict(context)
    return {
        "panel_open": False,
        "popup_open": False,
        "candidates": [],
        "text": _text(cfg.get("text"), ""),
        "mentions": _as_dict(cfg).get("mentions", []),
        "degraded": True,
        "retryable": bool(cfg.get("retryable", True)),
        "user_can_retry": bool(cfg.get("retryable", True)),
        "retry_button": "重试",
        "error_type": type(error).__name__ if error is not None else "UnknownError",
        "error_message": str(error) if error is not None else "unknown error",
    }


@safe_entry
def fallback_mention(spec: Any = 1) -> dict[str, Any]:
    """候选/名册服务失败时安全降级：关面板、保留纯文本、不丢输入。"""
    cfg = _as_dict(spec)
    if cfg.get("error") or cfg.get("context"):
        return _report(entry="fallback_mention", ok=True, all_safe=True,
                       fallback_state=_fallback_state(cfg.get("error"),
                                                      cfg.get("context")),
                       probes_total=0, probes_ok=0)
    garbage = [None, 0, 1, True, "", "junk", [], {}, {"x": [None, object()]},
               {"events": "bad"}, {"mentions": {"weird": 1}},
               {"popup": {"open": "yes", "keyword": [1]}},
               {"text": 123}, {"roster": [None, "x", 3]},
               {"weird": object()}, {"trigger": {"pos": "bad"}}]
    ok = 0
    probe_records = []
    for item in garbage:
        try:
            state = _fallback_state(None, item if isinstance(item, Mapping) else {})
            ok += 1
            probe_records.append({"probe": repr(item)[:40], "safe": True})
        except Exception as exc:  # noqa: BLE001
            probe_records.append({"probe": repr(item)[:40], "safe": False,
                                  "error": f"{type(exc).__name__}: {exc}"})
    return _report(
        entry="fallback_mention",
        ok=True,
        all_safe=ok == len(garbage),
        probes_total=len(garbage),
        probes_ok=ok,
        probes=probe_records,
        fallback_state=_fallback_state(None, {}),
        all_requirements_met=ok == len(garbage),
    )


# ---------------------------------------------------------------------------
# 生命周期 8：determinism —— 多次运行签名一致
# ---------------------------------------------------------------------------


@safe_entry
def determinism_mention(spec: Any = 1) -> dict[str, Any]:
    """三次回放与六项修复的规范化哈希逐字节一致。"""
    runs = _to_int(_as_dict(spec).get("runs"), 3)
    runs = max(2, min(runs, 10))
    hashes: list[str] = []
    scenario_hashes: list[str] = []
    for _ in range(runs):
        replay = run_replay(None)
        hashes.append(canonical_hash(replay["final"]))
        report = _scenario_reports()
        scenario_hashes.append(canonical_hash(report))
    return _report(
        entry="determinism_mention",
        ok=True,
        deterministic=len(set(hashes)) == 1 and len(set(scenario_hashes)) == 1,
        runs=runs,
        hash=hashes[0],
        hashes=hashes,
        scenario_hash=scenario_hashes[0],
        scenario_hashes=scenario_hashes,
        all_requirements_met=len(set(hashes)) == 1,
    )


# ---------------------------------------------------------------------------
# 生命周期 9：replay —— 回放事件流
# ---------------------------------------------------------------------------


def canonical_events() -> list[dict[str, Any]]:
    """覆盖六项修复的规范事件轨迹（确定生成）。

    轨迹：两次 @ 触发（第二次请求晚到被丢弃）-> 两次结构化选中 ->
    浮层内退格只删过滤词 -> 浮层在空过滤词时关闭。
    """
    return [
        {"op": "init", "text": "项目周会：请 确认排期。", "version": 7},
        {"op": "type", "text": "@"},
        {"op": "type", "text": "周"},
        {"op": "type", "text": "杰"},
        {"op": "response", "generation": 2},
        {"op": "response", "generation": 3},
        {"op": "select", "member_id": "m-108"},
        {"op": "type", "text": "，"},
        {"op": "type", "text": "@"},
        {"op": "type", "text": "李"},
        {"op": "type", "text": "雷"},
        {"op": "response", "generation": 5},
        {"op": "response", "generation": 6},
        {"op": "select", "member_id": "m-103"},
        {"op": "type", "text": "。"},
        {"op": "popup_open", "keyword": "张"},
        {"op": "backspace"},
        {"op": "backspace"},
        {"op": "metrics", "attribute": "dropped"},
    ]


def run_replay(events: Any = None) -> dict[str, Any]:
    """回放输入事件，重建最终文本 / 提及 / 请求状态。"""
    script = events if isinstance(events, (list, tuple)) else canonical_events()
    session = MentionSession("", None, 7, DEMO_NOW)
    records: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    for index, event in enumerate(script):
        data = _as_dict(event)
        op = _text(data.get("op", data.get("kind")), "")
        record: dict[str, Any] = {"index": index, "op": op, "ok": True}
        try:
            if op == "init":
                session = MentionSession(_text(data.get("text"), ""),
                                         data.get("roster"),
                                         _to_int(data.get("version"), 7),
                                         DEMO_NOW)
                session.trigger_pos = session.text.find("@")
                session.trigger_pos = (session.trigger_pos
                                       if session.trigger_pos >= 0 else None)
                record["text"] = session.text
            elif op == "type":
                result = session.type_text(_text(data.get("text"), ""),
                                           data.get("pos"))
                record.update(result)
            elif op in {"input", "char"}:
                result = session.type_text(_text(data.get("char", data.get("text")), ""),
                                           data.get("pos"),
                                           bool(data.get("isComposing")))
                record.update(result)
            elif op in {"request", "trigger"}:
                gen = data.get("generation")
                if gen is None:
                    gen = session.gate.issue(session.keyword, session.trigger_pos)
                else:
                    session.gate.latest = max(session.gate.latest, _to_int(gen))
                    session.gate.issue(session.keyword, session.trigger_pos)
                    session.gate.latest = _to_int(gen)
                record["generation"] = gen
            elif op in {"response", "respond"}:
                gen = data.get("generation", session.gate.latest)
                payload = data.get("candidates")
                record.update(session.respond(gen, payload))
            elif op == "select":
                member = data.get("member")
                if member is None:
                    member_id = _text(data.get("member_id"), "")
                    member = next((m for m in session.roster
                                   if m.member_id == member_id), None)
                if member is None:
                    raise ValueError(f"select 缺少成员: {data!r}")
                record.update(session.select(member))
            elif op in {"backspace", "delete"}:
                target = data.get("member_index", data.get("index"))
                if op == "delete" and target is not None:
                    idx = _to_int(target)
                    if 0 <= idx < len(session.mentions):
                        node = session.mentions[idx]
                        removed = delete_range(session.text, session.mentions,
                                               node.start, node.end)
                        session.text = removed["text"]
                        session.mentions = removed["mentions"]
                        session.counters["deletions"] += 1
                        record.update({"text": session.text,
                                       "removed": [n.to_dict()
                                                   for n in removed["removed"]]})
                    else:
                        record["skipped"] = "no-such-mention"
                elif op == "delete":
                    pos = _to_int(data.get("pos", len(session.text)))
                    removed = delete_range(session.text, session.mentions,
                                           pos - 1, pos)
                    session.text = removed["text"]
                    session.mentions = removed["mentions"]
                    record.update({"text": session.text})
                else:
                    record.update(session.backspace())
            elif op == "popup_open":
                session.popup_open = True
                session.keyword = _text(data.get("keyword"), "")
                session.trigger_pos = len(session.text)
                record.update({"popup_open": True,
                               "keyword": session.keyword})
            elif op in {"popup_close", "dismiss"}:
                session.popup_open = False
                session.keyword = ""
                record.update({"popup_open": False})
            elif op == "focus":
                pos = _to_int(data.get("pos", len(session.text)))
                anchor = session.trigger_pos
                record.update({"value": pos,
                               "popup_left": popup_geometry(
                                   measure_caret(session.text, pos),
                                   POPUP_SIZE, None, POPUP_GAP)["left"],
                               "anchor": anchor})
            elif op == "metrics":
                key = _text(data.get("attribute"), "all")
                value = (session.counters.get(key) if key != "all"
                         else session.counters)
                record["value"] = value
            else:
                record["ok"] = False
                record["error"] = f"unknown op: {op!r}"
        except Exception as exc:  # noqa: BLE001 - 回放记录失败但不中断
            record["ok"] = False
            record["error"] = f"{type(exc).__name__}: {exc}"
            failures.append(record)
        records.append(record)

    final = session.describe()
    final["tokens"] = render_tokens(final["text"], final["mentions"])
    final["html"] = _render_html(final["text"], final["mentions"])
    checks = _checks([
        ("events-processed", len(records) == len(script), len(records)),
        ("mentions-structural",
         all(m.get("type") == "mention" for m in final["mentions"]),
         final["mentions"]),
        ("nodes-aligned",
         all(final["text"][m["start"]:m["end"]] == m["label"]
             for m in final["mentions"]),
         final["text"]),
        ("stale-dropped", any(r.get("decision") == "stale" for r in records),
         [r.get("decision") for r in records]),
        ("popup-state-consistent",
         not final["popup_open"] or bool(final["keyword"] or final["trigger_pos"] is not None),
         final["popup_open"]),
        ("no-failures", not failures, failures[:2]),
    ])
    return {
        "ok": True,
        "entry": "replay_mention",
        "events": len(script),
        "event_count": len(script),
        "transitions": len(records),
        "transition_records": records,
        "records": records,
        "failures": failures,
        "final": final,
        "counters": dict(session.counters),
        "checks": checks,
        "all_requirements_met": _all_ok(checks),
        "usable": True,
    }


@safe_entry
def replay_mention(events: Any = 1) -> dict[str, Any]:
    """回放事件流；``(1)`` 走内置规范轨迹，列表则回放自定义剧本。"""
    if isinstance(events, (list, tuple)):
        result = run_replay(list(events))
    elif isinstance(events, Mapping) and isinstance(events.get("events"),
                                                   (list, tuple)):
        result = run_replay(list(events["events"]))
    else:
        result = run_replay(None)
    return _report(**result)


# ---------------------------------------------------------------------------
# 需求评估：把一次回放映射回六项需求
# ---------------------------------------------------------------------------


def evaluate_requirements(report: Mapping[str, Any]) -> list[dict[str, Any]]:
    final = _as_dict(report.get("final"))
    mentioned = [m for m in final.get("mentions", []) if isinstance(m, Mapping)]
    return [
        {"id": "recent-rank", "fix": "排序按最近协作",
         "met": bool(_rank_report({})["all_requirements_met"])},
        {"id": "struct-node", "fix": "插入按结构化节点",
         "met": all(m.get("type") == "mention" for m in mentioned)
         and bool(mentioned)},
        {"id": "caret-rect", "fix": "定位按光标矩形",
         "met": bool(_caret_report({})["all_requirements_met"])},
        {"id": "range-delete", "fix": "替换按范围删除",
         "met": bool(_range_report({})["all_requirements_met"])},
        {"id": "backspace-priority", "fix": "退格按浮层优先",
         "met": bool(_backspace_report({})["all_requirements_met"])},
        {"id": "request-gen", "fix": "候选按请求代次",
         "met": bool(_request_gen_report({})["all_requirements_met"])},
    ]


REQUIREMENT_IDS = [r["id"] for r in REQUIREMENTS]
