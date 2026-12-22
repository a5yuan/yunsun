"""输出写入与查重口径的单元测试。

运行：
    .venv/Scripts/python -m unittest discover -s tests -v
"""
import json
import os
import tempfile
import unittest

from src.storage.writer import OutputWriter


def _job(title="后端工程师", company="示例公司", location="北京·朝阳区", eid="eid-1"):
    return {
        "title": title,
        "company": company,
        "location": location,
        "encrypt_job_id": eid,
        "salary": "20-30K",
        "jd": "示例 JD",
    }


class TestOutputWriter(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.writer = OutputWriter(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_save_job_writes_json_and_md(self):
        self.writer.save_job(_job(), 1)
        with open(self.writer.json_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(len(data), 1)
        self.assertTrue(os.path.exists(self.writer.md_path))

    def test_same_title_company_and_area_is_duplicate(self):
        self.writer.save_job(_job(), 1)
        self.assertTrue(self.writer.is_duplicate("后端工程师", "示例公司", "朝阳区"))

    def test_same_title_company_without_area_is_duplicate(self):
        self.writer.save_job(_job(), 1)
        self.assertTrue(self.writer.is_duplicate("后端工程师", "示例公司"))

    def test_different_area_is_not_duplicate(self):
        self.writer.save_job(_job(location="北京·朝阳区"), 1)
        self.assertFalse(self.writer.is_duplicate("后端工程师", "示例公司", "海淀区"))

    def test_missing_area_on_existing_job_falls_back_to_duplicate(self):
        self.writer.save_job(_job(location="北京"), 1)
        self.assertTrue(self.writer.is_duplicate("后端工程师", "示例公司", "海淀区"))

    def test_space_separated_location_area(self):
        """BOSS 的 locationName 是空格分隔的「深圳 南山区 科技园」，区域去重得认。"""
        self.writer.save_job(_job(location="深圳 南山区 科技园"), 1)
        self.assertTrue(self.writer.is_duplicate("后端工程师", "示例公司", "南山区"))
        self.assertFalse(self.writer.is_duplicate("后端工程师", "示例公司", "福田区"))

    def test_has_job_id(self):
        self.writer.save_job(_job(eid="eid-1"), 1)
        self.assertTrue(self.writer.has_job_id("eid-1"))
        self.assertFalse(self.writer.has_job_id("eid-2"))
        self.assertFalse(self.writer.has_job_id(""))

    def test_old_records_without_job_id_do_not_crash(self):
        self.writer.save_job({"title": "旧岗位", "company": "旧公司"}, 1)
        self.assertFalse(self.writer.has_job_id("eid-x"))
        self.assertTrue(self.writer.is_duplicate("旧岗位", "旧公司"))

    def test_history_file_duplicate_by_job_id(self):
        """昨天采过的岗位今天再搜到：跨天按 encrypt_job_id 判重复。"""
        old = os.path.join(self.tmp.name, "jobs_2026-12-01_Agent.json")
        with open(old, "w", encoding="utf-8") as f:
            json.dump([_job(eid="eid-old")], f, ensure_ascii=False)

        writer = OutputWriter(self.tmp.name, tag="Agent")
        self.assertTrue(writer.has_job_id("eid-old"))
        self.assertFalse(writer.has_job_id("eid-new"))

    def test_history_file_duplicate_by_title_company_area(self):
        """没有稳定 ID 的老记录也能靠 title + company + 区域挡住。"""
        old = os.path.join(self.tmp.name, "jobs_2026-12-01_old.json")
        with open(old, "w", encoding="utf-8") as f:
            json.dump([{"title": "旧岗位", "company": "旧公司",
                        "location": "北京·朝阳区"}], f, ensure_ascii=False)

        writer = OutputWriter(self.tmp.name, tag="Agent")
        self.assertTrue(writer.is_duplicate("旧岗位", "旧公司", "朝阳区"))
        self.assertFalse(writer.is_duplicate("旧岗位", "旧公司", "海淀区"))

    def test_history_file_without_job_id_does_not_block_new_id(self):
        old = os.path.join(self.tmp.name, "jobs_2026-12-01_old.json")
        with open(old, "w", encoding="utf-8") as f:
            json.dump([{"title": "旧岗位", "company": "旧公司"}], f, ensure_ascii=False)

        writer = OutputWriter(self.tmp.name, tag="Agent")
        self.assertFalse(writer.has_job_id("eid-new"))

    def test_broken_history_file_is_ignored(self):
        old = os.path.join(self.tmp.name, "jobs_2026-12-01_broken.json")
        with open(old, "w", encoding="utf-8") as f:
            f.write("{not json")

        writer = OutputWriter(self.tmp.name, tag="Agent")
        self.assertFalse(writer.has_job_id("eid-1"))
        self.assertFalse(writer.is_duplicate("后端工程师", "示例公司"))


if __name__ == "__main__":
    unittest.main()
