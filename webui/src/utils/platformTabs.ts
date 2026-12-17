/**
 * 平台标签栏的纯逻辑：打开集合 + 五态判定 + 任务提示汇总。
 *
 * 组件只负责画，判定全部放这里 —— 这样 `node --test` 能直接测，
 * 不用起浏览器。这个文件不 import 任何项目内模块，也不依赖 Vue。
 */

/** 最多同时打开几格（现在的平台数就是 3）。 */
export const MAX_TABS = 3;

/**
 * 标签状态点的五态。
 *
 * pending（待确认）是 ADR-0022 加的：need_action 把任务停在 waiting，
 * 这时用橙色呼吸点，和「运行中」的蓝色区分开。
 */
export type TabVisual = "running" | "done" | "error" | "pending" | "idle";

/** 任务失败发生在哪一段；后端给了就用，没给就是 null。 */
export type FailedStage = "collect" | "screen" | "fill" | null;

/** 判定只需要任务里这几个字段，用结构化类型，方便测试直接造对象。 */
export interface TabTaskLike {
  state: string;
  running?: boolean;
  progress?: { done: number; total: number };
  errorMsg?: string;
  failedStage?: FailedStage;
}

/**
 * 把 localStorage 里读出来的任意值收敛成合法的打开集合。
 *
 * - 只保留当前后端确实存在的平台，去掉重复项
 * - 最多 max 格
 * - 空集合回退成一格：fallback（上次用的平台），它不可用就取第一个平台
 */
export function normalizeOpenPlatforms(
  raw: unknown,
  available: string[],
  fallback: string,
  max = MAX_TABS,
): string[] {
  const out: string[] = [];
  if (Array.isArray(raw)) {
    for (const item of raw) {
      if (typeof item !== "string") continue;
      if (!available.includes(item) || out.includes(item)) continue;
      out.push(item);
      if (out.length >= max) break;
    }
  }
  if (!out.length) {
    const first = available.includes(fallback) ? fallback : available[0] ?? "";
    if (first) out.push(first);
  }
  return out;
}

/** 加一格；已打开 / 已满 / 平台无效时原样返回（引用不变，便于判等）。 */
export function addOpenPlatform(
  open: string[],
  platform: string,
  max = MAX_TABS,
): string[] {
  if (!platform || open.includes(platform) || open.length >= max) return open;
  return [...open, platform];
}

/**
 * 关一格。**至少保留一格** —— 标签栏是平台的唯一容器，关空就没有视图可见了。
 * 只剩一格时原样返回（引用不变），调用方据此判断「没关成」。
 */
export function removeOpenPlatform(open: string[], platform: string): string[] {
  if (open.length <= 1 || !open.includes(platform)) return open;
  return open.filter((p) => p !== platform);
}

/**
 * 任务状态 → 五态。
 *
 * paused 也算「运行中」的格子：任务还活着，只是被用户暂停了。
 * waiting 是「待确认」（need_action 停住等用户），单独一态（ADR-0022）。
 */
export function tabVisual(task: TabTaskLike | null | undefined): TabVisual {
  if (!task) return "idle";
  switch (task.state) {
    case "running":
    case "paused":
      return "running";
    case "waiting":
      return "pending";
    case "done":
      return "done";
    case "error":
      return "error";
    default:
      return "idle";
  }
}

/** 失败段 → 标签上给人看的原因。 */
export function failedStageLabel(stage: FailedStage | undefined): string {
  switch (stage) {
    case "collect":
      return "采集失败";
    case "screen":
      return "筛选失败";
    case "fill":
      return "填充失败";
    default:
      return "异常";
  }
}

/** 后端字段可能是 snake 也可能是 camel，统一收窄成 FailedStage。 */
export function normalizeFailedStage(value: unknown): FailedStage {
  return value === "collect" || value === "screen" || value === "fill"
    ? value
    : null;
}

function truncate(text: string, max: number): string {
  return text.length > max ? `${text.slice(0, max)}…` : text;
}

/**
 * 标签上的进度文字：
 * 运行中 `32/50`、已完成「已完成」、待确认「待确认」、异常写原因、空闲「空闲」。
 *
 * 完成时不再显示 `20/20`（ADR-0022）：数字和跑到一半没区别，用户看不出是结束了。
 */
export function tabProgressText(task: TabTaskLike | null | undefined): string {
  if (!task) return "空闲";
  const visual = tabVisual(task);
  if (visual === "error") {
    if (task.failedStage) return failedStageLabel(task.failedStage);
    const msg = (task.errorMsg || "").trim();
    return msg ? truncate(msg, 12) : "异常";
  }
  if (visual === "done") return "已完成";
  if (visual === "pending") return "待确认";
  const done = task.progress?.done ?? 0;
  const total = task.progress?.total ?? 0;
  if (visual === "running") {
    if (total > 0) return `${done}/${total}`;
    return "运行中";
  }
  return "空闲";
}

// ── 任务提示（nav hint，ADR-0022）──────────────────────────────────────

/** 导航项 / 平台标签上的未读提示种类。 */
export type NavHintKind = "done" | "error" | "pending";

/** 提示种类 → 给人看的词。 */
export function navHintKindLabel(kind: NavHintKind): string {
  switch (kind) {
    case "done":
      return "已完成";
    case "error":
      return "异常";
    case "pending":
      return "待确认";
  }
}

/** 混着多种提示时的优先级：异常 > 待确认 > 完成。 */
const HINT_PRIORITY: Record<NavHintKind, number> = {
  error: 3,
  pending: 2,
  done: 1,
};

/** 新的提示要不要盖掉旧的：异常不会被完成盖掉，其余用新的。 */
export function shouldReplaceHint(
  old: NavHintKind | undefined,
  next: NavHintKind,
): boolean {
  if (!old) return true;
  if (old === "error" && next !== "error") return false;
  return true;
}

export interface NavHintSummary {
  kind: NavHintKind;
  /** 导航项上的文字：`BOSS 已完成` / `2 个已完成` / `2 个待处理` */
  text: string;
  /** 待提示的平台数（窄栏角标用） */
  count: number;
}

/**
 * 把 `{平台: 提示}` 汇总成导航项上的一条提示；没有提示返回 null。
 *
 * labels 是平台显示名（`BOSS` / `小红书`），由调用方从 engine 取。
 */
export function summarizeNavHints(
  hints: Record<string, NavHintKind | undefined>,
  labels: Record<string, string>,
): NavHintSummary | null {
  const entries = Object.entries(hints).filter(
    (kv): kv is [string, NavHintKind] => !!kv[1],
  );
  if (!entries.length) return null;

  const kinds = entries.map(([, kind]) => kind);
  const top = kinds.reduce((a, b) =>
    HINT_PRIORITY[b] > HINT_PRIORITY[a] ? b : a,
  );

  if (entries.length === 1) {
    const [platform, kind] = entries[0];
    const label = labels[platform] || platform;
    return { kind, text: `${label} ${navHintKindLabel(kind)}`, count: 1 };
  }

  const allSame = kinds.every((k) => k === kinds[0]);
  return {
    kind: top,
    text: allSame
      ? `${entries.length} 个${navHintKindLabel(kinds[0])}`
      : `${entries.length} 个待处理`,
    count: entries.length,
  };
}