import { ref, watch } from "vue";
import { api } from "@/api";
import { useEngine } from "@/stores/engine";

/**
 * 「已登录，继续」的全部交互：ActionDialog 和岗位页的登录提示条共用这一份。
 *
 * 两条硬约束（YS-04）：
 * - 回执 ≠ 登录成功。发 ack 只代表「我确认过了」，所以发之前和发之后各问一次状态。
 * - 仍然在等登录时**保留提示**，不改口说「已登录」，也不索要密码、不另起任务。
 */
export type LoginOutcome = "waiting" | "cleared" | "unconfirmed" | "stale";

export function useLoginContinue() {
  const engine = useEngine();
  const checking = ref(false);
  const hint = ref("");
  // 待办换了就清掉上一次的提示，避免旧文案留在新场景里
  watch(() => engine.pendingAction, () => { hint.value = ""; });

  async function continueLogin(): Promise<LoginOutcome> {
    const task = engine.activeTask;
    const action = task?.pendingAction;
    if (!task || action?.kind !== "login" || checking.value) return "stale";
    // 任务、待办、页面都得还是原来那个：中途被切走就当没点
    const current = () =>
      engine.activeTask === task && task.pendingAction === action &&
      task.running && !task.stopping && !["done", "error", "stopped"].includes(task.state);
    if (!current()) return "stale";

    checking.value = true;
    hint.value = "正在核对任务状态…";
    try {
      for (const afterAck of [false, true]) {
        const status = await api.getStatus(task.taskId);
        if (!current()) return "stale";
        if (status.task_id && status.task_id !== task.taskId) throw new Error("任务不匹配");
        if (["done", "stopped", "error", "idle"].includes(status.state)) {
          task.pendingAction = null;
          task.running = false;
          return "cleared";
        }
        if (status.pending_action?.kind !== "login") {
          if (status.pending_action) throw new Error("待办已变更");
          task.pendingAction = null;
          if (status.state === "running") task.state = "running";
          return "cleared";
        }
        if (afterAck) {
          hint.value = "任务仍在等待。请在浏览器确认登录后再继续。";
          return "waiting";
        }
        if (!status.running || !(await api.ack("", task.taskId)).ok) throw new Error("未确认");
        if (!current()) return "stale";
      }
    } catch {
      if (current()) hint.value = "未能确认任务状态，条件仍在。请重试。";
      return "unconfirmed";
    } finally {
      checking.value = false;
    }
    return "unconfirmed";
  }

  return { checking, hint, continueLogin };
}
