/**
 * 设置的分组（ADR-0018）：弹窗和整页共用同一份定义，避免两边标签漂移。
 *
 * `hint` 只给整页左侧分组导航用；弹窗里的横向 tab 只用 `label`。
 *
 * 「数据迁移」（ADR-0024）是唯一一个不靠弹窗也能到的分组：历史记录迁移面板
 * 从复核页搬过来，常驻显示（复核页只在有可迁移旧数据时才出现它）。
 */
export type SettingsTabKey = "model" | "resume" | "prompt" | "email" | "window" | "migration";

export interface SettingsTab {
  key: SettingsTabKey;
  label: string;
  hint: string;
}

export const settingsTabs: SettingsTab[] = [
  { key: "model", label: "AI 模型", hint: "服务商、密钥、连通性" },
  { key: "resume", label: "简历", hint: "简历库与匹配关键词" },
  { key: "prompt", label: "提示词", hint: "评分与开场白模板" },
  { key: "email", label: "邮件", hint: "发件账号与作品附件" },
  { key: "window", label: "窗口", hint: "关窗行为与托盘文案" },
  { key: "migration", label: "数据迁移", hint: "历史记录迁移与回退" },
];
