# pairwise-mention-popup

## 领域

应用开发

## 主题

富文本 @ 提及候选

## 说明

排序按最近协作、插入按结构化节点、定位按光标矩形、替换按范围删除、
退格按浮层优先、候选按请求代次。

## 目录

- `web/__init__.py`
- `web/mention.py`：15 个入口的完整实现（纯标准库、确定性、可 JSON 序列化、
  脏输入不抛异常），内含一套提及引擎：
  - 数据模型：`Member`（含 `last_collab` 最近协作时刻与拼音排序键）/
    `MentionNode`（结构化提及区间对象）/ `RequestGate`（请求代次闸门）/
    `MentionSession`（文本 + 提及 + 浮层 + 请求的可驱动会话）
  - 六个修复入口：`mnt_recent_rank` / `mnt_struct_node` / `mnt_caret_rect`
    / `mnt_range_delete` / `mnt_backspace_priority` / `mnt_request_gen`
  - 引擎原语：`rank_recent`（最近协作优先，同刻按字母稳定兜底）/
    `replace_range`（按范围替换 + 结构化节点 + 后续提及平移）/
    `measure_caret`（逐字符前进宽度测量、按 `\n` 折行）/
    `popup_geometry`（光标矩形锚定、上下翻转、视口钳制）/
    `delete_range`（与范围重叠的提及整体撤销）/
    `popup_backspace`（过滤词优先 -> 关闭浮层 -> 正文退格）/
    `render_tokens` / `_render_html`（提及渲染为可点击 chip）
  - 九个生命周期入口：`load_mention` / `build_mention` / `render_mention`
    / `validate_mention` / `metrics_mention` / `audit_mention` /
    `fallback_mention` / `determinism_mention` / `replay_mention`
- `tests/test_mention.py`：仓库自带 15 个契约用例（`fn(1) is not None`），
  内容原样保留、未修改
- `conftest.py`：把仓库根目录加入 `sys.path`

## 六个修复与函数对应

| 缺陷（简报场景） | 修复手段 | 入口 / 引擎函数 |
| --- | --- | --- |
| 候选按字母排序，最该选的同事排在最后 | 排序按最近协作（`last_collab` 倒序，同刻按拼音/字母稳定兜底，过滤非活跃成员） | `mnt_recent_rank` / `rank_recent` |
| 选中候选人后插入纯文本，没有可点击标签 | 插入按结构化节点（`MentionNode{mtype:"mention", member_id, label, start, end}`，并渲染为 chip） | `mnt_struct_node` / `replace_range` / `render_tokens` |
| 段落中间输入 @ 后浮层定位偏半个字宽 | 定位按光标矩形（逐字符前进宽度测量，直接以 `caret_rect.left/top` 为锚点；旧实现额外加 `CHAR_WIDTH/2`） | `mnt_caret_rect` / `measure_caret` / `popup_geometry` |
| 快速连续 @ 两人，第二人的标签覆盖第一人后面文字 | 替换按范围删除（把 `@关键词` 整段 `[start, end)` 替换为节点，后续提及坐标整体平移） | `mnt_range_delete` / `delete_range` / `replace_range` |
| 浮层打开时退格删掉正文而不是过滤词 | 退格按浮层优先（过滤词非空先删一字，为空则关闭浮层，浮层关闭后才退格正文） | `mnt_backspace_priority` / `popup_backspace` |
| 快速连续 @ 两人，晚到的旧候选套到新的 @ 上 | 候选按请求代次（单调代次、新请求取消旧请求、仅最新代次可提交，旧/取消/触发位置漂移的响应均丢弃） | `mnt_request_gen` / `RequestGate` |

九个生命周期入口复用同一套原语：`load` 装载文档/名册/事件（支持 JSON 字符串）；
`build` 构建会话并跑通 触发→请求→选中→输入→退格；`render` 输出 token 与 HTML；
`validate` 抓越界/反向/重叠/名字不一致/成员失效（6 个坏探针全部被拒）；
`metrics` 汇总排序提升、节点数、半字偏移、丢弃响应等指标；`audit` 逐条标记
六种旧缺陷模式（旧实现对照 + 修复证据）；`fallback` 对 16 种垃圾输入安全降级；
`determinism` 三次回放与六项场景哈希逐字节一致；`replay` 回放 19 帧规范事件
（含两次触发、两次选中、浮层退格与关窗）。

## 运行

```bash
python -m pytest -q
# 预期：15 passed

python3 -c "import web.mention as m; \
[print(f, '=>', getattr(m, f)(1).get('all_requirements_met')) for f in m.CORE_ENTRIES]"
# 预期：六个入口全部 => True
```

仓库外独立自检（不依赖 pytest，隔离模式可跑）：

```bash
python3 -I /home/zhangfeng/feedback/mention_selfcheck/behavior_check.py
# 预期末行：ALL PASS
```

初始状态：15 个用例全部失败（桩函数抛 `NotImplementedError`）。
当前状态：**15 passed**；仓库外自检 **326 项全部通过**。
