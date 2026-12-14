# -*- coding: utf-8 -*-
"""语义线自检（假后端）：ref 分配/失效、未圈定拒绝、元素上限截断、隐私截断、
observe-only 拒绝、uia_find 命中/未命中、执行器集成（审计含 ref|元素名、锁屏拒绝）。"""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "server"))
import actions
import audit as audit_mod
import uia
import winutil


def node(native, name, ct, patterns=(), value=None, children=(), is_password=False):
    return {"native": native, "name": name, "control_type": ct, "value": value,
            "rect": [0, 0, 10, 10], "enabled": True, "is_password": is_password,
            "patterns": list(patterns), "children": list(children)}


def notepad_backend():
    """记事本假窗口：DFS 收录顺序应为 r1 窗口根、r2 文件、r3 编辑、r4 文本编辑器、
    r5 确定、r6 自动换行、r7 帮助链接、r8 列表项甲、r9 普通输入框（容器不占 ref）。"""
    tree = node("root", "无标题 - 记事本", 50032, children=[
        node("menubar", "菜单栏", 50010, children=[
            node("m-file", "文件", 50011, patterns=["invoke"]),
            node("m-edit", "编辑", 50011, patterns=["invoke"]),
        ]),
        node("edit", "文本编辑器", 50030, patterns=["value"], value=""),
        node("btn-ok", "确定", 50000, patterns=["invoke"]),
        node("chk", "自动换行", 50002, patterns=["toggle"]),
        node("link", "帮助链接", 50005),
        node("grp", "状态组", 50026, children=[
            node("item1", "列表项甲", 50007, patterns=["selection_item"]),
        ]),
        node("plain-edit", "普通输入框", 50004),
    ])
    return uia.FakeUIABackend([{"hwnd": 100, "title": "无标题 - 记事本",
                                "rect": [0, 0, 800, 600], "tree": tree}])


class TestSnapshot(unittest.TestCase):
    def test_ref_allocation_dfs_order(self):
        line = uia.SemanticLine(notepad_backend())
        snap = line.snapshot("记事本")
        self.assertEqual(snap["count"], 9)
        self.assertFalse(snap["truncated"])
        refs = [e["ref"] for e in snap["elements"]]
        self.assertEqual(refs, ["r%d" % i for i in range(1, 10)])
        self.assertEqual(snap["elements"][0]["control_type"], "Window")
        self.assertEqual(snap["elements"][3]["name"], "文本编辑器")
        self.assertEqual(snap["elements"][7]["name"], "列表项甲")
        # 容器（菜单栏/状态组）不占 ref，子元素 parent 指向最近的已收录祖先（窗口根 r1）
        self.assertEqual(snap["elements"][1]["parent"], "r1")
        self.assertEqual(snap["elements"][7]["parent"], "r1")
        # 对外元素不带原生句柄
        self.assertNotIn("native", snap["elements"][0])

    def test_snapshot_requires_window(self):
        line = uia.SemanticLine(notepad_backend())
        for bad in ("", None, "   "):
            with self.assertRaises(uia.UIAError) as cm:
                line.snapshot(bad)
            self.assertEqual(cm.exception.code, "SCOPE_REQUIRED")
        # 协议层同样拦：uia_snapshot 缺 window 直接校验失败
        with self.assertRaises(actions.ProtocolError):
            actions.validate_script([{"action": "uia_snapshot"}])
        actions.validate_script([{"action": "uia_snapshot", "window": "记事本"}])

    def test_window_not_found_and_no_backend(self):
        line = uia.SemanticLine(notepad_backend())
        with self.assertRaises(uia.UIAError) as cm:
            line.snapshot("不存在的窗口")
        self.assertEqual(cm.exception.code, "WINDOW_NOT_FOUND")
        with self.assertRaises(uia.UIAError) as cm:
            uia.SemanticLine().snapshot("记事本")
        self.assertEqual(cm.exception.code, "UIA_UNAVAILABLE")

    def test_sensitive_window_rejected(self):
        tree = node("root", "1Password - 主页", 50032)
        backend = uia.FakeUIABackend([{"hwnd": 7, "title": "1Password - 主页",
                                       "rect": [0, 0, 10, 10], "tree": tree}])
        line = uia.SemanticLine(backend, sensitive_words=["password", "1password"])
        with self.assertRaises(uia.UIAError) as cm:
            line.snapshot("1Password")
        self.assertEqual(cm.exception.code, "SENSITIVE_WINDOW")

    def test_element_cap_truncation(self):
        kids = [node("b%d" % i, "按钮%d" % i, 50000, patterns=["invoke"]) for i in range(450)]
        tree = node("root", "大窗口", 50032, children=kids)
        backend = uia.FakeUIABackend([{"hwnd": 9, "title": "大窗口", "rect": [0, 0, 9, 9], "tree": tree}])
        snap = uia.SemanticLine(backend).snapshot("大窗口")  # 默认上限 400（含根）
        self.assertEqual(snap["count"], 400)
        self.assertTrue(snap["truncated"])
        snap5 = uia.SemanticLine(notepad_backend(), max_elements=5).snapshot("记事本")
        self.assertEqual(snap5["count"], 5)
        self.assertTrue(snap5["truncated"])

    def test_privacy_truncation(self):
        tree = node("root", "文档窗口", 50032, children=[
            node("doc", "长文档", 50030, patterns=["value"], value="正" * 500),
            node("longname", "标" * 200, 50000, patterns=["invoke"]),
            node("pwd", "密码框", 50004, patterns=["value"], value="secret123", is_password=True),
            node("memo", "备忘", 50004, patterns=["value"], value="长" * 200),
        ])
        backend = uia.FakeUIABackend([{"hwnd": 11, "title": "文档窗口", "rect": [0, 0, 9, 9], "tree": tree}])
        snap = uia.SemanticLine(backend).snapshot("文档窗口")
        by_name = {e["name"]: e for e in snap["elements"]}
        els = snap["elements"]
        doc = [e for e in els if e["control_type"] == "Document"][0]
        self.assertIsNone(doc["value"])  # Document 值是正文本体，不回传
        long_el = [e for e in els if e["name"].startswith("标")][0]
        self.assertLessEqual(len(long_el["name"]), uia.NAME_MAX + len("…[截断]"))
        self.assertTrue(long_el["name"].endswith("…[截断]"))
        pwd = [e for e in els if e["name"] == "密码框"][0]
        self.assertIsNone(pwd["value"])  # 密码框的值永不回传
        memo = [e for e in els if e["name"] == "备忘"][0]
        self.assertTrue(memo["value"].endswith("…[截断]"))
        self.assertNotIn("secret123", json.dumps(snap, ensure_ascii=False))
        self.assertNotIn("正" * 100, json.dumps(snap, ensure_ascii=False))

    def test_find_hit_and_miss(self):
        line = uia.SemanticLine(notepad_backend())
        with self.assertRaises(uia.UIAError) as cm:
            line.find(name="确定")
        self.assertEqual(cm.exception.code, "NO_SNAPSHOT")
        line.snapshot("记事本")
        self.assertEqual(line.find(name="确定")["ref"], "r5")
        self.assertEqual(line.find(control_type="CheckBox")["ref"], "r6")
        self.assertEqual(line.find(control_type=50000)["ref"], "r5")
        self.assertEqual(line.find(name="编辑", control_type="MenuItem")["ref"], "r3")
        self.assertIsNone(line.find(name="不存在"))
        self.assertIsNone(line.find(control_type="Slider"))
        with self.assertRaises(uia.UIAError) as cm:
            line.find()
        self.assertEqual(cm.exception.code, "BAD_PARAM")


class TestRefLifecycle(unittest.TestCase):
    def setUp(self):
        self.backend = notepad_backend()
        self.line = uia.SemanticLine(self.backend)
        self.line.snapshot("记事本")

    def test_click_via_patterns(self):
        res = self.line.click("r5")
        self.assertEqual(res["via"], "invoke")
        self.assertIn(("activate", "btn-ok", "invoke"), self.backend.calls)
        self.assertEqual(self.line.click("r6")["via"], "toggle")
        self.assertEqual(self.line.click("r8")["via"], "selection_item")

    def test_click_no_pattern_hints_coordinate_fallback(self):
        with self.assertRaises(uia.UIAError) as cm:
            self.line.click("r7")  # 帮助链接：可交互类型但无任何模式
        self.assertEqual(cm.exception.code, "PATTERN_UNSUPPORTED")
        self.assertIn("click_at", cm.exception.message)

    def test_stale_after_kill(self):
        self.backend.kill("btn-ok")
        with self.assertRaises(uia.UIAError) as cm:
            self.line.click("r5")
        self.assertEqual(cm.exception.code, "STALE_REF")

    def test_stale_unknown_ref_and_no_snapshot(self):
        with self.assertRaises(uia.UIAError) as cm:
            self.line.click("r99")
        self.assertEqual(cm.exception.code, "STALE_REF")
        fresh = uia.SemanticLine(notepad_backend())
        with self.assertRaises(uia.UIAError) as cm:
            fresh.click("r1")
        self.assertEqual(cm.exception.code, "STALE_REF")

    def test_stale_after_superseding_snapshot(self):
        calc_tree = node("croot", "计算器", 50032, children=[
            node("c1", "等于", 50000, patterns=["invoke"]),
        ])
        self.backend.windows[200] = {"hwnd": 200, "title": "计算器", "rect": [0, 0, 9, 9], "tree": calc_tree}
        self.backend._index(calc_tree, 200)
        self.line.snapshot("计算器")  # 新快照只有 r1/r2，旧快照的 r8 就此作废
        with self.assertRaises(uia.UIAError) as cm:
            self.line.click("r8")
        self.assertEqual(cm.exception.code, "STALE_REF")

    def test_stale_on_window_move(self):
        self.backend.move("btn-ok", 999)
        with self.assertRaises(uia.UIAError) as cm:
            self.line.click("r5")
        self.assertEqual(cm.exception.code, "STALE_REF")

    def test_click_ok_after_reparent_within_window(self):
        # 元素在同一窗口内换了父级（仍在快照根树内）→ ref 仍有效：
        # 归属判定看树归属（is_within），不看父级/hwnd 细节（对话框/UWP 口径）
        self.backend.move("btn-ok", 100)
        res = self.line.click("r5")
        self.assertEqual(res["via"], "invoke")

    def test_type_via_value(self):
        res = self.line.set_text("r4", "你好，语义线")
        self.assertEqual(res["via"], "value")
        self.assertEqual(self.backend.get_value("edit"), "你好，语义线")

    def test_type_paste_fallback(self):
        pasted = []
        res = self.line.set_text("r9", "粘贴文本", paste_fallback=lambda t: pasted.append(t))
        self.assertEqual(res["via"], "paste_fallback")
        self.assertEqual(pasted, ["粘贴文本"])
        self.assertIn(("focus", "plain-edit"), self.backend.calls)
        with self.assertRaises(uia.UIAError) as cm:
            self.line.set_text("r9", "无处粘")
        self.assertEqual(cm.exception.code, "PATTERN_UNSUPPORTED")

    def test_type_value_fails_then_falls_back(self):
        self.backend.fail_calls.add(("edit", "value"))  # 快照时有 Value、执行时没了
        pasted = []
        res = self.line.set_text("r4", "退路文本", paste_fallback=lambda t: pasted.append(t))
        self.assertEqual(res["via"], "paste_fallback")
        self.assertEqual(pasted, ["退路文本"])


def make_executor(tmp, observe=False):
    backend = notepad_backend()
    line = uia.SemanticLine(backend)
    cfg = {"data_dir": tmp, "observe_only": observe,
           "sensitive_title_words": ["password", "密码"]}
    ex = actions.Executor(cfg, audit_mod.AuditLog(tmp), uia_line=line)
    return ex, backend


class TestExecutorIntegration(unittest.TestCase):
    def setUp(self):
        self._orig_locked = winutil.is_locked
        winutil.is_locked = lambda: False

    def tearDown(self):
        winutil.is_locked = self._orig_locked

    def test_flow_and_audit(self):
        with tempfile.TemporaryDirectory() as tmp:
            ex, backend = make_executor(tmp)
            script = [
                {"action": "uia_snapshot", "window": "记事本"},
                {"action": "uia_find", "name": "确定"},
                {"action": "uia_click", "ref": "r5"},
                {"action": "uia_type", "ref": "r4", "text": "集成文本"},
            ]
            res = ex.run(script)
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["results"][0]["data"]["count"], 9)
            self.assertEqual(res["results"][1]["data"]["hit"]["ref"], "r5")
            self.assertEqual(backend.get_value("edit"), "集成文本")
            audit_files = os.listdir(os.path.join(tmp, "audit"))
            with open(os.path.join(tmp, "audit", audit_files[0]), encoding="utf-8") as f:
                rows = [json.loads(l) for l in f if l.strip()]
            self.assertEqual(len(rows), 4)
            by_action = {r["action"]: r for r in rows}
            self.assertEqual(by_action["uia_click"]["target"], "r5|确定")
            self.assertEqual(by_action["uia_type"]["target"], "r4|文本编辑器")

    def test_observe_only_refuses_uia_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            ex, _ = make_executor(tmp, observe=True)
            res = ex.run([{"action": "uia_snapshot", "window": "记事本"},
                          {"action": "uia_click", "ref": "r5"},
                          {"action": "uia_type", "ref": "r4", "text": "x"}],
                         stop_on_error=False)
            self.assertTrue(res["results"][0]["ok"])  # 观察类可跑
            self.assertIn("OBSERVE_ONLY", res["results"][1]["detail"])
            self.assertIn("OBSERVE_ONLY", res["results"][2]["detail"])

    def test_locked_refuses_uia(self):
        winutil.is_locked = lambda: True
        with tempfile.TemporaryDirectory() as tmp:
            ex, _ = make_executor(tmp)
            r1 = ex.run([{"action": "uia_snapshot", "window": "记事本"}])
            self.assertIn("LOCKED", r1["results"][0]["detail"])
            r2 = ex.run([{"action": "uia_click", "ref": "r5"}])
            self.assertIn("LOCKED", r2["results"][0]["detail"])

    def test_find_miss_is_not_found(self):
        with tempfile.TemporaryDirectory() as tmp:
            ex, _ = make_executor(tmp)
            res = ex.run([{"action": "uia_snapshot", "window": "记事本"},
                          {"action": "uia_find", "name": "不存在的元素"}], stop_on_error=False)
            self.assertTrue(res["results"][0]["ok"])
            self.assertIn("NOT_FOUND", res["results"][1]["detail"])

    def test_validate_uia_actions(self):
        with self.assertRaises(actions.ProtocolError):
            actions.validate_script([{"action": "uia_find"}])
        with self.assertRaises(actions.ProtocolError):
            actions.validate_script([{"action": "uia_click"}])
        with self.assertRaises(actions.ProtocolError):
            actions.validate_script([{"action": "uia_type", "ref": "r1"}])
        out = actions.validate_script([
            {"action": "uia_find", "control_type": "Button"},
            {"action": "uia_click", "ref": "r1"},
            {"action": "uia_type", "ref": "r1", "text": "x"},
        ])
        self.assertEqual(len(out), 3)


class TestComPrototypes(unittest.TestCase):
    """静态回归护栏：uia.py 里每个裸 DLL 调用必须先声明 argtypes/restype。

    背景：2026-11-12 笔记本探针首跑崩溃——oleaut32.SysStringLen 未声明 argtypes，
    ctypes 按 32 位 int 传 64 位 BSTR 指针 → OverflowError。Linux 云端加载不了
    windll 函数对象，故主护栏查源码文本；Windows 真机再叠一层活属性断言。"""

    REQUIRED = {
        "_ole32": ("CoInitializeEx", "CoCreateInstance"),
        "_oleaut32": ("SysStringLen", "SysFreeString", "VariantClear",
                      "SafeArrayAccessData", "SafeArrayUnaccessData",
                      "SafeArrayGetLBound", "SafeArrayGetUBound"),
    }

    def _source(self):
        path = os.path.join(os.path.dirname(__file__), "..", "server", "uia.py")
        with open(path, encoding="utf-8") as f:
            return f.read()

    def test_argtypes_declared_in_source(self):
        src = self._source()
        for dll, funcs in self.REQUIRED.items():
            for fn in funcs:
                self.assertIn("%s.%s.argtypes = " % (dll, fn), src,
                              "%s.%s 未声明 argtypes（64 位指针会被截断）" % (dll, fn))
                self.assertIn("%s.%s.restype = " % (dll, fn), src,
                              "%s.%s 未声明 restype" % (dll, fn))

    def test_argtypes_live_on_windows(self):
        if not uia.IS_WIN:
            self.skipTest("非 Windows：windll 函数对象不存在，只走源码文本护栏")
        for dll, funcs in self.REQUIRED.items():
            handle = getattr(uia, dll)
            for fn in funcs:
                func = getattr(handle, fn)
                self.assertIsNotNone(func.argtypes, "%s.%s.argtypes 未设置" % (dll, fn))

    def test_ia_slots_match_tlb(self):
        """回归护栏：IUIAutomation 关键槽位必须与类型库实测一致。

        背景：2026-11-12 建树期 access violation 定因——曾按 UIAutomationClient.h
        声明顺序记忆误写 GetControlViewWalker=9，TLB 实测槽 9 是
        GetRootElementBuildCache（2 参），1 参调用签名错位当场违例；真槽位是 14
        （propertyget）。槽 3/5/6/7 与记忆一致、已行为实证，故只钉这四个锚点。"""
        src = self._source()
        for decl in ("_IA_COMPARE_ELEMENTS = 3", "_IA_GET_ROOT = 5",
                     "_IA_ELEMENT_FROM_HANDLE = 6", "_IA_GET_CONTROL_WALKER = 14"):
            self.assertIn(decl, src, "IUIAutomation 槽位与 TLB 实测不符: %s" % decl)

    def test_variant_is_24_bytes(self):
        """回归护栏：x64 下 VARIANT 必须是 24 字节（union 含 16 字节占位）。

        背景：2026-11-12 探针复跑 trace 定因——_VarData union 只有 8 字节字段、
        sizeof(_Variant)=16，GetCurrentPropertyValue 按 24 字节写出参、每次越界
        8 字节踩坏堆，随后 GetControlViewWalker 调用引爆 access violation writing。
        Linux 端查源码文本（类定义在 IS_WIN 块内），Windows 端叠活断言。"""
        src = self._source()
        self.assertIn('("raw", ctypes.c_ubyte * 16)', src,
                      "_VarData 缺 16 字节占位：VARIANT 在 x64 必须是 24 字节")
        if uia.IS_WIN:
            import ctypes
            self.assertEqual(ctypes.sizeof(uia._Variant), 24)


if __name__ == "__main__":
    unittest.main()
