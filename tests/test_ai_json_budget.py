"""推理模型的「思考吃光 max_tokens」问题。

deepseek-v4.1-flash 这类推理型模型会把思考写进 reasoning_content，
但也计入 completion_tokens。预算给小了：
  - 思考吃完 900 → content 空 → 「模型返回为空」
  - 写了一半 → 半截 JSON → 「JSON 不完整（括号未闭合）」
两种响应的 finish_reason 都是 "length"。chat_json 应该在此时加预算重试一次，
而不是把这条岗位判成「模型调用失败」。
"""
import unittest
from unittest import mock

from src.ai.client import LLMClient


def _resp(payload):
    r = mock.Mock()
    r.status_code = 200
    r.text = ""
    r.json.return_value = payload
    return r


def _payload(content, finish_reason="stop"):
    return {"choices": [{"message": {"content": content}, "finish_reason": finish_reason}]}


class TestChatJsonBudgetRetry(unittest.TestCase):
    def setUp(self):
        p = mock.patch("src.storage.events.record", lambda *a, **kw: None)
        p.start()
        self.addCleanup(p.stop)

    def client(self):
        return LLMClient("http://llm.invalid/v1", api_key="k", model="reasoner")

    def test_truncated_json_is_retried_with_bigger_budget(self):
        truncated = _payload('{"score": 66, "verdict": "maybe", "reasons": ["要求…', "length")
        whole = _payload('{"score": 66, "verdict": "maybe", "reasons": ["要求"]}', "stop")
        with mock.patch("src.ai.client.requests.post",
                        side_effect=[_resp(truncated), _resp(whole)]) as post:
            out = self.client().chat_json([{"role": "user", "content": "hi"}], max_tokens=900)
        self.assertEqual(out["score"], 66)
        self.assertEqual(post.call_count, 2)
        second = post.call_args_list[1].kwargs["json"]
        self.assertGreater(second["max_tokens"], 900,
                           "第二次必须加预算（reasoning 也来自这个额度）")
        self.assertEqual(second["max_tokens"], 2700)

    def test_empty_content_from_length_is_retried(self):
        """思考吃完 900 → content 空串：也要加预算重试，不能判成「模型返回为空」。"""
        empty = _payload("", "length")
        whole = _payload('{"score": 80, "verdict": "apply"}', "stop")
        with mock.patch("src.ai.client.requests.post",
                        side_effect=[_resp(empty), _resp(whole)]) as post:
            out = self.client().chat_json([{"role": "user", "content": "hi"}], max_tokens=900)
        self.assertEqual(out["verdict"], "apply")
        self.assertEqual(post.call_count, 2)

    def test_normal_answer_is_not_retried(self):
        ok = _payload('{"score": 70}')
        with mock.patch("src.ai.client.requests.post", return_value=_resp(ok)) as post:
            self.client().chat_json([{"role": "user", "content": "hi"}], max_tokens=900)
        self.assertEqual(post.call_count, 1)

    def test_non_json_stop_answer_is_not_retried(self):
        """模型正常作答、但不是 JSON：加预算也没用，别白花钱。"""
        bad = _payload("抱歉，我无法回答", "stop")
        with mock.patch("src.ai.client.requests.post", return_value=_resp(bad)) as post:
            with self.assertRaises(Exception):
                self.client().chat_json([{"role": "user", "content": "hi"}], max_tokens=900)
        self.assertEqual(post.call_count, 1)

    def test_budget_is_capped(self):
        truncated = _payload("", "length")
        with mock.patch("src.ai.client.requests.post",
                        return_value=_resp(truncated)) as post:
            with self.assertRaises(Exception):
                self.client().chat_json([{"role": "user", "content": "hi"}], max_tokens=2600)
        second = post.call_args_list[1].kwargs["json"]
        self.assertLessEqual(second["max_tokens"], 4096)
        self.assertEqual(post.call_count, 2)

    def test_at_cap_no_second_request(self):
        truncated = _payload("", "length")
        with mock.patch("src.ai.client.requests.post",
                        return_value=_resp(truncated)) as post:
            with self.assertRaises(Exception):
                self.client().chat_json([{"role": "user", "content": "hi"}], max_tokens=4096)
        self.assertEqual(post.call_count, 1, "已经在封顶，再发一次也一样")


class TestModelErrorNotCached(unittest.TestCase):
    """模型调用失败不是「判断」，不该当成筛过的结果留在计划里。"""

    def test_failed_call_is_marked_model_error(self):
        from src.ai.client import LLMError
        from src.ai.screen import screen_jobs

        class _Client:
            def chat_json(self, *a, **kw):
                raise LLMError("模型返回为空")

        results = screen_jobs(_Client(), [{"encrypt_job_id": "E1", "title": "岗", "jd": "写 Python"}],
                              lambda j: ("默认", "简历"), concurrency=1)
        self.assertTrue(results[0].get("model_error"))
        self.assertIn("模型调用失败", results[0]["reasons"][0])

    def test_split_cached_drops_model_error(self):
        from src.ai.pipeline import _split_cached
        items = [
            {"encrypt_job_id": "E1", "verdict": "skip", "model_error": True, "score": 0},
            {"encrypt_job_id": "E2", "verdict": "apply", "score": 80},
            {"encrypt_job_id": "E3", "verdict": "skip", "excluded_by": "prefilter"},
        ]
        old, cached = _split_cached(items)
        self.assertIn("E2", cached)
        self.assertNotIn("E1", cached, "模型失败不是判断，重筛必须重算")
        self.assertNotIn("E3", cached)
        self.assertIn("E1", old, "旧条目仍留着，dispatch 记录不能丢")


class TestScreenBudget(unittest.TestCase):
    """筛选必须给够预算：推理模型的思考也吃这个额度。"""

    def test_analyze_job_asks_for_reasoning_budget(self):
        calls = []

        class Fake:
            def chat_json(self, messages, max_tokens=900):
                calls.append(max_tokens)
                return {"score": 70, "verdict": "maybe", "reasons": [], "gaps": [],
                        "greeting": "hi"}

        from src.ai.screen import analyze_job
        analyze_job(Fake(), {"title": "t", "jd": "负责开发"}, "简历正文", channel="chat")
        self.assertGreaterEqual(calls[0], 2000,
                                "900 会被思考吃光（实测 out=900/900）")


class TestMalformedJsonRetry(unittest.TestCase):
    """2026-12-30 10:01：一条岗位「JSON 解析失败: Expecting ',' delimiter」。

    括号闭合、finish_reason=stop，不是思考吃光预算——原样再问一次就好。
    和「根本没给 JSON」区分：那种重试也是白花钱。
    """

    def setUp(self):
        p = mock.patch("src.storage.events.record", lambda *a, **kw: None)
        p.start()
        self.addCleanup(p.stop)

    def client(self):
        return LLMClient("http://llm.invalid/v1", api_key="k", model="reasoner")

    def test_malformed_json_is_retried_once(self):
        bad = _payload('{"score": 66, "verdict" "maybe"}', "stop")
        good = _payload('{"score": 66, "verdict": "maybe"}', "stop")
        with mock.patch("src.ai.client.requests.post",
                        side_effect=[_resp(bad), _resp(good)]) as post:
            out = self.client().chat_json([{"role": "user", "content": "hi"}], max_tokens=900)
        self.assertEqual(out["score"], 66)
        self.assertEqual(post.call_count, 2)
        second = post.call_args_list[1].kwargs["json"]
        self.assertEqual(second["max_tokens"], 900, "语法错不是额度问题，不要加预算")

    def test_malformed_json_twice_still_raises(self):
        from src.ai.client import LLMError

        bad = _payload('{"score": 66, "verdict" "maybe"}', "stop")
        with mock.patch("src.ai.client.requests.post",
                        side_effect=[_resp(bad), _resp(bad)]) as post:
            with self.assertRaises(LLMError) as ctx:
                self.client().chat_json([{"role": "user", "content": "hi"}], max_tokens=900)
        self.assertEqual(post.call_count, 2, "只重试一次，不能无限重问")
        self.assertIn("JSON 解析失败", str(ctx.exception))

    def test_no_json_at_all_is_not_retried(self):
        """模型根本没给 JSON：重试也是白花钱（和截断/语法错不是一类）。"""
        plain = _payload("我觉得这个岗位还行", "stop")
        with mock.patch("src.ai.client.requests.post", return_value=_resp(plain)) as post:
            with self.assertRaises(Exception):
                self.client().chat_json([{"role": "user", "content": "hi"}], max_tokens=900)
        self.assertEqual(post.call_count, 1)


if __name__ == "__main__":
    unittest.main()
