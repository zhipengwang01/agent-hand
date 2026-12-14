# -*- coding: utf-8 -*-
"""语义线（v0.3 第四条线）：UI Automation 控件树语义操作，吸收 agent-desktop 的长处。

分流约定（四条线各管一格，批量脚本里可混用）：
  网页        → CDP 线（cdp.py，DOM 级定位）
  原生应用    → 语义线优先（本模块，按控件 ref 操作，不依赖像素），失败退坐标线
  自绘 UI     → 坐标线（wininput.py，截图＋坐标＋剪贴板粘贴；自绘控件树近乎为空）
  状态/取证   → 眼睛（state.py 心跳＋scope.py 圈定截图）

与既有围栏完全一致（改这里不许破例）：
  - 快照必须圈定 window（窗口标题子串），无圈定直接拒绝（SCOPE_REQUIRED），不给整桌面树；
    目标窗口标题命中敏感词 → SENSITIVE_WINDOW（与 shot 同口径，复用 scope.py 的词表判断）。
  - 元素名/值做隐私截断：超长文本疑似文档正文 → 截断；Document 元素的值（正文本体）不回传；
    密码框的值永不回传。
  - ref 只对「最近一次快照」有效：快照序号＋快照根元素双绑定；动作前校验元素存活且仍在
    快照根的树内（后端 is_within），任一不符报 STALE_REF——不猜、不重试、不乱点
    （agent-desktop 踩过的坑：ref 失效后盲点）。归属判定不用 hwnd 相等：附属对话框
    （另存为）的元素归对话框自身、UWP（设置）的元素在 CoreWindow 下而快照根是
    ApplicationFrameWindow，hwnd 口径两种情形都误杀（2026-11-12 验收 1/2 实证）。
  - 写操作（uia_click/uia_type）由执行器按 observe-only 管辖；锁屏由执行器统一拒绝（LOCKED）。

后端抽象（可注入）：Windows 走 ComUIABackend（ctypes 直调 UIAutomationCore 的 COM 接口，
零新依赖——不引 pywin32 / uiautomation / comtypes）；非 Windows 与单测走 FakeUIABackend，
使全部逻辑能在云端 Linux 跑测。真后端接口：

  find_window(title_substr) -> {"hwnd","title","rect"} | None
  tree(hwnd)                -> 原始节点树（根 = 窗口本身），节点字段：
                               {native, name, control_type(int), value, rect, enabled,
                                is_password, patterns[list], children[list]}
  is_alive(native)          -> bool
  window_of(native)         -> hwnd | None
  is_within(native, root)   -> bool：native 是否仍在以 root 为根的树内（含 root 自身）
  activate(native, pattern) -> None，pattern ∈ {invoke, toggle, selection_item}；
                               不支持时抛 UIAError(PATTERN_UNSUPPORTED)
  set_value(native, text)   -> None；不支持 Value 模式时抛 UIAError(PATTERN_UNSUPPORTED)
  get_value(native)         -> str | None
  set_focus(native)         -> None
  reset()                     -> 可选：新快照前释放上一批原生句柄
"""
import scope as scope_mod
import winutil

IS_WIN = winutil.IS_WIN

# 元素名/值超过此长度视为疑似正文，只回截断版（与证据面同等谨慎）
NAME_MAX = 80
VALUE_MAX = 80
# 单窗口快照可交互元素上限（设计稿性能目标：防大树卡死），可由 config.uia_max_elements 覆盖
DEFAULT_MAX_ELEMENTS = 400

# UIA ControlType ID -> 名称（只列本线关心的；未列出按 Unknown(id) 回）
CONTROL_TYPE_NAMES = {
    50000: "Button", 50001: "Calendar", 50002: "CheckBox", 50003: "ComboBox",
    50004: "Edit", 50005: "Hyperlink", 50006: "Image", 50007: "ListItem",
    50008: "List", 50009: "Menu", 50010: "MenuBar", 50011: "MenuItem",
    50012: "ProgressBar", 50013: "RadioButton", 50014: "ScrollBar", 50015: "Slider",
    50016: "Spinner", 50017: "StatusBar", 50018: "Tab", 50019: "TabItem",
    50020: "Text", 50021: "ToolBar", 50022: "ToolTip", 50023: "Tree",
    50024: "TreeItem", 50025: "Custom", 50026: "Group", 50027: "Thumb",
    50028: "DataGrid", 50029: "DataItem", 50030: "Document", 50031: "SplitButton",
    50032: "Window", 50033: "Pane", 50034: "Header", 50035: "HeaderItem",
    50036: "Table", 50037: "TitleBar", 50038: "Separator",
}

# 可交互控件类型（剪枝保留集）：容器类（Pane/Group/List/Tab/Menu…）只遍历不收录
INTERACTIVE_TYPES = {
    50000,  # Button
    50002,  # CheckBox
    50003,  # ComboBox
    50004,  # Edit
    50005,  # Hyperlink
    50007,  # ListItem
    50011,  # MenuItem
    50013,  # RadioButton
    50015,  # Slider
    50016,  # Spinner
    50019,  # TabItem
    50024,  # TreeItem
    50029,  # DataItem
    50030,  # Document（记事本/富文本编辑区常为此型，走 Value 模式填值）
    50031,  # SplitButton
}

# 激活优先级：Invoke > Toggle > SelectionItem（设计稿 §2）
ACTIVATE_ORDER = ("invoke", "toggle", "selection_item")
SUPPORTED_PATTERNS = ("invoke", "toggle", "selection_item", "value")


class UIAError(Exception):
    """语义线错误：code 与执行器 _Fail 的错误码口径一致（如 STALE_REF）。"""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


def control_type_name(type_id):
    return CONTROL_TYPE_NAMES.get(type_id, "Unknown(%s)" % type_id)


def _truncate(text, limit):
    if text is None:
        return None
    text = str(text)
    if len(text) > limit:
        return text[:limit] + "…[截断]"
    return text


def sanitize_name(name):
    """元素名隐私截断：超长疑似正文 → 截断（标签本身保留可读性）。"""
    return _truncate(name, NAME_MAX) or ""


def sanitize_value(node):
    """元素值隐私规则：密码框永不回值；Document 的值是正文本体不回；其余超长截断。"""
    if node.get("is_password"):
        return None
    if node.get("control_type") == 50030:  # Document
        return None
    return _truncate(node.get("value"), VALUE_MAX)


def is_interactive(node):
    """剪枝判据：控件类型在保留集，或暴露任一可操作模式（兜底收编非标控件）。"""
    if node.get("control_type") in INTERACTIVE_TYPES:
        return True
    pats = node.get("patterns") or []
    return any(p in SUPPORTED_PATTERNS for p in pats)


class SemanticLine:
    """语义线逻辑层（平台无关）：快照剪枝、ref 注册表、存活校验、动作分发。"""

    def __init__(self, backend=None, sensitive_words=(), max_elements=DEFAULT_MAX_ELEMENTS):
        self.backend = backend
        self.sensitive_words = list(sensitive_words or ())
        self.max_elements = int(max_elements) if max_elements else DEFAULT_MAX_ELEMENTS
        self._seq = 0
        self._snap = None  # {"id","hwnd","title","records": {ref: record}, "order": [ref,...]}

    @classmethod
    def from_config(cls, cfg):
        """按 config 建线：Windows 备真 COM 后端（构造失败降级为不可用），其余平台后端为空。"""
        backend = None
        if IS_WIN:
            try:
                backend = ComUIABackend()
            except Exception:
                backend = None
        return cls(backend=backend,
                   sensitive_words=cfg.get("sensitive_title_words", ()),
                   max_elements=cfg.get("uia_max_elements", DEFAULT_MAX_ELEMENTS))

    # -- 快照 --
    def snapshot(self, window):
        if not window or not str(window).strip():
            raise UIAError("SCOPE_REQUIRED", "uia_snapshot 必须圈定 window（窗口标题子串），拒绝整桌面树")
        if self.backend is None:
            raise UIAError("UIA_UNAVAILABLE", "语义线后端不可用（非 Windows 或 COM 初始化失败）")
        win = self.backend.find_window(str(window))
        if not win:
            raise UIAError("WINDOW_NOT_FOUND", "找不到标题含 %r 的窗口" % window)
        if scope_mod.is_sensitive_title(win.get("title"), self.sensitive_words):
            raise UIAError("SENSITIVE_WINDOW", "目标窗口标题疑似敏感（密码/凭据类），拒绝读取控件树")
        reset = getattr(self.backend, "reset", None)
        if callable(reset):
            reset()  # 释放上一批原生句柄；旧 ref 随注册表整体作废
        raw = self.backend.tree(win["hwnd"])
        records = {}
        order = []
        state = {"truncated": False, "stop": False}

        def walk(node, depth, parent_ref, force=False):
            if state["stop"]:
                return
            ref = None
            if force or is_interactive(node):
                if len(order) >= self.max_elements:
                    state["truncated"] = True
                    state["stop"] = True
                    return
                ref = "r%d" % (len(order) + 1)
                records[ref] = {
                    "ref": ref,
                    "native": node.get("native"),
                    "name": sanitize_name(node.get("name")),
                    "control_type": control_type_name(node.get("control_type")),
                    "control_type_id": node.get("control_type"),
                    "value": sanitize_value(node),
                    "rect": list(node.get("rect") or []),
                    "enabled": bool(node.get("enabled", True)),
                    "patterns": [p for p in (node.get("patterns") or []) if p in SUPPORTED_PATTERNS],
                    "depth": depth,
                    "parent": parent_ref,
                }
                order.append(ref)
            child_parent = ref if ref else parent_ref
            for child in node.get("children") or []:
                if state["stop"]:
                    return
                walk(child, depth + 1, child_parent)

        walk(raw, 0, None, force=True)  # 根（窗口本身）恒收录，占 r1
        self._seq += 1
        self._snap = {"id": self._seq, "hwnd": win["hwnd"], "title": win.get("title"),
                      "records": records, "order": order,
                      "root_native": records[order[0]]["native"] if order else None}
        return {
            "snapshot_id": self._seq,
            "window": {"hwnd": win["hwnd"], "title": win.get("title"), "rect": win.get("rect")},
            "count": len(order),
            "truncated": state["truncated"],
            "elements": [self._public(records[r]) for r in order],
        }

    # -- 查找（只查最近快照，不再触碰真实树） --
    def find(self, name=None, control_type=None):
        if self._snap is None:
            raise UIAError("NO_SNAPSHOT", "尚无快照，先执行 uia_snapshot")
        if not name and control_type is None:
            raise UIAError("BAD_PARAM", "uia_find 需要 name 或 control_type 之一")
        for ref in self._snap["order"]:
            rec = self._snap["records"][ref]
            if name and str(name).lower() not in rec["name"].lower():
                continue
            if control_type is not None:
                if isinstance(control_type, int):
                    if rec["control_type_id"] != control_type:
                        continue
                elif rec["control_type"].lower() != str(control_type).lower():
                    continue
            return self._public(rec)
        return None

    # -- 动作 --
    def click(self, ref):
        rec = self._resolve(ref)
        for pat in ACTIVATE_ORDER:
            if pat in rec["patterns"]:
                self.backend.activate(rec["native"], pat)
                return {"ref": ref, "name": rec["name"], "via": pat, "rect": rec["rect"]}
        cx, cy = _rect_center(rec["rect"])
        hint = "可退坐标线 click_at [%d, %d]（rect 中心）" % (cx, cy) if cx is not None else "且无可用 rect 退坐标线"
        raise UIAError("PATTERN_UNSUPPORTED",
                       "元素 %s（%s）无 Invoke/Toggle/SelectionItem 模式；%s" % (ref, rec["name"], hint))

    def set_text(self, ref, text, paste_fallback=None):
        rec = self._resolve(ref)
        if "value" in rec["patterns"]:
            try:
                self.backend.set_value(rec["native"], text)
                return {"ref": ref, "name": rec["name"], "via": "value", "chars": len(text)}
            except UIAError as e:
                if e.code != "PATTERN_UNSUPPORTED":
                    raise
                # Value 模式快照时在、执行时没了 → 落到粘贴退路（与设计稿一致）
        if paste_fallback is not None:
            self.backend.set_focus(rec["native"])
            paste_fallback(text)
            return {"ref": ref, "name": rec["name"], "via": "paste_fallback", "chars": len(text)}
        raise UIAError("PATTERN_UNSUPPORTED",
                       "元素 %s（%s）无 Value 模式且未提供粘贴退路" % (ref, rec["name"]))

    # -- 内部 --
    def _resolve(self, ref):
        """ref 存活校验：必须属于最近快照、元素还活着、且仍在快照根的树内；任一不符
        STALE_REF。归属走后端 is_within（根元素祖先校验）；后端无此法时退回
        window_of 与快照 hwnd 比对。"""
        if self._snap is None:
            raise UIAError("STALE_REF", "尚无快照（或已被新快照取代），ref %s 无效" % ref)
        rec = self._snap["records"].get(ref)
        if rec is None:
            raise UIAError("STALE_REF", "ref %s 不属于最近快照 #%d" % (ref, self._snap["id"]))
        if not self.backend.is_alive(rec["native"]):
            raise UIAError("STALE_REF", "ref %s 的元素已消失（界面已变），请重新 uia_snapshot" % ref)
        is_within = getattr(self.backend, "is_within", None)
        if callable(is_within):
            root_native = self._snap.get("root_native")
            if root_native is None or not is_within(rec["native"], root_native):
                raise UIAError("STALE_REF", "ref %s 的元素已不在原快照窗口的控件树内，请重新 uia_snapshot" % ref)
        elif self.backend.window_of(rec["native"]) != self._snap["hwnd"]:
            raise UIAError("STALE_REF", "ref %s 的元素已不属于原窗口，请重新 uia_snapshot" % ref)
        return rec

    @staticmethod
    def _public(rec):
        return {k: rec[k] for k in ("ref", "name", "control_type", "control_type_id",
                                    "value", "rect", "enabled", "patterns", "depth", "parent")}


def _rect_center(rect):
    if rect and len(rect) == 4:
        return int(rect[0] + rect[2] / 2), int(rect[1] + rect[3] / 2)
    return None, None


class FakeUIABackend:
    """假后端（云端单测/自检用）：内存里的窗口与控件树，可杀元素、搬窗口、记录调用。

    windows: [{"hwnd": int, "title": str, "rect": [x,y,w,h], "tree": 节点}]
    节点字段同后端接口约定（native 为任意可哈希标识，树内唯一）。
    """

    def __init__(self, windows):
        self.windows = {}
        self._nodes = {}
        self._win_of = {}
        self.dead = set()
        self.calls = []            # ("activate", native, pattern) / ("set_value", native, text) / ("focus", native)
        self.fail_calls = set()    # (native, pattern|"value")：列了模式但调用时报 PATTERN_UNSUPPORTED
        for w in windows:
            self.windows[w["hwnd"]] = w
            self._index(w["tree"], w["hwnd"])

    def _index(self, node, hwnd):
        self._nodes[node["native"]] = node
        self._win_of[node["native"]] = hwnd
        for ch in node.get("children") or []:
            self._index(ch, hwnd)

    # -- 测试操纵杆 --
    def kill(self, native):
        self.dead.add(native)

    def move(self, native, hwnd):
        """把节点从原树摘下、挂到目标窗口树根之下（目标窗口不存在则悬空）：
        真实模拟「元素被搬离原窗口」——is_within 与 window_of 两种口径都随之变。"""
        node = self._nodes.get(native)
        if node is None:
            self._win_of[native] = hwnd
            return

        def detach(parent):
            ch = parent.get("children") or []
            for i, c in enumerate(ch):
                if c.get("native") == native:
                    del ch[i]
                    return True
                if detach(c):
                    return True
            return False

        for w in self.windows.values():
            if w["tree"] is not node and detach(w["tree"]):
                break
        target = self.windows.get(hwnd)
        if target is not None:
            target["tree"].setdefault("children", []).append(node)
            self._index(node, hwnd)
        else:
            self._win_of[native] = hwnd

    # -- 后端接口 --
    def find_window(self, title_substr):
        needle = str(title_substr).lower()
        for w in self.windows.values():
            if needle in (w.get("title") or "").lower():
                return {"hwnd": w["hwnd"], "title": w.get("title"), "rect": w.get("rect")}
        return None

    def tree(self, hwnd):
        return self.windows[hwnd]["tree"]

    def is_alive(self, native):
        return native in self._nodes and native not in self.dead

    def window_of(self, native):
        if not self.is_alive(native):
            return None
        return self._win_of.get(native)

    def is_within(self, native, root_native):
        if root_native not in self._nodes or native not in self._nodes:
            return False
        stack = [self._nodes[root_native]]
        while stack:
            n = stack.pop()
            if n.get("native") == native:
                return True
            stack.extend(n.get("children") or [])
        return False

    def _live_node(self, native):
        if not self.is_alive(native):
            raise UIAError("STALE_REF", "元素 %s 已消失" % (native,))
        return self._nodes[native]

    def activate(self, native, pattern):
        node = self._live_node(native)
        if pattern not in (node.get("patterns") or []) or (native, pattern) in self.fail_calls:
            raise UIAError("PATTERN_UNSUPPORTED", "元素 %s 不支持 %s 模式" % (native, pattern))
        self.calls.append(("activate", native, pattern))

    def set_value(self, native, text):
        node = self._live_node(native)
        if "value" not in (node.get("patterns") or []) or (native, "value") in self.fail_calls:
            raise UIAError("PATTERN_UNSUPPORTED", "元素 %s 不支持 Value 模式" % (native,))
        node["value"] = text
        self.calls.append(("set_value", native, text))

    def get_value(self, native):
        if not self.is_alive(native):
            return None
        return self._nodes[native].get("value")

    def set_focus(self, native):
        self._live_node(native)
        self.calls.append(("focus", native))


# ---------------------------------------------------------------------------
# Windows 真后端：ctypes 直调 UIAutomationCore COM（IUIAutomation / Element /
# ControlViewWalker / 各 Pattern），手写 vtable 调用，零新依赖。
# vtable 下标以 UIAutomationCore.dll 类型库实测为准（IUnknown 三件套占 0/1/2）；
# 注意 IUIAutomation 的 TLB 顺序与 .h 声明顺序不一致，详见下方常量区警告。
# 本机（Linux）只 import 不执行；真机验证见 tools/probe_uia.py 与下一棒验收。
# ---------------------------------------------------------------------------

# IUIAutomation 方法下标
# 警告：本接口的 vtable 顺序与 UIAutomationClient.h 的声明顺序不一致（BuildCache
# 变体与本体交错、walker 是 14–16 的 propertyget、ElementFromIAccessible 在 56）。
# 下列值以目标机 UIAutomationCore.dll 内嵌类型库实测为准（2026-11-12 TLB 枚举：
# 3 CompareElements、5 GetRootElement、6 ElementFromHandle、7 ElementFromPoint、
# 14 ControlViewWalker）。曾按头文件记忆误写 GetControlViewWalker=9——槽 9 真身是
# GetRootElementBuildCache（2 参），以 1 参调用即签名错位、access violation；
# 定位全程见 tests/test_uia.py::TestComPrototypes::test_ia_slots_match_tlb 注释。
_IA_COMPARE_ELEMENTS = 3
_IA_GET_ROOT = 5
_IA_ELEMENT_FROM_HANDLE = 6
_IA_GET_CONTROL_WALKER = 14
# IUIAutomationTreeWalker 方法下标
_TW_GET_PARENT = 3
_TW_GET_FIRST_CHILD = 4
_TW_GET_NEXT_SIBLING = 6
# IUIAutomationElement 方法下标
_EL_SET_FOCUS = 3
_EL_GET_PROPERTY = 10
_EL_GET_PATTERN = 16
# Pattern 方法下标（Invoke/Toggle/SelectionItem 的动作法与 Value.SetValue 均为 3）
_PAT_ACTION = 3
_PAT_VALUE_GET = 4

# 属性 ID（UIA PropertyId）
_PROP_BOUNDING_RECT = 30001
_PROP_CONTROL_TYPE = 30003
_PROP_NAME = 30005
_PROP_IS_ENABLED = 30010
_PROP_IS_PASSWORD = 30019
_PROP_NATIVE_HWND = 30020
_PROP_VALUE_VALUE = 30045

# 模式 ID（UIA PatternId）
_PATTERN_INVOKE = 10000
_PATTERN_VALUE = 10002
_PATTERN_SELECTION_ITEM = 10010
_PATTERN_TOGGLE = 10015
_PATTERN_IDS = {"invoke": _PATTERN_INVOKE, "value": _PATTERN_VALUE,
                "selection_item": _PATTERN_SELECTION_ITEM, "toggle": _PATTERN_TOGGLE}

_UIA_E_ELEMENTNOTAVAILABLE = 0x80040201
_MAX_WALK_DEPTH = 32       # 树深上限（防病态树）
_MAX_WALK_VISITED = 3000   # 原始节点访问上限（剪枝前；防大树拖垮快照）

# --- 建树路径埋点（诊断用，默认关）-------------------------------------------
# UIA_TRACE=1 时，ComUIABackend 建树路径的每个 COM 调用前后各打一个检查点到
# stderr（序号＋调用名＋关键参数），逐行 flush；access violation 时，最后一个
# 只有 call、没有 ret 的检查点所指调用即嫌疑点。默认关，生产零影响。
# （2026-11-12：定位建树期 access violation writing 用，定因后保留作排障开关。）
import os as _os
_TRACE = _os.environ.get("UIA_TRACE", "") == "1"
_TRACE_SEQ = [0]


def _trace(msg):
    if not _TRACE:
        return
    _TRACE_SEQ[0] += 1
    import sys
    try:
        sys.stderr.write("[uia-trace %04d] %s\n" % (_TRACE_SEQ[0], msg))
        sys.stderr.flush()
    except Exception:
        pass

_CLSID_CUIAUTOMATION = "FF48DBA4-60EF-4201-AA87-54103EEF594E"
_IID_IUIAUTOMATION = "30CBE57D-D9D0-452A-AB13-7AC5AC4825EE"

if IS_WIN:
    import ctypes
    from ctypes import wintypes

    _ole32 = ctypes.windll.ole32
    _oleaut32 = ctypes.windll.oleaut32

    # 裸 DLL 调用统一在此声明原型：不声明 argtypes 时 ctypes 按 C int（32 位）传参，
    # 64 位 BSTR/SAFEARRAY 指针会被截断 → OverflowError 或访问违例（2026-11-12 笔记本
    # 探针首跑实证：_property 里 SysStringLen(var.u.ptr) 即如此崩溃）。指针一律 c_void_p；
    # 回归护栏见 tests/test_uia.py::TestComPrototypes，新增裸调用必须同步在此登记。
    _ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    _ole32.CoInitializeEx.restype = ctypes.c_long
    _ole32.CoCreateInstance.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD,
                                        ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    _ole32.CoCreateInstance.restype = ctypes.c_long
    _oleaut32.SysStringLen.argtypes = [ctypes.c_void_p]
    _oleaut32.SysStringLen.restype = ctypes.c_uint
    _oleaut32.SysFreeString.argtypes = [ctypes.c_void_p]
    _oleaut32.SysFreeString.restype = None
    _oleaut32.VariantClear.argtypes = [ctypes.c_void_p]
    _oleaut32.VariantClear.restype = ctypes.c_long
    _oleaut32.SafeArrayAccessData.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    _oleaut32.SafeArrayAccessData.restype = ctypes.c_long
    _oleaut32.SafeArrayUnaccessData.argtypes = [ctypes.c_void_p]
    _oleaut32.SafeArrayUnaccessData.restype = ctypes.c_long
    _oleaut32.SafeArrayGetLBound.argtypes = [ctypes.c_void_p, ctypes.c_uint,
                                             ctypes.POINTER(ctypes.c_long)]
    _oleaut32.SafeArrayGetLBound.restype = ctypes.c_long
    _oleaut32.SafeArrayGetUBound.argtypes = [ctypes.c_void_p, ctypes.c_uint,
                                             ctypes.POINTER(ctypes.c_long)]
    _oleaut32.SafeArrayGetUBound.restype = ctypes.c_long


def _guid_buf(text):
    import ctypes
    import uuid
    return ctypes.create_string_buffer(uuid.UUID(text).bytes_le, 16)


def _vtbl(iface):
    import ctypes
    return ctypes.cast(iface, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents


def _mcall(iface, index, restype, argtypes, *args):
    """按 vtable 下标调 COM 方法：proto(iface, *args)。"""
    import ctypes
    fn_ptr = _vtbl(iface)[index]
    proto = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    return proto(fn_ptr)(iface, *args)


if IS_WIN:
    import ctypes
    from ctypes import wintypes

    class _VarData(ctypes.Union):
        # raw 占位必备：真 VARIANT 的 union 因内含 DECIMAL 占 16 字节，x64 下
        # sizeof(VARIANT)=24（8 头＋16 union）。此前 union 只有 8 字节字段，
        # 结构体仅 16 字节，GetCurrentPropertyValue 按 24 字节写出参 → 每次
        # 写越界 8 字节踩坏堆，后续 FFI 调用引爆 access violation writing
        # （2026-11-12 探针 trace 定因：sizeof(_Variant)=16、崩于第 6 个 COM 调用；
        # 护栏见 tests/test_uia.py::TestComPrototypes::test_variant_is_24_bytes）。
        _fields_ = [("ll", ctypes.c_longlong), ("l", ctypes.c_long),
                    ("b", ctypes.c_short), ("ptr", ctypes.c_void_p),
                    ("raw", ctypes.c_ubyte * 16)]

    class _Variant(ctypes.Structure):
        _fields_ = [("vt", ctypes.c_ushort), ("r1", ctypes.c_ushort),
                    ("r2", ctypes.c_ushort), ("r3", ctypes.c_ushort), ("u", _VarData)]

    class _SafeArrayBound(ctypes.Structure):
        _fields_ = [("cElements", ctypes.c_ulong), ("lLbound", ctypes.c_long)]

    class _SafeArray(ctypes.Structure):
        _fields_ = [("cDims", ctypes.c_ushort), ("fFeatures", ctypes.c_ushort),
                    ("cbElements", ctypes.c_ulong), ("cLocks", ctypes.c_ulong),
                    ("pvData", ctypes.c_void_p), ("bounds", _SafeArrayBound * 1)]


class ComUIABackend:
    """真后端：IUIAutomation 客户端。非 Windows 构造即抛 RuntimeError。

    注意：元素 COM 指针按 native 编号登记持有（快照间 reset 时统一 Release）；
    COM 自动化对象按线程懒建（CoInitializeEx 每线程一次）——执行器有执行锁串行化，
    跨线程 apartment 的实测风险列入真机验证清单。
    """

    def __init__(self):
        if not IS_WIN:
            raise RuntimeError("ComUIABackend 只能在 Windows 目标机运行")
        import threading
        self._tls = threading.local()
        self._elements = {}   # native(int) -> element COM 指针（已接管引用）
        self._next_native = 0

    # -- COM 基础设施 --
    def _automation(self):
        import ctypes
        auto = getattr(self._tls, "auto", None)
        if auto:
            return auto
        _ole32.CoInitializeEx(None, 2)  # COINIT_APARTMENTTHREADED；已初始化返回 S_FALSE/RPC_E_CHANGED_MODE，不理会
        _trace("call CoCreateInstance(CUIAutomation) sizeof(_Variant)=%d sizeof(c_void_p)=%d"
               % (ctypes.sizeof(_Variant), ctypes.sizeof(ctypes.c_void_p)))
        out = ctypes.c_void_p()
        hr = _ole32.CoCreateInstance(_guid_buf(_CLSID_CUIAUTOMATION), None, 0x17,
                                     _guid_buf(_IID_IUIAUTOMATION), ctypes.byref(out))
        _trace("ret  CoCreateInstance hr=0x%08X auto=%s" % (hr & 0xFFFFFFFF, hex(out.value or 0)))
        if hr != 0 or not out.value:
            raise UIAError("UIA_UNAVAILABLE", "CoCreateInstance(CUIAutomation) 失败 hr=0x%08X" % (hr & 0xFFFFFFFF))
        self._tls.auto = out.value
        self._tls.walker = None
        return out.value

    def _walker(self):
        import ctypes
        walker = getattr(self._tls, "walker", None)
        if walker:
            return walker
        out = ctypes.c_void_p()
        _trace("call IUIAutomation.GetControlViewWalker")
        hr = _mcall(self._automation(), _IA_GET_CONTROL_WALKER, ctypes.c_long,
                    [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(out))
        _trace("ret  GetControlViewWalker hr=0x%08X walker=%s" % (hr & 0xFFFFFFFF, hex(out.value or 0)))
        if hr != 0 or not out.value:
            raise UIAError("UIA_UNAVAILABLE", "取 ControlViewWalker 失败 hr=0x%08X" % (hr & 0xFFFFFFFF))
        self._tls.walker = out.value
        return out.value

    def _release(self, ptr):
        import ctypes
        if ptr:
            _mcall(ptr, 2, ctypes.c_ulong, [])  # IUnknown::Release

    def _register(self, elem_ptr):
        self._next_native += 1
        self._elements[self._next_native] = elem_ptr
        _trace("register native=%d elem=%s" % (self._next_native, hex(elem_ptr or 0)))
        return self._next_native

    def reset(self):
        for ptr in list(self._elements.values()):
            self._release(ptr)
        self._elements.clear()

    # -- 属性读取 --
    def _property(self, elem, prop_id):
        """GetCurrentPropertyValue → 解码后的 Python 值（BSTR/I4/BOOL/双精度数组）；失败回 None。"""
        import ctypes
        var = _Variant()
        _trace("call GetCurrentPropertyValue elem=%s prop=%d varbuf=%s"
               % (hex(elem or 0), prop_id, hex(ctypes.addressof(var))))
        hr = _mcall(elem, _EL_GET_PROPERTY, ctypes.c_long,
                    [ctypes.c_int, ctypes.POINTER(_Variant)], prop_id, ctypes.byref(var))
        _trace("ret  GetCurrentPropertyValue prop=%d hr=0x%08X vt=%d"
               % (prop_id, hr & 0xFFFFFFFF, var.vt if hr == 0 else -1))
        try:
            if hr != 0:
                return None
            vt = var.vt
            if vt == 8:  # VT_BSTR
                if not var.u.ptr:
                    return ""
                _trace("call SysStringLen bstr=%s" % hex(var.u.ptr or 0))
                n = _oleaut32.SysStringLen(var.u.ptr)
                _trace("ret  SysStringLen n=%d; call wstring_at" % n)
                return ctypes.wstring_at(var.u.ptr, n)
            if vt == 3:  # VT_I4
                return var.u.l
            if vt == 20:  # VT_I8（NativeWindowHandle 在 64 位可能以此返回）
                return var.u.ll
            if vt == 11:  # VT_BOOL
                return var.u.b != 0
            if vt == 0x2005:  # VT_ARRAY | VT_R8（BoundingRectangle：left, top, width, height）
                _trace("call read_double_array psa=%s" % hex(var.u.ptr or 0))
                return self._read_double_array(var.u.ptr)
            return None
        finally:
            _trace("call VariantClear prop=%d" % prop_id)
            _oleaut32.VariantClear(ctypes.byref(var))
            _trace("ret  VariantClear prop=%d" % prop_id)

    def _read_double_array(self, psa):
        import ctypes
        if not psa:
            return None
        sa = ctypes.cast(psa, ctypes.POINTER(_SafeArray)).contents
        count = sa.bounds[0].cElements
        _trace("SafeArray psa=%s cDims=%d cbElements=%d count=%d pvData=%s"
               % (hex(psa or 0), sa.cDims, sa.cbElements, count, hex(sa.pvData or 0)))
        data = ctypes.c_void_p()
        _trace("call SafeArrayAccessData")
        hr_acc = _oleaut32.SafeArrayAccessData(psa, ctypes.byref(data))
        _trace("ret  SafeArrayAccessData hr=0x%08X data=%s" % (hr_acc & 0xFFFFFFFF, hex(data.value or 0)))
        if hr_acc != 0:
            return None
        try:
            arr = (ctypes.c_double * count).from_address(data.value)
            return [float(x) for x in arr]
        finally:
            _oleaut32.SafeArrayUnaccessData(psa)

    def _pattern_ptr(self, elem, pattern_name):
        import ctypes
        out = ctypes.c_void_p()
        _trace("call GetCurrentPattern elem=%s pattern=%s id=%d"
               % (hex(elem or 0), pattern_name, _PATTERN_IDS[pattern_name]))
        hr = _mcall(elem, _EL_GET_PATTERN, ctypes.c_long,
                    [ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)],
                    _PATTERN_IDS[pattern_name], ctypes.byref(out))
        _trace("ret  GetCurrentPattern pattern=%s hr=0x%08X ptr=%s"
               % (pattern_name, hr & 0xFFFFFFFF, hex(out.value or 0)))
        if hr != 0 or not out.value:
            return None
        return out.value

    def _same_element(self, a, b):
        """COM 身份比对走 IUIAutomation::CompareElements（裸指针值比对不可靠）。"""
        import ctypes
        same = ctypes.c_int(0)
        hr = _mcall(self._automation(), _IA_COMPARE_ELEMENTS, ctypes.c_long,
                    [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)],
                    a, b, ctypes.byref(same))
        return hr == 0 and same.value != 0

    def _elem(self, native):
        elem = self._elements.get(native)
        if not elem:
            raise UIAError("STALE_REF", "原生元素 %s 已不在登记表" % (native,))
        return elem

    # -- 后端接口 --
    def find_window(self, title_substr):
        return winutil.find_window_by_title(title_substr)

    def tree(self, hwnd):
        import ctypes
        out = ctypes.c_void_p()
        _trace("call ElementFromHandle hwnd=%s" % hwnd)
        hr = _mcall(self._automation(), _IA_ELEMENT_FROM_HANDLE, ctypes.c_long,
                    [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)],
                    ctypes.c_void_p(hwnd), ctypes.byref(out))
        _trace("ret  ElementFromHandle hr=0x%08X elem=%s" % (hr & 0xFFFFFFFF, hex(out.value or 0)))
        if hr != 0 or not out.value:
            raise UIAError("UIA_ERROR", "ElementFromHandle 失败 hr=0x%08X" % (hr & 0xFFFFFFFF))
        visited = [0]
        return self._build(out.value, 0, visited)

    def _build(self, elem, depth, visited):
        """递归建原始树；elem 的引用由本函数接管（登记）。子/兄弟指针各自由下层接管。"""
        import ctypes
        _trace("build enter depth=%d visited=%d elem=%s" % (depth, visited[0], hex(elem or 0)))
        nid = self._register(elem)
        ct = self._property(elem, _PROP_CONTROL_TYPE)
        node = {
            "native": nid,
            "name": self._property(elem, _PROP_NAME) or "",
            "control_type": ct if isinstance(ct, int) else 50025,
            "value": None,
            "rect": self._rect_of(elem),
            "enabled": self._property(elem, _PROP_IS_ENABLED) is not False,
            "is_password": self._property(elem, _PROP_IS_PASSWORD) is True,
            "patterns": [],
            "children": [],
        }
        # 只对可能可交互的元素探模式（省 COM 往返）；Custom/未知类型也探——
        # 逻辑层的模式兜底收编（is_interactive 看 patterns）要靠这里探到才成立；密码框不读值
        if is_interactive(node) or ct not in CONTROL_TYPE_NAMES or ct == 50025:
            for pat in SUPPORTED_PATTERNS:
                ptr = self._pattern_ptr(elem, pat)
                if ptr:
                    node["patterns"].append(pat)
                    self._release(ptr)
            if "value" in node["patterns"] and not node["is_password"]:
                node["value"] = self._get_value_ptr(elem)
        if depth >= _MAX_WALK_DEPTH or visited[0] >= _MAX_WALK_VISITED:
            return node
        walker = self._walker()
        child = ctypes.c_void_p()
        _trace("call GetFirstChildElement elem=%s depth=%d" % (hex(elem or 0), depth))
        hr = _mcall(walker, _TW_GET_FIRST_CHILD, ctypes.c_long,
                    [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)], elem, ctypes.byref(child))
        _trace("ret  GetFirstChildElement hr=0x%08X child=%s" % (hr & 0xFFFFFFFF, hex(child.value or 0)))
        while hr == 0 and child.value:
            visited[0] += 1
            node["children"].append(self._build(child.value, depth + 1, visited))
            if visited[0] >= _MAX_WALK_VISITED:
                break
            nxt = ctypes.c_void_p()
            _trace("call GetNextSiblingElement elem=%s" % hex(child.value or 0))
            hr = _mcall(walker, _TW_GET_NEXT_SIBLING, ctypes.c_long,
                        [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)], child.value, ctypes.byref(nxt))
            _trace("ret  GetNextSiblingElement hr=0x%08X next=%s" % (hr & 0xFFFFFFFF, hex(nxt.value or 0)))
            child = nxt
        _trace("build leave depth=%d visited=%d" % (depth, visited[0]))
        return node

    def _rect_of(self, elem):
        vals = self._property(elem, _PROP_BOUNDING_RECT)
        if isinstance(vals, list) and len(vals) == 4:
            return [int(round(v)) for v in vals]
        return []

    def _get_value_ptr(self, elem):
        import ctypes
        pat = self._pattern_ptr(elem, "value")
        if not pat:
            return None
        try:
            out = ctypes.c_void_p()
            _trace("call ValuePattern.get_CurrentValue pat=%s" % hex(pat or 0))
            hr = _mcall(pat, _PAT_VALUE_GET, ctypes.c_long,
                        [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(out))
            _trace("ret  get_CurrentValue hr=0x%08X bstr=%s" % (hr & 0xFFFFFFFF, hex(out.value or 0)))
            if hr != 0 or not out.value:
                return None
            _trace("call SysStringLen(value bstr)")
            n = _oleaut32.SysStringLen(out.value)
            _trace("ret  SysStringLen(value) n=%d" % n)
            text = ctypes.wstring_at(out.value, n)
            _oleaut32.SysFreeString(out.value)
            return text
        finally:
            self._release(pat)

    def is_alive(self, native):
        import ctypes
        elem = self._elements.get(native)
        if not elem:
            return False
        var = _Variant()
        hr = _mcall(elem, _EL_GET_PROPERTY, ctypes.c_long,
                    [ctypes.c_int, ctypes.POINTER(_Variant)], _PROP_NAME, ctypes.byref(var))
        _oleaut32.VariantClear(ctypes.byref(var))
        return hr == 0  # 元素消亡时 UIA 返回 UIA_E_ELEMENTNOTAVAILABLE(0x80040201)

    def window_of(self, native):
        """回元素所属窗口的 NativeWindowHandle：爬升链上**最近的** Window 型且
        带真实句柄的祖先。不能一路爬到桌面根才停——模态/附属对话框（如另存为）
        的 ControlView 父链会越过对话框继续爬到其 owner 窗口，旧实现因此误报
        owner 的 hwnd，对话框快照内的 ref 全被 _resolve 判 STALE_REF 误杀
        （2026-11-12 验收 1 实证，链：文件名框→Pane→对话框 Window(199070)
        →owner 记事本 Window→桌面根）。链上无 Window 型带句柄祖先时兜底回
        最高层元素的句柄（旧口径）。"""
        import ctypes
        elem = self._elements.get(native)
        if not elem:
            return None
        auto = self._automation()
        root = ctypes.c_void_p()
        hr = _mcall(auto, _IA_GET_ROOT, ctypes.c_long,
                    [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(root))
        if hr != 0 or not root.value:
            return None
        walker = self._walker()
        try:
            cur = elem
            owned = []  # 爬升途中接管的中间指针，结束统一 Release（cur 起点是登记表持有的，不在此列）
            result = None
            top_hwnd = None
            for _ in range(64):
                ct = self._property(cur, _PROP_CONTROL_TYPE)
                nh = self._property(cur, _PROP_NATIVE_HWND)
                if isinstance(nh, int) and nh:
                    top_hwnd = int(nh)
                    if ct == 50032:  # 最近的 Window 型带句柄祖先 = 所属窗口
                        result = int(nh)
                        break
                parent = ctypes.c_void_p()
                hr = _mcall(walker, _TW_GET_PARENT, ctypes.c_long,
                            [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)], cur, ctypes.byref(parent))
                if hr != 0 or not parent.value:
                    break
                if self._same_element(parent.value, root.value):
                    self._release(parent.value)
                    break
                owned.append(parent.value)
                cur = parent.value
            for ptr in owned:
                self._release(ptr)
            return result if result is not None else top_hwnd
        finally:
            self._release(root.value)

    def is_within(self, native, root_native):
        """native 是否仍在 root_native 子树内：沿 walker 父链逐级与根元素做 COM
        身份比对（CompareElements），根元素本身即命中。任一指针已不在登记表
        （被 reset 释放）→ False，保守判 STALE。"""
        import ctypes
        elem = self._elements.get(native)
        root_elem = self._elements.get(root_native)
        if not elem or not root_elem:
            return False
        if self._same_element(elem, root_elem):
            return True
        walker = self._walker()
        cur = elem
        owned = []  # 爬升途中接管的父指针（均为新引用），结束统一 Release
        found = False
        for _ in range(64):
            parent = ctypes.c_void_p()
            hr = _mcall(walker, _TW_GET_PARENT, ctypes.c_long,
                        [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)], cur, ctypes.byref(parent))
            if hr != 0 or not parent.value:
                break
            owned.append(parent.value)
            if self._same_element(parent.value, root_elem):
                found = True
                break
            cur = parent.value
        for ptr in owned:
            self._release(ptr)
        return found

    def activate(self, native, pattern):
        elem = self._elem(native)
        pat = self._pattern_ptr(elem, pattern)
        if not pat:
            raise UIAError("PATTERN_UNSUPPORTED", "元素不支持 %s 模式" % pattern)
        import ctypes
        try:
            hr = _mcall(pat, _PAT_ACTION, ctypes.c_long, [])
        finally:
            self._release(pat)
        if hr != 0:
            raise UIAError("UIA_ERROR", "%s 调用失败 hr=0x%08X" % (pattern, hr & 0xFFFFFFFF))

    def set_value(self, native, text):
        import ctypes
        elem = self._elem(native)
        pat = self._pattern_ptr(elem, "value")
        if not pat:
            raise UIAError("PATTERN_UNSUPPORTED", "元素不支持 Value 模式")
        try:
            hr = _mcall(pat, _PAT_ACTION, ctypes.c_long, [ctypes.c_wchar_p], text)
        finally:
            self._release(pat)
        if hr != 0:
            raise UIAError("UIA_ERROR", "SetValue 失败 hr=0x%08X" % (hr & 0xFFFFFFFF))

    def get_value(self, native):
        elem = self._elements.get(native)
        if not elem:
            return None
        return self._get_value_ptr(elem)

    def set_focus(self, native):
        import ctypes
        elem = self._elem(native)
        hr = _mcall(elem, _EL_SET_FOCUS, ctypes.c_long, [])
        if hr != 0:
            raise UIAError("UIA_ERROR", "SetFocus 失败 hr=0x%08X" % (hr & 0xFFFFFFFF))
