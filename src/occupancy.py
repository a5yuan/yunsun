"""平台占用登记表：同一平台同一时刻只放行一个占用浏览器的任务。

采集、独立填充、单次页面操作（定位 / 填招呼语）和邮件批量发送共用这一张
登记表。键是平台名，值是 ``{platform, task_id, kind}``；跨平台互不阻塞。

只做内存登记，不落盘：占用随进程结束消失。释放必须按持有者 ID，旧任务
迟到的清理不能删掉新任务的登记。

用法::

    from src.occupancy import Occupancy

    occupancy = Occupancy()
    conflict = occupancy.acquire("boss", task_id, "collect")
    if conflict:
        ...  # 本平台已有任务
    try:
        run()
    finally:
        occupancy.release("boss", task_id)
"""
import threading

from src.config import DEFAULT_PLATFORM


def _key(platform: str | None) -> str:
    return str(platform or "").strip() or DEFAULT_PLATFORM


class Occupancy:
    """进程内平台占用登记表，线程安全。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._holders: dict[str, dict] = {}

    def acquire(self, platform: str | None, task_id: str, kind: str) -> dict | None:
        """尝试占用平台。

        成功返回 ``None``，冲突返回当前持有者副本 ``{platform, task_id, kind}``。
        检查与写入在同一把短锁内完成，两个并发请求只有一个能成功。
        """
        key = _key(platform)
        with self._lock:
            current = self._holders.get(key)
            if current is not None:
                return dict(current)
            self._holders[key] = {"platform": key, "task_id": task_id, "kind": kind}
            return None

    def rebind(self, platform: str | None, old_task_id: str, new_task_id: str) -> bool:
        """把占用的持有者 ID 从临时令牌换成真实 task_id。

        采集入口先登记再调 ``Session.start``，而 task_id 由后者生成；
        换绑后释放与清理都按最终 task_id 进行。持有者已被换掉时返回 False。
        """
        key = _key(platform)
        with self._lock:
            current = self._holders.get(key)
            if current is None or current["task_id"] != old_task_id:
                return False
            current["task_id"] = new_task_id
            return True

    def release(self, platform: str | None, task_id: str) -> bool:
        """按持有者 ID 释放。不是当前持有者时什么都不做，返回 False。"""
        key = _key(platform)
        with self._lock:
            current = self._holders.get(key)
            if current is None or current["task_id"] != task_id:
                return False
            del self._holders[key]
            return True

    def holder(self, platform: str | None) -> dict | None:
        """当前持有者副本；空闲返回 None。"""
        key = _key(platform)
        with self._lock:
            current = self._holders.get(key)
            return dict(current) if current is not None else None

    def clear(self) -> None:
        """清空登记表。只给测试与进程收尾用。"""
        with self._lock:
            self._holders.clear()
