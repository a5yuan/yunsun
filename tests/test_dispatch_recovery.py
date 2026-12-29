"""投递失败的恢复与留痕：窗口被挡住时点击会被浏览器丢掉，必须能发现并重来。

背景（2026-12-29）：22 条「打不开会话: 会话列表为空」全部不是列表的问题——
实际是窗口在后台、CDP 坐标点击被丢弃，页面还停在详情页，代码却按「会话列表为空」
记了失败，也没有重试/时间/事件，事后查不出任何东西。
"""
import time
import types
import unittest
from unittest import mock

from src.adapters.boss import BossAdapter

ITEM = {
    "encrypt_job_id": "E1", "security_id": "S1", "title": "后端开发",
    "company": "甲公司", "greeting": "做 Python 后端，想聊聊你们的检索方案。",
    "status": "planned",
}


class _Sink:
    """假的 events 模块：只收 apply 事件。"""

    def __init__(self):
        self.rows = []

    def record(self, event, platform, **fields):
        self.rows.append({"event": event, "platform": platform, **fields})

    def of(self, event):
        return [r for r in self.rows if r["event"] == event]


class _Tracker:
    def all(self):
        return {}

    def get(self, key):
        return {}

    def set(self, key, status, note=""):
        return {"status": status}


class _BM:
    port = 0
    ws = None

    def __init__(self):
        self.front_calls = 0

    def bring_to_front(self):
        self.front_calls += 1
        return True

    def disconnect(self):
        pass


def _fake_time():
    return types.SimpleNamespace(sleep=lambda s: None, time=time.time,
                                 perf_counter=time.perf_counter)


def _run(items, adapter, *, wait_chat, sink=None, goto_ok=True, extra_patches=None):
    """跑 dispatch 的一条/一批，返回 (stats, bm, sink)。"""
    from src.ai import dispatch as dispatch_mod

    sink = sink or _Sink()
    bm = _BM()
    patches = [
        mock.patch("src.ai.dispatch.events", sink),
        mock.patch("src.ai.dispatch.open_browser", return_value=bm),
        mock.patch("src.ai.dispatch.BossAdapter", return_value=adapter),
        mock.patch("src.ai.dispatch._ensure_page", return_value=True),
        mock.patch("src.ai.dispatch.wait_chat_page", side_effect=wait_chat),
        mock.patch("src.ai.dispatch.read_activity", return_value={"ok": False, "reason": "x"}),
        mock.patch("src.ai.dispatch.goto", return_value=goto_ok),
        mock.patch("src.ai.dispatch._blur_input"),
        mock.patch("src.ai.dispatch.random.uniform", return_value=0.0),
        mock.patch("src.ai.dispatch.time", _fake_time()),
    ]
    for p in patches + list(extra_patches or []):
        p.start()
    try:
        stats = dispatch_mod.dispatch(list(items), tracker=_Tracker(), platform="boss")
    finally:
        for p in patches + list(extra_patches or []):
            p.stop()
    return stats, bm, sink


class _AdapterOk:
    """点击成功、会话自动打开、输入框可见的适配器。"""

    def __init__(self):
        self.open_chat_calls = 0

    def open_chat(self, eid):
        self.open_chat_calls += 1
        return {"ok": True, "text": "立即沟通"}

    def chat_input_ready(self):
        return True

    def open_conversation(self, hints=None, timeout=12.0):
        return {"ok": True, "input_ready": True, "text": "会话"}

    def fill_greeting(self, text, attempts=4):
        return {"ok": True, "length": len(text)}

    def chat_url(self):
        return "https://www.zhipin.com/web/geek/chat"


class _AdapterNeverOpens(_AdapterOk):
    """点了「立即沟通」页面没跳（窗口被挡时的真实表现）。"""

    def chat_input_ready(self):
        return False

    def open_conversation(self, hints=None, timeout=12.0):
        raise AssertionError("没跳到聊天页时不该去会话列表里找（那会报出误导性的「会话列表为空」）")


class TestRetryAndFailureRecord(unittest.TestCase):
    def test_second_click_after_reenforcing_foreground_succeeds(self):
        adapter = _AdapterOk()
        # 第一次点完没跳，第二次跳了
        stats, bm, sink = _run([ITEM], adapter, wait_chat=[False, True])
        self.assertEqual(stats["ok"], 1)
        self.assertEqual(stats["failed"], 0)
        self.assertEqual(adapter.open_chat_calls, 2)
        # 重试前重新切了一次前台
        self.assertGreaterEqual(bm.front_calls, 1)
        self.assertEqual([r["status"] for r in sink.of("apply")], ["drafted"])

    def test_failure_after_retries_has_time_event_and_truthful_reason(self):
        adapter = _AdapterNeverOpens()
        stats, _, sink = _run([ITEM], adapter, wait_chat=[False, False])
        self.assertEqual(stats["failed"], 1)
        outcome = stats["outcomes"][-1]
        self.assertFalse(outcome["ok"])
        self.assertTrue(outcome["at"], "失败也要带时间，否则 dispatch_at 是空的")
        self.assertIn("没跳到聊天页", outcome["reason"])
        self.assertNotIn("会话列表为空", outcome["reason"])
        rows = sink.of("apply")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "skipped")
        self.assertFalse(rows[0]["ok"])
        self.assertIn("没跳到聊天页", rows[0]["reason"])

    def test_same_failure_streak_aborts_remaining_items(self):
        from src.ai.dispatch import MAX_SAME_FAIL_STREAK

        items = [dict(ITEM, encrypt_job_id=f"E{i}") for i in range(1, 9)]
        adapter = _AdapterNeverOpens()
        stats, _, _ = _run(items, adapter, wait_chat=[False] * 100)
        self.assertEqual(stats["total"], 8)
        self.assertEqual(stats["failed"], MAX_SAME_FAIL_STREAK)
        self.assertEqual(len(stats["outcomes"]), MAX_SAME_FAIL_STREAK)
        # 后面的条目没被碰过：仍是 todo，下一轮还能跑
        self.assertEqual(adapter.open_chat_calls, MAX_SAME_FAIL_STREAK * 2)


class _FakePage:
    """给 BossAdapter.open_conversation 用的最小页面。"""

    def __init__(self, probe_results):
        self._probe_results = list(probe_results)
        self.clicks = []
        self.visible = False
        self.selected = False

    def evaluate(self, js):
        if js == "location.href":
            return "https://www.zhipin.com/web/geek/chat"
        if "textarea" in js and "contenteditable" in js:
            return self.visible
        return self._probe_results.pop(0) if self._probe_results else \
            '{"ok": false, "reason": "会话列表里没有匹配的会话"}'

    def get_value(self, raw):
        return raw

    def native_click(self, x, y):
        self.clicks.append((x, y))
        self.visible = True

    def bring_to_front(self):
        return True


class TestOpenConversationWaitsForList(unittest.TestCase):
    def test_polls_until_list_renders(self):
        page = _FakePage([
            '{"ok": false, "reason": "会话列表还没加载出来", "rows": 0}',
            '{"ok": false, "reason": "会话列表还没加载出来", "rows": 0}',
            '{"ok": true, "matched": true, "rows": 40, "x": 120, "y": 240, "text": "张先生 甲公司"}',
        ])
        adapter = BossAdapter(page)
        res = adapter.open_conversation(hints=["甲公司"], timeout=2.0, wait_list=5.0)
        self.assertTrue(res.get("ok"))
        self.assertTrue(res.get("input_ready"))
        self.assertEqual(page.clicks, [(120, 240)])

    def test_no_match_does_not_click_anything(self):
        page = _FakePage(['{"ok": false, "reason": "会话列表里没有匹配的会话", "rows": 40}'])
        adapter = BossAdapter(page)
        res = adapter.open_conversation(hints=["甲公司"])
        self.assertFalse(res.get("ok"))
        self.assertEqual(page.clicks, [], "匹配不上时绝不能点第一条别人的会话")

    def test_not_on_chat_page_reports_itself(self):
        page = _FakePage(['{"ok": false, "reason": "不在聊天页", "url": "/job_detail/x.html"}'])
        adapter = BossAdapter(page)
        res = adapter.open_conversation(hints=["甲公司"])
        self.assertFalse(res.get("ok"))
        self.assertEqual(res.get("reason"), "不在聊天页")
        self.assertEqual(page.clicks, [])


if __name__ == "__main__":
    unittest.main()
