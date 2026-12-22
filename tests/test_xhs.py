"""小红书适配器契约测试：假页面 + 假浏览器，不联网、不开浏览器。

覆盖两部分：
1. 适配器方法（列表 / 原生点击 / 详情 / 登录探针 / 投递桩）的返回形状。
2. 不改 ``src/collector.py`` 的前提下，``run_collection(site="xhs")`` 能靠
   registry 自动发现完整跑通，并把笔记写入 JSON。
"""
import json
import os
import re
import tempfile
import unittest
from unittest import mock

from src.adapters.registry import create_adapter
from src.adapters.xhs import XhsAdapter
from src.collector import run_collection

NOTE_ID = "note-abc"
XHS_SEARCH = "https://www.xiaohongshu.com/search_result?keyword=AI&type=51"


def _mode(expression):
    match = re.search(r"const mode = '([^']+)';", expression)
    return match.group(1) if match else ""


class FakeXhsPage:
    """只实现页面门面的假页面：按注入脚本里的 marker 分派。"""

    def __init__(self, cards=None, url=XHS_SEARCH, detail=None,
                 login_container=False, click_lands=True, synthetic_lands=True,
                 list_error="", cards_override=None,
                 login_result=None, session_cookie=None):
        self.cards = cards_override if cards_override is not None else (
            cards if cards is not None else [])
        self.list_error = list_error
        self.url = url
        self.detail = detail if detail is not None else {
            "ok": True, "text": "", "app_wall": False, "title": "", "url": url,
        }
        self.login_container = login_container
        self.login_result = login_result
        self.session_cookie = session_cookie
        self.click_lands = click_lands
        self.synthetic_lands = synthetic_lands
        self.filter_calls = []
        self.filter_result = {"ok": True, "stage": "picked", "applied": True, "label": "一天内"}
        self.filter_results = []
        self.evaluate_calls = []
        self.cdp_calls = []
        self.brought_to_front = 0
        self._pending_id = ""

    def evaluate(self, expression, await_promise=False, timeout=30):
        self.evaluate_calls.append(expression)
        if "xhs:list" in expression:
            if self.list_error:
                return json.dumps({"ok": False, "items": [], "total": 0,
                                   "reason": self.list_error})
            items = [
                {
                    "href": card.get("href", ""),
                    "title": card.get("title", ""),
                    "author": card.get("author", ""),
                    "text": card.get("text", ""),
                    "index": index,
                }
                for index, card in enumerate(self.cards)
            ]
            return json.dumps({"ok": True, "items": items, "total": len(items)})
        if "xhs:click" in expression:
            note_id = self._note_id_from_click(expression)
            self._pending_id = note_id
            for index, card in enumerate(self.cards):
                match = re.search(r"/explore/([^/?#]+)", card.get("href") or "")
                if note_id and match and match.group(1) == note_id:
                    if self.synthetic_lands:
                        self.url = (
                            f"https://www.xiaohongshu.com/explore/{note_id}"
                            "?xsec_token=synthetic"
                        )
                    return json.dumps({
                        "ok": True, "index": index, "total": len(self.cards),
                        "x": 120.5, "y": 80.5, "cover": "a.cover",
                        "dispatched": ["mousedown", "mouseup", "click"],
                    })
            return json.dumps({
                "ok": False, "index": -1, "total": len(self.cards),
                "reason": "card_not_found",
            })
        if "xhs:filter" in expression:
            self.filter_calls.append(expression)
            if self.filter_results:
                return json.dumps(self.filter_results.pop(0))
            return json.dumps(self.filter_result)
        if "xhs:detail" in expression:
            return json.dumps(self.detail)
        if "xhs:login" in expression:
            if self.login_result is not None:
                return json.dumps(self.login_result)
            if "xiaohongshu.com" not in self.url:
                return json.dumps({"state": "unknown", "source": "not_xiaohongshu"})
            if self.login_container:
                return json.dumps({"state": "login", "source": "login_container"})
            return json.dumps({"state": "in", "source": "no_login_container"})
        if "xhs:scroll" in expression:
            if _mode(expression) == "position":
                return json.dumps({"ok": True, "scrollTop": 42})
            return json.dumps({"ok": True})
        if expression == "location.reload()":
            return None
        if expression == "location.href":
            return self.url
        if expression.startswith("location.href="):
            self.url = json.loads(expression.split("=", 1)[1])
            return None
        # 回列表逻辑用到的两个最小表达式（放在最后，避免抢前面 xhs:* 脚本的分派）
        if "section.note-item" in expression and "length" in expression:
            return len(self.cards) if "search_result" in self.url else 0
        if "history.back()" in expression:
            self.url = XHS_SEARCH
            return None
        return json.dumps(None)

    def get_value(self, result):
        if isinstance(result, str):
            try:
                return json.loads(result)
            except json.JSONDecodeError:
                return result
        return result

    def bring_to_front(self):
        self.brought_to_front += 1

    def native_click(self, x, y):
        """镜像 BrowserManager.native_click：三个设备级鼠标事件。"""
        self.send_cdp("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
        self.send_cdp("Input.dispatchMouseEvent", {
            "type": "mousePressed", "x": x, "y": y,
            "button": "left", "clickCount": 1,
        })
        self.send_cdp("Input.dispatchMouseEvent", {
            "type": "mouseReleased", "x": x, "y": y,
            "button": "left", "clickCount": 1,
        })
        if self.click_lands and self._pending_id:
            self.url = (
                f"https://www.xiaohongshu.com/explore/{self._pending_id}?xsec_token=fake"
            )

    def send_cdp(self, method, params=None, timeout=30, stop_check=None):
        self.cdp_calls.append({"method": method, "params": dict(params or {})})
        if method == "Network.getAllCookies" and self.session_cookie:
            return {"result": {"cookies": [{
                "name": self.session_cookie,
                "value": "fake-session-value",
                "domain": ".xiaohongshu.com",
                "httpOnly": True,
            }]}}
        return {}

    @staticmethod
    def _note_id_from_click(expression):
        match = re.search(r'const id = ("[^"]*");', expression)
        return json.loads(match.group(1)) if match else ""


class ExplodingPage(FakeXhsPage):
    def evaluate(self, expression, await_promise=False, timeout=30):
        raise RuntimeError("boom")


def cards_fixture():
    return [
        {"href": "/explore/abc123", "title": "AI 招聘", "author": "小明",
         "text": "招聘 AI 工程师，邮箱 hi@example.com"},
        {"href": "", "title": "坏卡", "author": "", "text": "没有链接"},
        {"href": "/explore/def456", "title": "产品经理", "author": "小红",
         "text": "产品招聘"},
    ]


class TestXhsIdentity(unittest.TestCase):
    def test_create_adapter_discovers_platform(self):
        adapter = create_adapter("xhs")
        self.assertIsInstance(adapter, XhsAdapter)
        self.assertEqual(adapter.display_name, "小红书")
        self.assertEqual(adapter.delivery_mode, "unsupported")

    def test_owns_url_and_pick_target(self):
        adapter = XhsAdapter()
        self.assertTrue(adapter.owns_url("https://www.xiaohongshu.com/explore"))
        self.assertFalse(adapter.owns_url("https://www.zhipin.com/web/geek/job"))

        picked = adapter.pick_target([
            {"type": "page", "url": "https://www.xiaohongshu.com/website-login"},
            {"type": "page", "url": "https://www.xiaohongshu.com/explore"},
            {"type": "page", "url": "https://www.xiaohongshu.com/search_result?keyword=AI"},
            {"type": "page", "url": "https://www.zhipin.com/web/geek/job"},
        ])
        self.assertEqual(picked["url"],
                         "https://www.xiaohongshu.com/search_result?keyword=AI")
        self.assertIsNone(adapter.pick_target([{"type": "page", "url": "https://example.com"}]))

    def test_login_url_points_to_explore_not_website_login(self):
        # 2026-12 复测：旧的 /website-login 已被 302 到 oia.xiaohongshu.com/oia
        #（下载 App 页，无二维码）。扫码入口现在就是 /explore（未登录自动弹扫码浮层）。
        adapter = XhsAdapter()
        self.assertEqual(adapter.login_url(), "https://www.xiaohongshu.com/explore")
        self.assertNotIn("website-login", adapter.login_url())

    def test_search_url_has_keyword_and_type_51(self):
        adapter = XhsAdapter()
        url = adapter.search_url({"query": "AI 招聘"})
        self.assertIn("keyword=AI%20%E6%8B%9B%E8%81%98", url)
        self.assertIn("type=51", url)

    def test_matches_criteria_compares_keyword_only(self):
        adapter = XhsAdapter()
        self.assertTrue(adapter.matches_criteria(XHS_SEARCH, {"query": "AI"}))
        self.assertFalse(adapter.matches_criteria(
            "https://www.xiaohongshu.com/search_result?keyword=Python&type=51",
            {"query": "AI"}))
        self.assertFalse(adapter.matches_criteria(
            "https://www.xiaohongshu.com/explore/abc123", {"query": "AI"}))
        self.assertFalse(adapter.matches_criteria(
            "https://www.zhipin.com/web/geek/job?query=AI", {"query": "AI"}))

    def test_probe_online_is_exact_unsupported(self):
        self.assertEqual(
            XhsAdapter().probe_online(NOTE_ID),
            {"ok": False, "reason": "unsupported: note_has_no_online_state"},
        )

    def test_delivery_methods_all_unsupported(self):
        adapter = XhsAdapter(FakeXhsPage())
        expected = {"ok": False, "reason": "unsupported: delivery_mode_email"}
        results = [
            adapter.open_chat(NOTE_ID),
            adapter.open_conversation(["小明"]),
            adapter.chat_input_ready(),
            adapter.chat_url(),
            adapter.fill_greeting("你好"),
            adapter.apply_state(NOTE_ID),
            adapter.apply(NOTE_ID),
            adapter.send_message("你好"),
        ]
        for result in results:
            self.assertEqual(result, expected)

    def test_scroll_position_is_safe(self):
        self.assertEqual(XhsAdapter(FakeXhsPage()).scroll_position(), {"scrollTop": 42})
        self.assertEqual(XhsAdapter(None).scroll_position(), {"scrollTop": 0})
        self.assertEqual(XhsAdapter(ExplodingPage()).scroll_position(), {"scrollTop": 0})


class TestXhsTimeFilter(unittest.TestCase):
    """小红书「筛选 → 发布时间」：默认当天（一天内），可配置。"""

    def test_default_day_maps_to_yitiannei(self):
        page = FakeXhsPage(cards_fixture())
        adapter = XhsAdapter(page, {"filter_wait_s": 0.05})
        res = adapter.apply_search_filters({"query": "AI"})
        self.assertTrue(res["ok"])
        self.assertTrue(res["applied"])
        self.assertEqual(res["label"], "一天内")
        self.assertEqual(len(page.filter_calls), 1)
        self.assertIn("一天内", page.filter_calls[0])
        self.assertIn("发布时间", page.filter_calls[0])

    def test_explicit_week_label(self):
        page = FakeXhsPage(cards_fixture())
        adapter = XhsAdapter(page, {"filter_wait_s": 0.05})
        res = adapter.apply_search_filters({"query": "AI", "time_range": "week"})
        self.assertTrue(res["ok"])
        self.assertEqual(res["label"], "一周内")
        self.assertIn("一周内", page.filter_calls[0])

    def test_already_active_does_not_click(self):
        page = FakeXhsPage(cards_fixture())
        page.filter_result = {"ok": True, "applied": False, "already": True, "label": "一天内"}
        adapter = XhsAdapter(page, {"filter_wait_s": 0.05})
        res = adapter.apply_search_filters({"query": "AI"})
        self.assertTrue(res["ok"])
        self.assertFalse(res["applied"])

    def test_unknown_time_range_is_error(self):
        page = FakeXhsPage(cards_fixture())
        res = XhsAdapter(page, {"filter_wait_s": 0.05}).apply_search_filters(
            {"query": "AI", "time_range": "nope"})
        self.assertFalse(res["ok"])
        self.assertIn("unknown_time_range", res["reason"])
        self.assertEqual(page.filter_calls, [])

    def test_filter_failure_is_reported_not_raised(self):
        page = FakeXhsPage(cards_fixture())
        page.filter_result = {"ok": False, "reason": "no_time_group"}
        res = XhsAdapter(page, {"filter_wait_s": 0.05}).apply_search_filters({"query": "AI"})
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "no_time_group")

    def test_no_page_is_error(self):
        res = XhsAdapter(None).apply_search_filters({"query": "AI"})
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "no_page")

    def test_time_range_capability_declared(self):
        self.assertTrue(getattr(XhsAdapter, "supports_time_range", False))

    def test_opened_then_picked_retries(self):
        """面板异步渲染：第一次只点开（stage=opened），重试后选中并收起。"""
        page = FakeXhsPage(cards_fixture())
        page.filter_results = [
            {"ok": True, "stage": "opened"},
            {"ok": True, "stage": "picked", "applied": True, "label": "一天内"},
        ]
        adapter = XhsAdapter(page, {"filter_wait_s": 0.05})
        res = adapter.apply_search_filters({"query": "AI"})
        self.assertTrue(res["ok"])
        self.assertTrue(res["applied"])
        self.assertEqual(len(page.filter_calls), 2)

    def test_panel_never_opens_reports_panel_not_open(self):
        page = FakeXhsPage(cards_fixture())
        page.filter_result = {"ok": True, "stage": "opened"}
        adapter = XhsAdapter(page, {"filter_wait_s": 0.05, "filter_open_retries": 2})
        res = adapter.apply_search_filters({"query": "AI"})
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "panel_not_open")


class TestXhsList(unittest.TestCase):
    def setUp(self):
        self.page = FakeXhsPage(cards_fixture())
        self.adapter = XhsAdapter(self.page)

    def test_list_jobs_parses_note_id_and_title_and_skips_missing_href(self):
        result = self.adapter.list_jobs()
        self.assertTrue(result["ok"])
        jobs = result["jobs"]
        self.assertEqual([j["job_id"] for j in jobs], ["abc123", "def456"])
        self.assertEqual(jobs[0]["title"], "AI 招聘")
        self.assertEqual(jobs[0]["company"], "小明")
        self.assertEqual(jobs[0]["salary"], "面议")
        self.assertEqual(jobs[0]["area"], "")
        self.assertEqual(jobs[0]["raw"]["href"], "/explore/abc123")
        self.assertEqual(jobs[0]["raw"]["index"], 0)

    def test_list_jobs_evaluate_failure_returns_empty_list(self):
        result = XhsAdapter(ExplodingPage()).list_jobs()
        self.assertFalse(result["ok"])
        self.assertEqual(result["jobs"], [])
        self.assertIn("evaluate_failed", result["reason"])

    def test_list_jobs_probe_failure_is_not_reported_as_empty_list(self):
        page = FakeXhsPage(list_error="selector broke")
        result = XhsAdapter(page).list_jobs()
        self.assertFalse(result["ok"])
        self.assertEqual(result["jobs"], [])
        self.assertEqual(result["reason"], "list_probe_failed:selector broke")

    def test_list_jobs_trims_layout_whitespace(self):
        page = FakeXhsPage(cards_override=[{
            "href": "/explore/n1", "title": "  AI 招聘\n", "author": " 小明 ",
            "text": "", "index": 0,
        }])
        job = XhsAdapter(page).list_jobs()["jobs"][0]
        self.assertEqual(job["title"], "AI 招聘")
        # 列表卡片没有公司字段，company 继续用作者名（仅用于展示与查重）
        self.assertEqual(job["company"], "小明")


class TestXhsClick(unittest.TestCase):
    def test_click_land_timeout_defaults_to_2_5s_and_is_configurable(self):
        # 实测详情浮层约 2s 才把 note id 写进 URL；1s 会把成功点击误判成失败。
        self.assertEqual(XhsAdapter()._click_land_timeout, 2.5)
        self.assertEqual(
            XhsAdapter(click_timing={"click_land_timeout_s": 0.05})._click_land_timeout,
            0.05,
        )

    def test_click_card_prefers_synthetic_events_without_native_click(self):
        page = FakeXhsPage(cards_fixture())
        adapter = XhsAdapter(page, {"click_settle_s": 0, "click_land_timeout_s": 0.02})

        result = adapter.click_card("abc123")

        self.assertEqual(result, {"ok": True, "index": 0, "total": 3, "reason": ""})
        self.assertEqual(page.cdp_calls, [])
        self.assertEqual(page.brought_to_front, 0)
        self.assertTrue(any("xhs:click" in expr for expr in page.evaluate_calls))
        self.assertIn("/explore/abc123", page.url)
        self.assertIn("xsec_token", page.url)

    def test_click_card_missing_card_does_not_click(self):
        page = FakeXhsPage(cards_fixture())
        result = XhsAdapter(
            page, {"click_settle_s": 0, "click_land_timeout_s": 0.02}).click_card("NOPE")

        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "card_not_found")
        self.assertEqual(page.cdp_calls, [])

    def test_click_card_falls_back_to_one_native_click(self):
        page = FakeXhsPage(cards_fixture(), synthetic_lands=False, click_lands=True)
        adapter = XhsAdapter(page, {"click_settle_s": 0, "click_land_timeout_s": 0.02})

        result = adapter.click_card("abc123")

        self.assertEqual(result, {"ok": True, "index": 0, "total": 3, "reason": ""})
        self.assertEqual(len(page.cdp_calls), 3)
        self.assertEqual(
            [c["params"]["type"] for c in page.cdp_calls],
            ["mouseMoved", "mousePressed", "mouseReleased"],
        )
        self.assertTrue(all(c["method"] == "Input.dispatchMouseEvent"
                            for c in page.cdp_calls))
        self.assertEqual(page.cdp_calls[0]["params"]["x"], 120)
        self.assertEqual(page.brought_to_front, 1)

    def test_click_card_reports_failure_after_one_native_fallback(self):
        page = FakeXhsPage(cards_fixture(), synthetic_lands=False, click_lands=False)
        adapter = XhsAdapter(page, {"click_settle_s": 0, "click_land_timeout_s": 0.02})

        result = adapter.click_card("abc123")

        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "click_not_effective")
        # 只兜底一次，不循环重试
        self.assertEqual(len(page.cdp_calls), 3)


class TestXhsBackToList(unittest.TestCase):
    """读完正文必须回到列表页。

    小红书的笔记是同一标签页内的浮层路由：点开卡片后 URL 变成 /explore/<id>，
    列表卡片全部消失。实测不回列表会让采集卡在 10/20 再也不动。
    """

    def test_read_detail_returns_list_restored_true(self):
        page = FakeXhsPage(cards_fixture())
        adapter = XhsAdapter(page)
        adapter.list_jobs()
        page.detail = {"ok": True, "text": "招聘 AI 工程师 hi@example.com",
                       "app_wall": False, "title": "文档标题",
                       "url": "https://www.xiaohongshu.com/explore/abc123"}
        detail = adapter.read_detail("abc123")
        self.assertTrue(detail["success"])
        self.assertTrue(detail["list_restored"], "读完正文应当已经回到列表")

    def test_restore_list_comes_back_from_detail_page(self):
        page = FakeXhsPage(cards_fixture())
        adapter = XhsAdapter(page)
        adapter.list_jobs()
        # 模拟停在详情页：URL 变了（此时卡片数按详情页算 0），history.back 后应回到列表
        page.url = "https://www.xiaohongshu.com/explore/abc123?xsec_token=x"
        self.assertTrue(adapter._restore_list(timeout=1.0))
        self.assertIn("search_result", page.url)

    def test_click_card_recovers_when_stuck_on_detail(self):
        page = FakeXhsPage(cards_fixture())
        adapter = XhsAdapter(page)
        adapter.list_jobs()
        page.url = "https://www.xiaohongshu.com/explore/abc123?xsec_token=x"
        page.cards = cards_fixture()
        result = adapter.click_card("abc123")
        self.assertTrue(result["ok"], "卡在详情页时应先回列表再点")


class TestXhsDetail(unittest.TestCase):
    def test_read_detail_returns_body_and_maps_fields(self):
        page = FakeXhsPage(cards_fixture())
        adapter = XhsAdapter(page)
        adapter.list_jobs()
        page.detail = {
            "ok": True,
            "text": "招聘 AI 工程师，邮箱 hi@example.com  Base 杭州",
            "app_wall": False,
            "title": "文档标题",
            "url": "https://www.xiaohongshu.com/explore/abc123?xsec_token=fake",
        }

        detail = adapter.read_detail("abc123")

        self.assertTrue(detail["success"])
        self.assertEqual(detail["source"], "xhs-note")
        self.assertEqual(detail["security_id"], "abc123")
        self.assertEqual(detail["encrypt_job_id"], "abc123")
        self.assertEqual(detail["title"], "AI 招聘")
        # 公司名宁可空着也别拿作者顶（ADR-0009），作者单独放 author
        self.assertEqual(detail["company"], "")
        self.assertEqual(detail["author"], "小明")
        self.assertEqual(detail["boss_name"], "小明")
        self.assertEqual(detail["salary"], "面议")
        self.assertEqual(detail["location"], "")
        self.assertEqual(detail["experience"], "")
        self.assertEqual(detail["degree"], "")
        self.assertIn("hi@example.com", detail["jd"])
        self.assertEqual(detail["skills"], [])
        self.assertEqual(detail["welfare"], [])
        self.assertEqual(detail["job_labels"], [])
        self.assertEqual(detail["company_labels"], [])
        self.assertEqual(detail["platform"], "xhs")
        self.assertIn("/explore/abc123", detail["note_url"])

    def test_read_detail_falls_back_to_document_title(self):
        page = FakeXhsPage(cards_fixture())
        adapter = XhsAdapter(page)
        page.detail = {"ok": True, "text": "正文", "app_wall": False,
                       "title": "文档标题", "url": ""}

        detail = adapter.read_detail("no-map-note")

        self.assertEqual(detail["title"], "文档标题")

    def test_app_wall_is_skip_not_exception(self):
        page = FakeXhsPage(cards_fixture())
        page.detail = {"ok": True, "text": "", "app_wall": True,
                       "title": "", "url": page.url}

        detail = XhsAdapter(page).read_detail("abc123")

        self.assertFalse(detail["success"])
        self.assertTrue(detail["skipped"])
        self.assertEqual(detail["skip_reason"], "app_wall")
        self.assertEqual(detail["reason"], "app_wall")
        self.assertEqual(detail["error"], "app_wall")
        self.assertIn("App", detail["message"])

    def test_read_detail_timeout_returns_error(self):
        page = FakeXhsPage(cards_fixture())
        detail = XhsAdapter(page).read_detail("abc123", max_wait=0.05)

        self.assertEqual(detail["error"], "timeout")
        self.assertIn("message", detail)

    def test_detail_payload_attaches_extracted_fields(self):
        adapter = XhsAdapter()
        body = "招 AI 工程师\nBase：杭州 / 余杭\n📮 hi@example.com"

        detail = XhsAdapter._detail_payload(
            adapter, "note-1", body, {"title": "笔记标题", "url": "u"})

        self.assertEqual(detail["location"], "杭州 / 余杭")
        self.assertEqual(detail["base"], "杭州 / 余杭")
        self.assertEqual(
            detail["contacts"],
            {"email": "hi@example.com", "emails": ["hi@example.com"]},
        )
        # 抽不到公司名时仍回退到作者（这里没有作者，保持空）。
        self.assertEqual(detail["company"], "")
        self.assertFalse(detail["is_agency"])
        self.assertEqual(detail["agency_hits"], [])
        self.assertEqual(detail["jd"], body)
        self.assertEqual(detail["salary"], "面议")


class TestXhsLoginProbe(unittest.TestCase):
    def test_login_container_means_not_logged_in(self):
        page = FakeXhsPage(login_container=True)
        self.assertEqual(XhsAdapter(page).probe_login(),
                         {"state": "login", "source": "login_container"})

    def test_no_login_container_means_logged_in(self):
        page = FakeXhsPage(login_container=False)
        self.assertEqual(XhsAdapter(page).probe_login(),
                         {"state": "in", "source": "no_login_container"})

    def test_probe_exception_is_unknown(self):
        self.assertEqual(XhsAdapter(ExplodingPage()).probe_login(),
                         {"state": "unknown", "source": "exception"})

    def test_unknown_dom_falls_back_to_session_cookie(self):
        # 页面还在加载 / 跳转中，DOM 探针读不到东西 → 用 CDP 的 httpOnly cookie 兜底
        page = FakeXhsPage(login_result={"state": "unknown", "source": "no_signal"},
                           session_cookie="web_session")
        self.assertEqual(XhsAdapter(page).probe_login(),
                         {"state": "in", "source": "cookie:web_session"})
        self.assertIn("Network.getAllCookies",
                      [c["method"] for c in page.cdp_calls])

    def test_exception_with_session_cookie_is_logged_in(self):
        # evaluate 撞上执行上下文切换抛异常，但 cookie 在 → 已登录，不弹扫码框
        page = ExplodingPage(session_cookie="id_token")
        self.assertEqual(XhsAdapter(page).probe_login(),
                         {"state": "in", "source": "cookie:id_token"})

    def test_unknown_without_cookie_stays_unknown(self):
        page = FakeXhsPage(login_result={"state": "unknown", "source": "no_signal"})
        self.assertEqual(XhsAdapter(page).probe_login(),
                         {"state": "unknown", "source": "no_signal"})

    def test_explicit_login_wins_over_cookie(self):
        # 页面明确显示登录浮层（cookie 可能已过期）→ 以页面为准
        page = FakeXhsPage(login_container=True, session_cookie="web_session")
        self.assertEqual(XhsAdapter(page).probe_login(),
                         {"state": "login", "source": "login_container"})

    def test_cookie_from_other_domain_is_ignored(self):
        page = FakeXhsPage(login_result={"state": "unknown", "source": "no_signal"})
        page.send_cdp = lambda method, params=None, timeout=30, stop_check=None: {
            "result": {"cookies": [{
                "name": "web_session", "value": "x", "domain": ".example.com",
            }]}
        }
        self.assertEqual(XhsAdapter(page).probe_login(),
                         {"state": "unknown", "source": "no_signal"})


class TestCollectorLoginProbeSettling(unittest.TestCase):
    def test_probe_login_settled_retries_unknown(self):
        from src.collector import _probe_login_settled

        class _Adapter:
            def __init__(self):
                self.calls = 0

            def probe_login(self):
                self.calls += 1
                if self.calls < 3:
                    return {"state": "unknown", "source": "no_signal"}
                return {"state": "in", "source": "cookie:web_session"}

        adapter = _Adapter()
        with mock.patch("src.collector.time.sleep"):
            probe = _probe_login_settled(adapter)

        self.assertEqual(probe["state"], "in")
        self.assertEqual(adapter.calls, 3)

    def test_probe_login_settled_returns_login_immediately(self):
        from src.collector import _probe_login_settled

        class _Adapter:
            def __init__(self):
                self.calls = 0

            def probe_login(self):
                self.calls += 1
                return {"state": "login", "source": "login_container"}

        adapter = _Adapter()
        with mock.patch("src.collector.time.sleep"):
            probe = _probe_login_settled(adapter)

        self.assertEqual(probe["state"], "login")
        self.assertEqual(adapter.calls, 1)


class TestCollectorReloadWait(unittest.TestCase):
    """刷新后必须等新文档替换旧文档：否则 wait_results 读到旧列表/旧筛选状态。"""

    def test_reload_waits_until_new_document_complete(self):
        from src.collector import _reload_and_wait

        states = iter(["old", "loading", "done"])

        class _Browser:
            def evaluate(self, expr):
                if expr.startswith("window.__almaReloadMarker"):
                    return None
                return next(states)

            def get_value(self, r):
                return r

        class _Adapter:
            def __init__(self):
                self.reloads = 0

            def reload(self):
                self.reloads += 1
                return {"ok": True, "reason": ""}

        adapter = _Adapter()
        with mock.patch("src.collector.time.sleep") as slept:
            res = _reload_and_wait(adapter, _Browser())

        self.assertTrue(res["ok"])
        self.assertEqual(adapter.reloads, 1)
        self.assertGreaterEqual(slept.call_count, 3)

    def test_reload_returns_immediately_when_state_unreadable(self):
        from src.collector import _reload_and_wait

        class _Browser:
            def evaluate(self, expr):
                return None

            def get_value(self, r):
                return r

        class _Adapter:
            def reload(self):
                return {"ok": True, "reason": ""}

        with mock.patch("src.collector.time.sleep") as slept:
            res = _reload_and_wait(_Adapter(), _Browser())

        self.assertTrue(res["ok"])
        self.assertEqual(slept.call_count, 1)

    def test_reload_context_destroyed_keeps_waiting(self):
        """文档切换中 evaluate 会抛异常：不能当成「刷新结束」，继续等到 done。"""
        from src.collector import _reload_and_wait

        seq = [RuntimeError("Execution context was destroyed"), "loading", "done"]

        class _Browser:
            def evaluate(self, expr):
                if expr.startswith("window.__almaReloadMarker"):
                    return None
                nxt = seq.pop(0)
                if isinstance(nxt, Exception):
                    raise nxt
                return nxt

            def get_value(self, r):
                return r

        class _Adapter:
            def reload(self):
                return {"ok": True, "reason": ""}

        with mock.patch("src.collector.time.sleep") as slept:
            res = _reload_and_wait(_Adapter(), _Browser())

        self.assertTrue(res["ok"])
        self.assertEqual(seq, [])
        self.assertGreaterEqual(slept.call_count, 3)


class TestGotoSearchLanding(unittest.TestCase):
    """导航必须确认实际落地成搜索页：页面还在加载时跳转会被初始导航覆盖。"""

    def _make(self, land_after):
        class _Browser:
            def __init__(self):
                self.url = "https://www.xiaohongshu.com/explore"
                self.navs = 0

            def evaluate(self, expr, await_promise=False, timeout=30):
                if expr == "location.href":
                    return self.url
                if expr.startswith("location.href="):
                    self.navs += 1
                    if land_after and self.navs >= land_after:
                        self.url = json.loads(expr.split("=", 1)[1])
                    return None
                return None

            def get_value(self, r):
                return r

        class _Adapter:
            def __init__(self):
                self.wait_calls = 0

            def search_url(self, c):
                return "https://www.xiaohongshu.com/search_result?keyword=" + c["query"] + "&type=51"

            def matches_criteria(self, url, c):
                return "/search_result" in url and c["query"] in url

            def wait_results(self, timeout=14.0):
                self.wait_calls += 1
                return {"ok": True, "state": "ready", "reason": ""}

            def probe_login(self):
                return {"state": "in", "source": "test"}

        class _Ctrl:
            def log(self, *a, **k):
                pass

        return _Browser(), _Adapter(), _Ctrl()

    def test_nav_retries_until_landed(self):
        from src.collector import _goto_search

        browser, adapter, ctrl = self._make(land_after=2)
        with mock.patch("src.collector.time.sleep"), \
                mock.patch("src.collector.NAV_LAND_TIMEOUT", 0.05):
            ready = _goto_search(browser, adapter, {"query": "AI"}, ctrl)

        self.assertEqual(ready["state"], "ready")
        self.assertEqual(browser.navs, 2)
        self.assertEqual(adapter.wait_calls, 1)

    def test_nav_never_lands_does_not_read_current_page(self):
        from src.collector import _goto_search

        browser, adapter, ctrl = self._make(land_after=None)
        with mock.patch("src.collector.time.sleep"), \
                mock.patch("src.collector.NAV_LAND_TIMEOUT", 0.05):
            ready = _goto_search(browser, adapter, {"query": "AI"}, ctrl)

        self.assertFalse(ready["ok"])
        self.assertEqual(ready["reason"], "navigation_not_landed")
        self.assertEqual(ready["state"], "timeout")
        self.assertEqual(adapter.wait_calls, 0)
        self.assertEqual(browser.navs, 3)


class TestWaitPageLoaded(unittest.TestCase):
    def test_waits_until_complete(self):
        from src.collector import _wait_page_loaded

        states = iter(["loading", "interactive", "complete"])

        class _B:
            def evaluate(self, expr, await_promise=False, timeout=30):
                return next(states)

            def get_value(self, r):
                return r

        with mock.patch("src.collector.time.sleep"):
            self.assertTrue(_wait_page_loaded(_B(), timeout=5))
        self.assertEqual(list(states), [])

    def test_unreadable_state_returns_immediately(self):
        from src.collector import _wait_page_loaded

        class _B:
            def evaluate(self, expr, await_promise=False, timeout=30):
                return None

            def get_value(self, r):
                return r

        with mock.patch("src.collector.time.sleep") as slept:
            self.assertFalse(_wait_page_loaded(_B(), timeout=5))
        self.assertEqual(slept.call_count, 0)


class TestXhsWaitResultsLoginState(unittest.TestCase):
    def _wait(self, page):
        with mock.patch("src.adapters.xhs.time.sleep"):
            return XhsAdapter(page).wait_results(timeout=0)

    def test_explicit_login_returns_login(self):
        page = FakeXhsPage(login_container=True)
        self.assertEqual(self._wait(page)["state"], "login")

    def test_unknown_is_timeout_not_login(self):
        # 页面还没加载出来（unknown）不能当成未登录弹扫码框
        page = FakeXhsPage(login_result={"state": "unknown", "source": "no_signal"})
        self.assertEqual(self._wait(page)["state"], "timeout")

    def test_logged_in_without_results_is_timeout(self):
        page = FakeXhsPage(login_container=False)
        self.assertEqual(self._wait(page)["state"], "timeout")


class FakeBrowser:
    """完整采集流程用的假 BrowserManager：只读 URL、不碰网络。"""

    instances = []

    def __init__(self, config=None):
        self.config = config
        self.port = 0
        self.ws = None
        self.should_stop = None
        self.url = "https://www.xiaohongshu.com/explore"
        self.cdp_calls = []
        self._pending_id = ""
        FakeBrowser.instances.append(self)

    def try_connect_existing(self):
        return True

    def launch(self, start_url=None):
        if start_url:
            self.url = start_url
        return True

    def list_pages(self):
        return [{"type": "page", "url": self.url, "webSocketDebuggerUrl": "ws://fake"}]

    def connect_ws(self, ws_url):
        self.ws = ws_url
        return True

    def evaluate(self, expression, await_promise=False, timeout=30):
        if expression == "location.href":
            return self.url
        if expression.startswith("location.href="):
            self.url = json.loads(expression.split("=", 1)[1])
            return None
        if expression == "location.reload()":
            return None
        if "xhs:list" in expression:
            return json.dumps({
                "ok": True,
                "items": [{
                    "href": "/explore/note123",
                    "title": "AI 工程师",
                    "author": "招聘小李",
                    "text": "AI 招聘，邮箱 hi@example.com",
                    "index": 0,
                }],
                "total": 1,
            })
        if "xhs:filter" in expression:
            # 发布时间筛选：already 了就不点，避免等列表刷新
            self.filter_exprs = getattr(self, "filter_exprs", [])
            self.filter_exprs.append(expression)
            return json.dumps({"ok": True, "applied": False, "already": True,
                               "label": "一天内"})
        if "xhs:click" in expression:
            match = re.search(r'const id = ("[^"]*");', expression)
            self._pending_id = json.loads(match.group(1)) if match else ""
            if self._pending_id:
                self.url = (
                    f"https://www.xiaohongshu.com/explore/{self._pending_id}"
                    "?xsec_token=synthetic"
                )
            return json.dumps({
                "ok": True, "index": 0, "total": 1,
                "x": 120.5, "y": 80.5, "cover": "a.cover",
                "dispatched": ["mousedown", "mouseup", "click"],
            })
        if "xhs:detail" in expression:
            return json.dumps({
                "ok": True,
                "text": "招聘 AI 工程师，邮箱 hi@example.com",
                "app_wall": False,
                "title": "AI 招聘笔记",
                "url": self.url,
            })
        if "xhs:login" in expression:
            return json.dumps({"state": "in", "source": "no_login_container"})
        if "xhs:scroll" in expression:
            if _mode(expression) == "position":
                return json.dumps({"ok": True, "scrollTop": 0})
            return json.dumps({"ok": True})
        return json.dumps(None)

    def get_value(self, result):
        if isinstance(result, str):
            try:
                return json.loads(result)
            except json.JSONDecodeError:
                return result
        return result

    def bring_to_front(self):
        pass

    def native_click(self, x, y):
        self.send_cdp("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
        self.send_cdp("Input.dispatchMouseEvent", {
            "type": "mousePressed", "x": x, "y": y,
            "button": "left", "clickCount": 1,
        })
        self.send_cdp("Input.dispatchMouseEvent", {
            "type": "mouseReleased", "x": x, "y": y,
            "button": "left", "clickCount": 1,
        })
        if self._pending_id:
            self.url = (
                f"https://www.xiaohongshu.com/explore/{self._pending_id}?xsec_token=fake"
            )

    def send_cdp(self, method, params=None, timeout=30, stop_check=None):
        self.cdp_calls.append({"method": method, "params": dict(params or {})})
        return {}

    def disconnect(self):
        self.ws = None


class QuietController:
    def __init__(self):
        self.logs = []
        self.final_state = None

    def log(self, msg="", level="info", end="\n"):
        self.logs.append(str(msg))

    def progress(self, done, total, stats=None):
        pass

    def status(self, state, detail=None):
        self.final_state = state

    def wait_user(self, reason, kind="confirm"):
        raise AssertionError(f"小红书流程不该等待人工输入: {reason}")

    def should_stop(self):
        return False

    def should_pause(self):
        return False


class TestXhsFullPipeline(unittest.TestCase):
    def test_run_collection_end_to_end_writes_one_note(self):
        FakeBrowser.instances.clear()
        ctrl = QuietController()
        with tempfile.TemporaryDirectory() as out_dir:
            config = {"output_dir": out_dir}
            with mock.patch("src.collector.BrowserManager", FakeBrowser), \
                    mock.patch("src.collector.get_config", return_value=config), \
                    mock.patch("src.storage.events.get_config", return_value=config):
                run_collection(
                    count=1, site="xhs", query="AI", keyword_search=True,
                    tag="xhscheck", speed="fast", controller=ctrl,
                )

            self.assertEqual(ctrl.final_state, "done")
            json_files = [p for p in os.listdir(out_dir) if p.endswith(".json")]
            self.assertEqual(len(json_files), 1)
            with open(os.path.join(out_dir, json_files[0]), encoding="utf-8") as f:
                saved = json.load(f)

        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["encrypt_job_id"], "note123")
        self.assertEqual(saved[0]["security_id"], "note123")
        self.assertEqual(saved[0]["platform"], "xhs")
        self.assertEqual(saved[0]["salary"], "面议")
        self.assertIn("hi@example.com", saved[0]["jd"])
        # 正文里没写公司名 → company 为空，作者单独记在 author（ADR-0009）
        self.assertEqual(saved[0]["company"], "")
        self.assertEqual(saved[0]["author"], "招聘小李")

    def test_run_collection_applies_time_range_filter_after_results_ready(self):
        """搜索结果就绪后要点「发布时间」筛选；time_range 默认当天（一天内）。"""
        FakeBrowser.instances.clear()
        ctrl = QuietController()
        with tempfile.TemporaryDirectory() as out_dir:
            config = {"output_dir": out_dir}
            with mock.patch("src.collector.BrowserManager", FakeBrowser), \
                    mock.patch("src.collector.get_config", return_value=config), \
                    mock.patch("src.storage.events.get_config", return_value=config):
                run_collection(
                    count=1, site="xhs", query="AI", keyword_search=True,
                    tag="xhscheck", speed="fast", controller=ctrl,
                )
        browser = FakeBrowser.instances[-1]
        exprs = getattr(browser, "filter_exprs", [])
        self.assertTrue(exprs, "结果页就绪后应调用 apply_search_filters")
        self.assertIn("一天内", exprs[0])

    def test_run_collection_retries_unknown_login_probe_instead_of_asking_login(self):
        """已登录但页面还在加载（probe 暂时 unknown）时，不能弹扫码登录。"""
        FakeBrowser.instances.clear()
        ctrl = QuietController()  # wait_user 会直接 AssertionError
        probes = [
            {"state": "unknown", "source": "no_signal"},
            {"state": "in", "source": "cookie:web_session"},
        ]
        with tempfile.TemporaryDirectory() as out_dir:
            config = {"output_dir": out_dir}
            with mock.patch("src.collector.BrowserManager", FakeBrowser), \
                    mock.patch("src.collector.get_config", return_value=config), \
                    mock.patch("src.storage.events.get_config", return_value=config), \
                    mock.patch.object(XhsAdapter, "probe_login", side_effect=probes):
                run_collection(
                    count=1, site="xhs", query="AI", keyword_search=True,
                    tag="xhscheck", speed="fast", controller=ctrl,
                )

        self.assertEqual(ctrl.final_state, "done")

    def test_run_collection_passes_explicit_time_range(self):
        FakeBrowser.instances.clear()
        ctrl = QuietController()
        with tempfile.TemporaryDirectory() as out_dir:
            config = {"output_dir": out_dir}
            with mock.patch("src.collector.BrowserManager", FakeBrowser), \
                    mock.patch("src.collector.get_config", return_value=config), \
                    mock.patch("src.storage.events.get_config", return_value=config):
                run_collection(
                    count=1, site="xhs", query="AI", keyword_search=True,
                    tag="xhscheck", speed="fast", controller=ctrl, time_range="week",
                )
        browser = FakeBrowser.instances[-1]
        exprs = getattr(browser, "filter_exprs", [])
        self.assertTrue(exprs)
        self.assertIn("一周内", exprs[0])


if __name__ == "__main__":
    unittest.main()
