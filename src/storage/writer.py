import json
import os
import re
from datetime import datetime


def _job_area(job):
    """从详情 location 取区域；取不到返回空串。

    BOSS 的 locationName 是空格分隔的「深圳 南山区 科技园」；智联 / 老数据用
    「北京·朝阳区」。两种分隔符都认，否则 BOSS 这边区域永远是空、区域去重失效。
    """
    parts = [p for p in re.split(r"[·\s]+", str(job.get("location") or "")) if p]
    return parts[1] if len(parts) >= 2 else ""


class OutputWriter:
    """JSON + Markdown 双格式输出"""

    def __init__(self, output_dir, tag=None):
        os.makedirs(output_dir, exist_ok=True)
        self.output_dir = output_dir
        today = datetime.now().strftime("%Y-%m-%d")
        suffix = f"_{tag}" if tag else ""
        self.json_path = os.path.join(output_dir, f"jobs_{today}{suffix}.json")
        self.md_path = os.path.join(output_dir, f"jobs_{today}{suffix}.md")
        # 被判定为非招聘帖的笔记单独留痕（ADR-0012）：主文件保持纯净，
        # 但排除项要能查 —— 调规则时得看见误杀了什么，否则改不动。
        self.rejected_path = os.path.join(output_dir, f"rejected_{today}{suffix}.json")
        self.all_jobs = self._load_existing()
        # 历史文件（其他日期的 jobs_*.json）只用于查重，不写回：
        # 之前只比对当天文件，昨天采过/投过的岗位今天再搜到会被当新数据写进来。
        self._history = self._load_history()

    def _load_existing(self):
        if os.path.exists(self.json_path):
            try:
                with open(self.json_path, "r", encoding="utf-8") as f:
                    return json.load(f)
            except: pass
        return []

    def _load_history(self):
        """读同目录其他日期的 jobs_*.json（不含当前文件），供跨天查重。

        只读不改；坏文件跳过。缺字段的老记录照常参与（按 title/company 查重）。
        """
        history = []
        try:
            names = sorted(os.listdir(self.output_dir))
        except OSError:
            return history
        current = os.path.abspath(self.json_path)
        for name in names:
            if not (name.startswith("jobs_") and name.endswith(".json")):
                continue
            path = os.path.join(self.output_dir, name)
            if os.path.abspath(path) == current:
                continue
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                continue
            if isinstance(data, list):
                history.extend(x for x in data if isinstance(x, dict))
        return history

    @staticmethod
    def _matches(jobs, title, company, area):
        area = (area or "").strip()
        for x in jobs:
            if x.get('title') != title or x.get('company') != company:
                continue
            other = _job_area(x)
            if area and other and area != other:
                continue
            return True
        return False

    def is_duplicate(self, title, company, area=""):
        """查重：当天文件 + 历史文件。

        同名同公司默认视为重复；若两边都能取到区域且区域不同，则视为
        不同岗位（同一公司在多个城市/区域同时招人）。区域缺失时保持旧口径。
        """
        if self._matches(self.all_jobs, title, company, area):
            return True
        return self._matches(self._history, title, company, area)

    def has_job_id(self, job_id):
        """encryptJobId 精确查重：当天文件 + 历史文件，跨天、跨运行都有效。"""
        if not job_id:
            return False
        if any(x.get("encrypt_job_id") == job_id for x in self.all_jobs):
            return True
        return any(x.get("encrypt_job_id") == job_id for x in self._history)
    
    @staticmethod
    def clean_text(text):
        if not text: return ""
        return "".join(ch for ch in text if ch.isprintable() or ch in "\n\r\t").strip()
    
    def save_job(self, job_data, index):
        for key in ["jd", "company_intro", "title"]:
            if key in job_data:
                job_data[key] = self.clean_text(job_data[key])
        
        job_data["collected_at"] = datetime.now().isoformat()
        self.all_jobs.append(job_data)
        
        with open(self.json_path, "w", encoding="utf-8") as f:
            json.dump(self.all_jobs, f, ensure_ascii=False, indent=2)
        
        self._append_md(job_data, index)
    
    def save_rejected(self, job_data, verdict):
        """记录一条被排除的笔记及其判定理由。

        只追加，不进 ``all_jobs`` —— 主文件（和下游 AI / 复核页）看不见它，
        但排查误杀时能翻出来。
        """
        record = dict(job_data)
        record["reject_reason"] = verdict.get("reason", "")
        record["reject_scores"] = {
            key: verdict.get(key, 0)
            for key in ("hire_score", "intent_score", "struct_score", "seeker_score")
        }
        record["rejected_at"] = datetime.now().isoformat()
        existing = []
        if os.path.exists(self.rejected_path):
            try:
                with open(self.rejected_path, "r", encoding="utf-8") as f:
                    existing = json.load(f)
            except Exception:
                existing = []
        existing.append(record)
        try:
            with open(self.rejected_path, "w", encoding="utf-8") as f:
                json.dump(existing, f, ensure_ascii=False, indent=2)
        except Exception:
            # 排除记录写失败不能阻断采集 —— 它只是排查用的旁证。
            pass

    def _append_md(self, r, index):
        if not os.path.exists(self.md_path):
            with open(self.md_path, "w", encoding="utf-8") as f:
                f.write("# BOSS 直聘岗位分析报告 (V14)\n\n")
                f.write(f"> 整理时间: {datetime.now().strftime('%Y-%m-%d %H:%M')}\n\n")
                f.write("---\n\n")
        
        skills_str = ", ".join(r.get("skills", [])) or "未标注"
        welfare_str = ", ".join(r.get("welfare", [])[:8]) or "未标注"
        job_labels_str = ", ".join(r.get("job_labels", [])) or "未标注"
        labels_str = ", ".join(r.get("company_labels", [])[:5]) or "未标注"
        
        with open(self.md_path, "a", encoding="utf-8") as f:
            f.write(f"## {index}. {r.get('title')} | {r.get('company')} | {r.get('salary')}\n\n")
            f.write("| 项目 | 内容 |\n")
            f.write("|:-----|:-----|\n")
            f.write(f"| 职位 | **{r.get('title')}** |\n")
            f.write(f"| 薪资 | **{r.get('salary')}** |\n")
            addr = r.get('address') or r.get('location', '未提供')
            f.write(f"| 地址 | {addr} |\n")
            f.write(f"| 经验/学历 | {r.get('experience')} / {r.get('degree')} |\n")
            f.write(f"| 公司 | **{r.get('company')}** ({r.get('company_stage')}) {r.get('company_scale')} |\n")
            f.write(f"| 城市 | {r.get('location')} |\n")
            f.write(f"| 行业 | {r.get('industry')} |\n")
            f.write(f"| 技能要求 | `{skills_str}` |\n")
            f.write(f"| 福利标签 | {welfare_str} |\n")
            f.write(f"| 职位标签 | {job_labels_str} |\n")
            f.write(f"| 招聘者 | {r.get('boss_name')} - {r.get('boss_title')} ({r.get('boss_active')}) |\n")
            f.write(f"| 公司标签 | {labels_str} |\n\n")
            f.write("### 职位描述\n\n")
            f.write(f"```text\n{r.get('jd', '未提供')}\n```\n\n")
            if r.get("company_intro"):
                f.write("### 公司简介\n\n")
                f.write(f"> {r.get('company_intro', '')[:300]}\n\n")
            f.write("---\n\n")
