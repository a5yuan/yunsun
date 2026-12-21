"""稳定卡片身份：列表刷新后 job_id 会变，encrypt_job_id 不变。

复现背景（2026-12-21 BOSS 实测）：securityId 每次刷新列表都会变；用 job_id 做
「已处理」标记会让刷新后的同一岗位被当成新岗位再点一遍，还被记成「重复」。
"""
import unittest

from src.collector import _card_uid, _list_fingerprint


class TestCardUid(unittest.TestCase):
    def test_prefers_encrypt_job_id(self):
        card = {"job_id": "sid-1", "encrypt_job_id": "eid-1"}
        self.assertEqual(_card_uid(card), "eid-1")

    def test_falls_back_to_job_id(self):
        self.assertEqual(_card_uid({"job_id": "sid-1", "encrypt_job_id": ""}), "sid-1")
        self.assertEqual(_card_uid({"job_id": "sid-1"}), "sid-1")
        self.assertEqual(_card_uid({}), "")

    def test_fingerprint_uses_stable_ids(self):
        """刷新后列表内容没变（只是一堆 securityId 变了）→ 指纹必须一致。"""
        before = [
            {"job_id": "s1", "encrypt_job_id": "e1"},
            {"job_id": "s2", "encrypt_job_id": "e2"},
        ]
        after = [
            {"job_id": "s9", "encrypt_job_id": "e1"},
            {"job_id": "s8", "encrypt_job_id": "e2"},
        ]
        self.assertEqual(_list_fingerprint(before), _list_fingerprint(after))

    def test_boss_to_card_carries_encrypt_job_id(self):
        from src.adapters.boss import BossAdapter

        card = BossAdapter._to_card({
            "securityId": "sid-1", "encryptJobId": "eid-1", "jobName": "T",
            "salaryDesc": "10-20K", "areaDistrict": "南山区", "brandName": "C",
        })
        self.assertEqual(card["job_id"], "sid-1")
        self.assertEqual(card["encrypt_job_id"], "eid-1")


if __name__ == "__main__":
    unittest.main()
