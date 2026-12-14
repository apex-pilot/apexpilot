#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成 sdk/docs/architecture.drawio（v2）

针对 v1 的两个问题做根治：
  ① 文字不换行 —— draw.io 自动换行按「空格」分词，纯中文长串无空格 => 溢出。
     改为在生成期按节点宽度、按显示宽度（中文=2 单位）显式插入 <br>，续行缩进。
  ② 线不流动 —— 所有连线加 draw.io 的 flowAnimation=1（配 dashed=1），
     在 draw.io 编辑器中呈现流动动画；并加 labelBackgroundColor 让标签不被线穿过。

内容与 v1 完全一致：9 个子包 / 逐文件清单 / 94 项能力矩阵 / 教程·API·示例·测试·打包，一项不落。
"""
import html, os, re, glob
from PIL import ImageFont

BASE = "/Users/lizhengzheng/Project/ai/ApexPilot/sdk"
SRC  = os.path.join(BASE, "apexpilot-framework/src/apexpilot")

NBSP = "\u00a0"

# ---- 用系统真实字体测宽（draw.io 在 macOS 上：英文 Helvetica≈Arial，中文 fallback PingFang）----
try:
    F_CN = ImageFont.truetype("/System/Library/Fonts/PingFang.ttc", 100, index=2)   # PingFang SC
except Exception:
    F_CN = ImageFont.truetype("/System/Library/Fonts/Supplemental/Arial Unicode.ttf", 100)
F_EN = ImageFont.truetype("/System/Library/Fonts/Supplemental/Arial.ttf", 100)
EM = 100.0


def is_cjk(ch):
    return ord(ch) >= 0x2E80


def tok_width(tok, fs):
    """一个 token 在字号 fs 下的真实像素宽度"""
    f = F_CN if (tok and is_cjk(tok[0])) else F_EN
    return f.getlength(tok) * fs / EM


TOKEN_RE = re.compile(r"""[A-Za-z0-9_\-./\[\]()+#@:=*'"~<>,;!?]+|[ \t]+|.""", re.S)
# 不允许出现在行首的标点（避免「孤标点」）
NO_START = "），。、；：！？》】」』…·%"


def wrap_lines(s, maxw, fs, nextw=None):
    """按真实像素宽度折行；nextw = 续行可用宽（扣掉悬挂缩进）"""
    s = (s or "").strip()
    if not s:
        return [""]
    if not maxw or maxw <= 0:
        return [s]
    nextw = maxw if nextw is None else nextw
    out, cur, w = [], "", 0.0
    for tok in TOKEN_RE.findall(s):
        if not tok.strip():          # 空白 token：只在行内保留，不单独成行
            continue
        tw = tok_width(tok, fs)
        limit = maxw if not out else nextw
        slack = 6 if tok[0] in NO_START else 0     # 标点不许行首 => 允许少量超出
        if cur and w + tw > limit + slack:
            out.append(cur.rstrip())
            cur, w = "", 0.0
        if tw > limit and not cur:    # 单个超长 token（长英文标识符）强制切
            for ch in tok:
                cwid = tok_width(ch, fs)
                if cur and w + cwid > limit:
                    out.append(cur)
                    cur, w = "", 0.0
                cur += ch
                w += cwid
        else:
            cur += tok
            w += tw
    if cur.strip():
        out.append(cur.rstrip())
    return out or [""]


def esc_plain(s, maxw=None, fs=12, indent=True):
    """折行 + XML 转义；`|` 为手工断行符；续行加 3 个不换行空格做悬挂缩进"""
    ind = NBSP * 3
    ind_w = tok_width(ind, fs) if indent else 0.0
    lines = []
    for para in str(s).split("|"):
        ls = wrap_lines(para, maxw, fs, nextw=(maxw - ind_w) if maxw else None) if maxw else [para]
        for i, ln in enumerate(ls):
            lines.append((ind + ln) if (indent and i) else ln)
    return html.escape("\n".join(lines), quote=True).replace("\n", "&lt;br&gt;")


def parse_fs(style, d=12):
    m = re.search(r"fontSize=(\d+)", style)
    return int(m.group(1)) if m else d


# =============================================================
#  文件树取样（保证不遗漏任何一项）
# =============================================================
def relfiles(root, sub, exts=(".py",)):
    p = os.path.join(root, sub)
    out = []
    if not os.path.isdir(p):
        return out
    for dp, dirs, files in os.walk(p):
        dirs[:] = [d for d in dirs if d not in ("__pycache__",)]
        for f in files:
            if f.endswith(exts):
                out.append(os.path.relpath(os.path.join(dp, f), p))
    return sorted(out)


def flat(pat, base=BASE):
    """递归匹配（** 生效），只返回文件"""
    return sorted(os.path.relpath(x, base)
                  for x in glob.glob(os.path.join(base, pat), recursive=True) if os.path.isfile(x))


# =============================================================
#  styles
# =============================================================
TITLE      = "text;html=1;fontSize=22;fontStyle=1;fontColor=#0B2545;align=left;verticalAlign=middle;"
SUBTITLE   = "text;html=1;fontSize=12;fontColor=#5A6472;align=left;verticalAlign=middle;"
HULL       = "rounded=1;whiteSpace=wrap;html=1;fillColor=#F4F5F7;strokeColor=#C7CDD6;verticalAlign=top;fontStyle=1;fontSize=15;fontColor=#0B2545;arcSize=6;"
HULL_LEG   = "rounded=1;whiteSpace=wrap;html=1;fillColor=#FFFFFF;strokeColor=#C7CDD6;verticalAlign=top;fontStyle=1;fontSize=13;fontColor=#0B2545;arcSize=6;"
EXT_HULL   = "rounded=1;whiteSpace=wrap;html=1;fillColor=#FAFAFA;strokeColor=#B9C0C9;dashed=1;verticalAlign=top;fontStyle=1;fontSize=14;fontColor=#4A5568;arcSize=6;"
GREEN_BAR  = "rounded=1;whiteSpace=wrap;html=1;fillColor=#C6E0B4;strokeColor=#A9D08E;fontColor=#1F4E1B;fontStyle=1;fontSize=12;arcSize=10;"
GREEN_HULL = "rounded=1;whiteSpace=wrap;html=1;fillColor=#E2EFDA;strokeColor=#A9D08E;verticalAlign=top;fontStyle=1;fontSize=14;fontColor=#375623;arcSize=6;"
GREEN_LEAF = "rounded=1;whiteSpace=wrap;html=1;fillColor=#70AD47;strokeColor=#548235;fontColor=#FFFFFF;fontStyle=1;fontSize=12;"
GREEN_SOFT = "rounded=1;whiteSpace=wrap;html=1;fillColor=#F5F8F2;strokeColor=#A9D08E;fontColor=#375623;fontSize=11;"
BLUE_BOX   = "rounded=1;whiteSpace=wrap;html=1;fillColor=#2E75B6;strokeColor=#1F4E79;fontColor=#FFFFFF;verticalAlign=top;fontStyle=1;fontSize=14;arcSize=6;"
BLUE_CHIP  = "rounded=1;whiteSpace=wrap;html=1;fillColor=#DEEBF7;strokeColor=#9DC3E6;fontColor=#1F4E79;fontSize=11;"
ORANGE_BOX = "rounded=1;whiteSpace=wrap;html=1;fillColor=#ED9B33;strokeColor=#C87B14;fontColor=#FFFFFF;verticalAlign=top;fontStyle=1;fontSize=14;arcSize=6;"
ORANGE_CHIP= "rounded=1;whiteSpace=wrap;html=1;fillColor=#FDEBD0;strokeColor=#F0B27A;fontColor=#7E4E13;fontSize=11;"
PURPLE_BOX = "rounded=1;whiteSpace=wrap;html=1;fillColor=#7E57C2;strokeColor=#5E35B1;fontColor=#FFFFFF;verticalAlign=top;fontStyle=1;fontSize=14;arcSize=6;"
PURPLE_CHIP= "rounded=1;whiteSpace=wrap;html=1;fillColor=#EDE7F6;strokeColor=#B39DDB;fontColor=#4527A0;fontSize=11;"
GREY_CHIP  = "rounded=1;whiteSpace=wrap;html=1;fillColor=#FFFFFF;strokeColor=#B9C0C9;fontColor=#334155;fontSize=11;verticalAlign=middle;"
GREY_SOFT  = "rounded=1;whiteSpace=wrap;html=1;fillColor=#F0F2F5;strokeColor=#D0D5DC;fontColor=#334155;fontSize=11;"
TXT_LIST   = "text;html=1;fontSize=11;fontColor=#1F4E79;align=left;verticalAlign=top;spacingLeft=2;"
TXT_LIST_D = "text;html=1;fontSize=11;fontColor=#595959;align=left;verticalAlign=top;spacingLeft=2;"

# --- 流动连线：dashed + flowAnimation（draw.io「Flow animation」） ---
_E = ("edgeStyle=orthogonalEdgeStyle;rounded=1;html=1;dashed=1;dashPattern=6 4;"
      "flowAnimation=1;labelBackgroundColor=#FFFFFF;fontSize=11;fontStyle=1;")
FLOW       = _E + "strokeColor=#2E75B6;strokeWidth=2.5;fontColor=#1F4E79;"
FLOW_RET   = _E + "strokeColor=#7E57C2;strokeWidth=2.2;fontColor=#4527A0;"
FLOW_KN    = _E + "strokeColor=#70AD47;strokeWidth=2.2;fontColor=#375623;"
FLOW_DEP   = _E + "strokeColor=#B9C0C9;strokeWidth=1.6;fontColor=#5A6472;fontStyle=0;fontSize=10;"

EDGE_MAXW = 130     # 连线标签折行像素宽


# =============================================================
#  Page
# =============================================================
class Page:
    def __init__(self, pid, name, pw, ph):
        self.pid, self.name, self.pw, self.ph = pid, name, pw, ph
        self.cells, self.n = [], 0

    def _id(self, pre):
        self.n += 1
        return "%s%s%d" % (pre, self.pid, self.n)

    def _cell(self, cid, value_xml, style, x, y, w, h):
        self.cells.append('<mxCell id="%s" value="%s" style="%s" vertex="1" parent="1">'
                          '<mxGeometry x="%s" y="%s" width="%s" height="%s" as="geometry"/></mxCell>'
                          % (cid, value_xml, style, x, y, w, h))

    def node(self, value, x, y, w, h, style, id=None, wrap=True):
        cid = id or self._id("n")
        f = parse_fs(style)
        self._cell(cid, esc_plain(value, (w - 14) if wrap else 0, f), style, x, y, w, h)
        return cid

    def node_raw(self, value_xml, x, y, w, h, style, id=None):
        cid = id or self._id("n")
        self._cell(cid, value_xml, style, x, y, w, h)
        return cid

    def edge(self, src, tgt, label="", style=FLOW):
        cid = self._id("e")
        self.cells.append('<mxCell id="%s" value="%s" style="%s" edge="1" source="%s" target="%s" parent="1">'
                          '<mxGeometry relative="1" as="geometry"/></mxCell>'
                          % (cid, esc_plain(label, 130, 11, indent=False), style, src, tgt))
        return cid

    def xml(self):
        return ('<diagram id="%s" name="%s"><mxGraphModel dx="1700" dy="1200" grid="1" gridSize="10" guides="1" '
                'tooltips="1" connect="1" arrows="1" fold="1" page="1" pageScale="1" pageWidth="%s" pageHeight="%s" '
                'math="0" shadow="0" adaptiveColors="auto"><root><mxCell id="0"/><mxCell id="1" parent="0"/>%s'
                '</root></mxGraphModel></diagram>'
                % (self.pid, html.escape(self.name), self.pw, self.ph, "".join(self.cells)))


def file_block(p, title, files, x, y, w, cols, box_style, txt_style=TXT_LIST,
               header=44, line=17, pad=14):
    """文件清单块：先按列宽折好每一行，再据此算高度（列内不会溢出/重叠）"""
    fs = parse_fs(txt_style)
    colw = (w - 20) // cols
    cw_px = colw - 12
    per = max(1, (len(files) + cols - 1) // cols)
    col_lines = []
    for c in range(cols):
        chunk = files[c * per:(c + 1) * per]
        lines = []
        for f in chunk:
            ls = wrap_lines(f, cw_px, fs)
            for i, ln in enumerate(ls):
                lines.append(html.escape((NBSP * 2 + ln) if i else ln, quote=True))
        col_lines.append(lines)
    rows = max(1, max((len(l) for l in col_lines), default=1))
    h = header + rows * line + pad
    p.node(title + "  (%d)" % len(files), x, y, w, h, box_style)
    for c in range(cols):
        if col_lines[c]:
            p.node_raw("&lt;br&gt;".join(col_lines[c]), x + 10 + c * colw, y + header,
                       colw, rows * line + 6, txt_style)
    return h


pages = []

# ============================== P1 总览 ==============================
p = Page("p1", "1 · 总体架构总览（含数据流向）", 1720, 1240)
SUBPKGS = ("adapters", "agentkit", "cli", "contract", "gateway", "kernel", "modules", "plugin", "providers")
total = sum(len(relfiles(SRC, s)) for s in SUBPKGS) + len(glob.glob(os.path.join(SRC, "*.py")))
p.node("ApexPilot Framework SDK · 总体架构总览 —— Python Agent 框架（装包不需任何第三方库）（9 个子包 · %d 个源文件 · 94 项能力）" % total,
       40, 12, 1620, 38, TITLE, wrap=False)
p.node("dependencies = [] 只表示「装包不需第三方库」，不等于没有第三方库：能力型第三方在 extras 里按需安装；各层实现可自由使用第三方库。|"
       "粗蓝 = 主流程流动线，紫虚线 = 流式回传，绿虚线 = 知识召回，灰虚线 = 外部依赖读写。",
       40, 52, 1620, 40, SUBTITLE, wrap=False)

# --- A 外部依赖 ---
ext_hull = p.node("外部依赖 / 第三方服务（装包不需第三方；能力按需装 extras：http · chroma · milvus · postgres · mysql · parsers，不装则不加载）",
                  360, 96, 1010, 150, EXT_HULL)
ext = [
    ("沙箱后端|进程内 · 子进程 · Docker", 382, 196),
    ("对象存储 / MCP|Local Store · MCP Server", 588, 196),
    ("关系库 / 缓存|SQLite · PG · MySQL · Redis", 794, 196),
    ("向量库|Chroma · Milvus · 内存", 1000, 196),
    ("LLM 供应商|OpenAI 兼容 · Anthropic", 1206, 144),
]
ext_ids = {}
for txt, x, w in ext:
    ext_ids[txt.split("|")[0]] = p.node(txt, x, 146, w, 78, GREY_CHIP)

# --- B 平台条 ---
b_know  = p.node("知识检索平台 Knowledge —— BM25 + 向量双路召回 · RRF 融合 · 重排 rerank", 360, 272, 490, 56, GREEN_BAR)
b_model = p.node("模型网关 Model Gateway —— 多供应商路由 · 回退 · 熔断 · 超时 · 配额 · 缓存", 880, 272, 490, 56, GREEN_BAR)

# --- C 左列 调用方 ---
hull_caller = p.node("调用方 / 宿主应用|（framework 被嵌入处）", 40, 366, 290, 690, GREEN_HULL)
callers = [
    ("多轮对话产品|SDK 调用入口 · 会话 API", 410),
    ("Dashboard 控制台|SDK 调用入口 · 能力面板", 554),
    ("demo_server 示例|ASGI 服务样板", 698),
    ("ops_assistant 运维助手|多智能体端到端样板", 842),
]
for txt, y in callers:
    p.node(txt, 58, y, 254, 128, GREEN_SOFT)

# --- D 中部 SDK 大容器 ---
sdk_hull = p.node("ApexPilot Framework SDK —— 核心分层：接入 → 网关 → 内核 → Agent 运行时 → 业务模块 → 适配层",
                  360, 366, 1010, 690, HULL)

d1 = p.node("adapters/http —— HTTP 接入层", 380, 440, 310, 200, BLUE_BOX)
for i, t in enumerate(["create_asgi_app（ASGI 应用）", "Router · Response（路由/响应）",
                       "Middleware 中间件链 · 认证钩子", "WebSocket · 静态资源"]):
    p.node(t, 396, 492 + i * 34, 278, 28, BLUE_CHIP)

d2 = p.node("gateway —— 网关层", 700, 440, 310, 200, BLUE_BOX)
for i, t in enumerate(["auth 认证 · tenant 租户", "ratelimit 限流 · quota 配额",
                       "tool_bridge 工具桥 · policy 策略", "a2a · mcp · jsonrpc · event(SSE/WS)"]):
    p.node(t, 716, 492 + i * 34, 278, 28, BLUE_CHIP)

d3 = p.node("kernel —— 内核层（不得依赖上层包）", 1020, 440, 330, 200, BLUE_BOX)
for i, t in enumerate(["应用工厂 create_app · Settings · ABI",
                       "事件总线 · 追踪 Trace · 指标 Metrics",
                       "策略 Policy · RBAC · 审计 Audit",
                       "存储 Storage · 调度 Scheduler · 插件 Plugin",
                       "计量 Metering · 预算 Budget",
                       "取消 Cancellation · 租约 Lease · 队列"]):
    p.node(t, 1036, 490 + i * 26, 298, 24, BLUE_CHIP)

d4 = p.node("agentkit —— 智能体运行时（核心引擎）", 380, 660, 630, 195, BLUE_BOX)
ak = [
    "Agent 循环 agent.py", "引擎与图 engine/ · graph", "工具调用 tool · tiering",
    "MCP 客户端 mcp/ · OAuth", "检查点 checkpoint/", "审批中断 approval/",
    "上下文压缩 compress · context", "记忆召回 memory · recall", "重放 replay/",
    "沙箱 sandbox/", "流式 stream/", "结构化 structured · prompt",
]
for i, t in enumerate(ak):
    r, c = divmod(i, 3)
    p.node(t, 396 + c * 204, 710 + r * 36, 192, 32, BLUE_CHIP)

d5 = p.node("providers —— 模型供应商", 1020, 660, 330, 195, ORANGE_BOX)
for i, t in enumerate(["openai_compat · anthropic", "factory 工厂 · fallback 回退",
                       "breaker 熔断 · timeout 超时"]):
    p.node(t, 1036, 716 + i * 44, 298, 36, ORANGE_CHIP)

d6 = p.node("modules —— 业务模块", 380, 870, 310, 176, ORANGE_BOX)
for i, t in enumerate(["知识库 knowledge", "记忆 memory", "对话 chat", "连接器 connector", "定时 schedule", "应用装配 app"]):
    r, c = divmod(i, 2)
    p.node(t, 396 + c * 146, 918 + r * 42, 142, 36, ORANGE_CHIP)

d7 = p.node("adapters —— 适配层", 700, 870, 310, 176, ORANGE_BOX)
for i, t in enumerate(["嵌入 embedding", "向量 vector", "记忆存储 memory", "会话池 session", "SQLite / 关系库 sql", "对象存储 object_store"]):
    r, c = divmod(i, 2)
    p.node(t, 716 + c * 146, 914 + r * 34, 142, 28, ORANGE_CHIP)

d8 = p.node("cli · contract · plugin —— 工具链", 1020, 870, 330, 176, PURPLE_BOX)
for i, t in enumerate(["apex · doctor 自检", "init 脚手架 scaffold", "契约检查 contract", "插件运行时 plugin", "插件守卫 guard", "静态插件 static"]):
    r, c = divmod(i, 2)
    p.node(t, 1034 + c * 152, 918 + r * 42, 146, 36, PURPLE_CHIP)

# --- E 右列 边界 ---
p.node("框架边界|（不代做 · 由宿主实现）", 1380, 366, 280, 690, GREEN_HULL)
for i, t in enumerate(["账号体系 / 组织模型", "计费与配额结算", "长任务执行队列（Celery / K8s Job）",
                       "资产版本管理 / 文件上传链路", "学习型检索融合 / 标注数据", "产品前端 / 运营后台"]):
    p.node(t, 1396, 414 + i * 106, 248, 92, GREEN_SOFT)

# --- 数据流边（全部为流动线） ---
p.edge(hull_caller, d1, "① 调用 · HTTP 请求")
p.edge(d1, d2, "② 中间件链")
p.edge(d2, d3, "③ App 装配 · ctx")
p.edge(d3, d4, "④ AgentRunner 执行")
p.edge(d4, d5, "⑤ 模型调用")
p.edge(d5, b_model, "⑥ 路由到模型网关")
p.edge(b_model, ext_ids["LLM 供应商"], "⑦ 真实调用")
p.edge(d4, d6, "⑧ 工具 · 召回")
p.edge(d6, d7, "⑨ 持久化")
p.edge(sdk_hull, ext_hull, "⑩ 读写外部依赖（DB · 向量库 · 对象存储 · MCP · 沙箱）", FLOW_DEP)
p.edge(d6, b_know, "知识检索召回", FLOW_KN)
p.edge(d4, d2, "⑪ SSE/WS 流式回传", FLOW_RET)
p.edge(d2, hull_caller, "⑫ 响应宿主", FLOW_RET)

# --- 图例 ---
p.node("数据流向图例", 360, 1076, 1010, 148, HULL_LEG)
p.node("■ 蓝色流动线 = 主流程：请求 → 接入 → 网关 → 内核 → Agent → 模型 → 业务 → 适配 → 存储|"
       "■ 紫色流动虚线 = 流式回传：Agent 事件 → SSE / WebSocket → 宿主|"
       "■ 绿色流动虚线 = 知识检索召回：modules 知识库 ↔ 知识检索平台|"
       "■ 灰色流动虚线 = 外部依赖读写：适配层 ↔ DB / 向量库 / 沙箱后端|"
       "■ 依赖语义：dependencies = [] 表示装包不需第三方 · 能力型依赖在 extras · 各层实现可自由引入第三方库|"
       "所有连线均启用 draw.io「Flow animation」，在 draw.io 编辑器 / 桌面版中呈流动动画。",
       380, 1112, 970, 108, "text;html=1;fontSize=12;align=left;verticalAlign=top;fontColor=#334155;")
pages.append(p)

# ============================== P2 数据流主线 ==============================
p = Page("p2", "2 · 请求生命周期 · 数据流主线", 1720, 780)
p.node("请求生命周期 · 端到端数据流（编号即执行顺序；每个阶段标注 SDK 中的落点与读取/写入的数据）", 40, 14, 1620, 38, TITLE, wrap=False)

row1 = [
    ("① 宿主发起请求|产品前端 / SDK 客户端|入参：会话 + 消息 + 身份", 40, 90, GREEN_LEAF),
    ("② adapters/http 接入|ASGI App · Router · Middleware|产出：Request 对象", 318, 90, BLUE_BOX),
    ("③ gateway 网关|认证 → 租户 → 限流 → 工具桥|读：auth token / tenant", 596, 90, BLUE_BOX),
    ("④ kernel 装配|create_app → App.ctx|读：Settings / 策略 / ABI", 874, 90, BLUE_BOX),
    ("⑤ agentkit 执行|AgentRunner 循环 + 工具调用|读：checkpoint / 审批策略", 1152, 90, BLUE_BOX),
    ("⑥ 流式回传|event gateway → SSE / WebSocket|Agent 事件逐条推送", 1430, 90, PURPLE_BOX),
]
ids = {}
for txt, x, y, st in row1:
    ids[txt.split("|")[0]] = p.node(txt, x, y, 250, 136, st)
a_ = [ids[t[0].split("|")[0]] for t in row1]
for i in range(5):
    p.edge(a_[i], a_[i + 1], "%s→%s" % ("①②③④⑤"[i], "②③④⑤⑥"[i]))
p.edge(a_[5], a_[0], "⑥→① 响应返回", FLOW_RET)

br = [
    ("外部依赖|DB · Redis · 向量库 · 对象存储", 40, 306, GREY_CHIP),
    ("adapters 适配层|向量 · 存储 · 会话池 · 对象存储", 318, 306, ORANGE_BOX),
    ("modules 业务模块|知识库 · 记忆 · 对话 · 连接器", 596, 306, ORANGE_BOX),
    ("工具 / MCP / 沙箱|工具调用 · MCP 客户端 · 四类沙箱", 874, 306, BLUE_BOX),
    ("providers 模型供应商|路由 · 回退 · 熔断 · 缓存", 1152, 306, ORANGE_BOX),
    ("LLM / 向量 / 重排服务|OpenAI 兼容 · Anthropic · DeepSeek", 1430, 306, GREY_CHIP),
]
bids = {}
for txt, x, y, st in br:
    bids[txt.split("|")[0]] = p.node(txt, x, y, 250, 136, st)
p.edge(a_[4], bids["providers 模型供应商"], "⑦ 模型调用")
p.edge(bids["providers 模型供应商"], bids["LLM / 向量 / 重排服务"], "⑧ 真实调用")
p.edge(a_[4], bids["工具 / MCP / 沙箱"], "⑨ 工具执行")
p.edge(a_[4], bids["modules 业务模块"], "⑩ 知识/记忆召回")
p.edge(bids["modules 业务模块"], bids["adapters 适配层"], "⑪ 读写")
p.edge(bids["adapters 适配层"], bids["外部依赖"], "⑫ 落库/取数", FLOW_DEP)

p.node("状态与持久化关键字：|"
       "· kernel：Execution / ExecutionState / Trace / TraceTree / Audit / Metering / Budget / Lease / WorkQueue|"
       "· agentkit：Checkpoint（断点续跑）· Approval（审批中断）· Replay（确定性重放）· Idempotency（幂等）|"
       "· 会话与流：Session 池 · Stream Session/Handle/Events · 事件先落库再推送，断线可续|"
       "· 记忆与知识：memory 项带 TTL / scope · knowledge chunking → embedding → 向量库，双路召回后 RRF 融合",
       40, 482, 1620, 130, HULL_LEG)
pages.append(p)

# ============================== P3 kernel + 工具链 ==============================
p = Page("p3", "3 · kernel 内核层 / 工具链 · 逐文件", 1720, 700)
p.node("kernel 内核层 —— 应用工厂、事件、追踪、策略、RBAC、审计、指标、存储、调度、插件、ABI、计量（%d 个源文件）"
       % len(relfiles(SRC, "kernel")), 40, 14, 1620, 38, TITLE, wrap=False)
h = file_block(p, "apexpilot/kernel  —— 内核全部文件", relfiles(SRC, "kernel"), 40, 60, 1620, 4, BLUE_BOX)
y2 = 60 + h + 26
file_block(p, "apexpilot/contract —— 插件契约检查", relfiles(SRC, "contract"), 40, y2, 520, 2, PURPLE_BOX)
file_block(p, "apexpilot/cli —— 命令行", relfiles(SRC, "cli"), 580, y2, 520, 2, PURPLE_BOX)
file_block(p, "apexpilot/plugin —— 插件运行时", relfiles(SRC, "plugin"), 1120, y2, 540, 2, PURPLE_BOX)
pages.append(p)

# ============================== P4 agentkit ==============================
ak_files = relfiles(SRC, "agentkit")
p = Page("p4", "4 · agentkit Agent 运行时 · 逐文件", 1720, 680)
p.node("agentkit —— Agent 循环 / 引擎与图 / 工具 / MCP / 检查点 / 审批 / 压缩 / 召回 / 重放 / 沙箱 / 流式（%d 个源文件）"
       % len(ak_files), 40, 14, 1620, 38, TITLE, wrap=False)
file_block(p, "apexpilot/agentkit —— 全部文件（含子包 approval / checkpoint / engine / mcp / replay / sandbox / stream）",
           ak_files, 40, 60, 1620, 5, BLUE_BOX)
pages.append(p)

# ============================== P5 gateway ==============================
gw = relfiles(SRC, "gateway")
p = Page("p5", "5 · gateway 接入层 · 逐文件", 1720, 620)
p.node("gateway —— HTTP 接入 / 认证 / 租户 / 限流 / 工具桥 / A2A / MCP / JSON-RPC / 事件 / 模型网关（%d 个源文件）"
       % len(gw), 40, 14, 1620, 38, TITLE, wrap=False)
file_block(p, "apexpilot/gateway —— 全部文件（含子包 a2a / auth / event / mcp / model / ratelimit / tenant / tool_bridge）",
           gw, 40, 60, 1620, 5, BLUE_BOX)
pages.append(p)

# ============================== P6 modules / adapters / providers ==============================
p = Page("p6", "6 · modules / adapters / providers · 逐文件", 1720, 780)
p.node("业务模块 modules · 适配层 adapters · 模型供应商 providers", 40, 14, 1620, 38, TITLE, wrap=False)
h = file_block(p, "apexpilot/modules —— 知识库 / 记忆 / 对话 / 连接器 / 定时 / 应用装配", relfiles(SRC, "modules"), 40, 60, 1620, 4, ORANGE_BOX)
y2 = 60 + h + 26
file_block(p, "apexpilot/adapters —— 嵌入 / 向量 / 记忆 / 会话 / SQLite / 对象存储 / HTTP / 关系库",
           relfiles(SRC, "adapters"), 40, y2, 1000, 3, ORANGE_BOX)
file_block(p, "apexpilot/providers —— 模型供应商", relfiles(SRC, "providers"), 1060, y2, 600, 2, ORANGE_BOX)
pages.append(p)

# ============================== P7 能力矩阵 ==============================
FEAT = os.path.join(BASE, "workbench/features")
groups = []
for d in sorted(os.listdir(FEAT)):
    fp = os.path.join(FEAT, d)
    if os.path.isdir(fp):
        names = sorted(x[:-5] for x in os.listdir(fp) if x.endswith(".yaml"))
        groups.append((d, names))
tot = sum(len(n) for _, n in groups)
p = Page("p7", "7 · 能力矩阵（%d 项 / %d 模块）" % (tot, len(groups)), 1720, 960)
p.node("能力矩阵 —— %d 项能力按 %d 个模块组织；每项都在 manifest 里声明输入输出与错误路径，并有可现场运行的面板（契约测试守门）"
       % (tot, len(groups)), 40, 14, 1620, 38, TITLE, wrap=False)
colw = (1620 - 5 * 3) // 6
ROW = 200
for i, (mod, names) in enumerate(groups):
    r, c = divmod(i, 6)
    x = 40 + c * (colw + 3)
    half = (len(names) + 1) // 2
    col_lines = []
    for cc in range(2):
        chunk = names[cc * half:(cc + 1) * half]
        lines = []
        for nm in chunk:
            ls = wrap_lines(nm, colw // 2 - 12, 11)
            for j, ln in enumerate(ls):
                lines.append(html.escape((NBSP * 2 + ln) if j else ln, quote=True))
        col_lines.append(lines)
    rows = max(1, max(len(l) for l in col_lines))
    hh = 36 + rows * 16 + 12
    p.node("%s（%d）" % (mod, len(names)), x, 60 + r * ROW, colw, hh, GREEN_HULL)
    for cc in range(2):
        if col_lines[cc]:
            p.node_raw("&lt;br&gt;".join(col_lines[cc]), x + 8 + cc * (colw // 2),
                       60 + r * ROW + 36, colw // 2 - 8, rows * 16 + 6, TXT_LIST_D)
pages.append(p)

# ============================== P8 工程与生态 ==============================
t_files  = flat("tests/**/*.py")
d_files  = flat("docs/**/*.md")
ex_files = flat("examples/**/*.py")
wb_files = flat("workbench/features/**/*.yaml")
sc_files = flat("scripts/*")
rt_files = flat("*.toml") + flat("*.md") + flat("*.lock") + flat("*.txt") + flat("*.cfg") + flat("Makefile") + flat("LICENSE")
p = Page("p8", "8 · 工程 · 测试 · 文档 · 生态（逐文件）", 1720, 1200)
p.node("工程与质量体系 —— 测试 %d 个文件；文档 %d 篇；示例 %d 个；能力面板 manifest %d 项；脚本 %d 个"
       % (len(t_files), len(d_files), len(ex_files), len(wb_files), len(sc_files)),
       40, 14, 1620, 38, TITLE, wrap=False)
h1 = file_block(p, "tests/ —— 测试体系（conftest / fixtures / 假 MCP 服务 / 逐模块用例）",
                t_files, 40, 60, 1620, 6, BLUE_BOX)
y2 = 60 + h1 + 26
h2 = file_block(p, "docs/ —— 教程 / API 参考 / 评审", d_files, 40, y2, 520, 2, PURPLE_BOX)
h3 = file_block(p, "examples/ —— 样板工程", ex_files, 580, y2, 520, 2, GREEN_HULL)
h4 = file_block(p, "scripts/ —— 质量门禁与运维脚本", sc_files, 1120, y2, 270, 1, GREY_SOFT)
h5 = file_block(p, "根目录 —— 打包与工程配置", rt_files, 1410, y2, 270, 1, GREY_SOFT)
y3 = y2 + max(h2, h3, h4, h5) + 26
file_block(p, "workbench/features —— 能力面板 manifest（%d 项 YAML 契约，按模块分目录）" % len(wb_files),
           wb_files, 40, y3, 1620, 6, GREEN_HULL)
pages.append(p)

# =============================================================
def fit(p, pad=44):
    """按实际内容自适应页高，避免内容被裁掉"""
    mx = 0.0
    for c in p.cells:
        m = re.search(r'<mxGeometry x="[-\d.]+" y="([-\d.]+)" width="[-\d.]+" height="([-\d.]+)"', c)
        if m:
            mx = max(mx, float(m.group(1)) + float(m.group(2)))
    p.ph = max(p.ph, int(mx + pad))


for pg in pages:
    fit(pg)

xml = '<mxfile host="app.diagrams.net" type="device">' + "".join(pg.xml() for pg in pages) + "</mxfile>"
out = os.path.join(BASE, "docs/architecture.drawio")
with open(out, "w", encoding="utf-8") as f:
    f.write(xml)
print("written:", out, len(xml), "bytes; src total =", total, "; pages =", len(pages))
for pg in pages:
    print("  -", pg.name, "cells:", len(pg.cells),
          "edges:", sum(1 for c in pg.cells if ' edge="1"' in c),
          "flowAnimation:", sum(1 for c in pg.cells if "flowAnimation=1" in c),
          "br:", sum(c.count("&lt;br&gt;") for c in pg.cells))
