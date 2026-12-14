/**
 * 岗位页三态判定（YS-04）：**读失败** 和 **真的没有岗位** 是两件完全不同的事。
 *
 * 历史上它们混在同一句「暂无岗位」里，用户看到空表格会以为采集做完了。
 * 这里把「哪一步停了 + 哪些内容还在 + 下一步点哪里」收敛成一份纯函数，
 * 组件只负责渲染，不许自己再拼文案 —— 文案重复的地方就是两种状态串味的地方。
 *
 * 优先级：登录等待 > 读取中 > 读取失败 > 各空态。登录等待排最前，
 * 因为任务正在等人在浏览器里动手，比列表新旧更紧急。
 */

/** 三态 + 两个中间态 + 三种「空」；互斥，同一时刻只有一个。 */
export type JobsReadKind =
  | "login"
  | "loading"
  | "offline"
  | "failed"
  | "no-collection"
  | "file-empty"
  | "filtered-out"
  | "ready";

/** 下一步动作的语义键。真正的 handler 留在组件里（它才知道怎么清筛选、怎么跳页）。 */
export type JobsReadActionKey = "login" | "retry" | "clear-filters" | "collect";

export interface JobsReadState {
  kind: JobsReadKind;
  /** 「哪一步停了」——一句话，带结论 */
  title: string;
  /** 「为什么 + 哪些内容还在」 */
  detail: string;
  /** 下一步。null = 这一步没有可点的动作（例如正在读取） */
  action: { key: JobsReadActionKey; label: string } | null;
  /** role：失败/等待用 alert，其余用 status（读屏能听出严重程度） */
  role: "alert" | "status";
  /** 严重程度，交给横幅壳决定颜色 */
  level: "info" | "warning" | "important";
}

export interface JobsReadInput {
  /** engine.resultRead?.phase；还没发起过读取时是 undefined */
  phase?: "loading" | "ready" | "failed" | "offline";
  /** 当前任务是否卡在「等登录」 */
  loginWaiting?: boolean;
  /**
   * 全局 ActionDialog 是否正开着。弹窗是**唯一**动手的地方：它开着时，
   * 岗位页提示条只解释现状，不再摆第二个同名按钮（R1 双层重复）。
   */
  dialogOpen?: boolean;
  /** 已读到的岗位条数（不是筛选后的） */
  jobCount: number;
  /** 通过筛选的条数 */
  filteredCount: number;
  /** 当前是否有关键词/薪资/chip 在起作用 */
  hasActiveFilter: boolean;
  /** 读到了文件（currentFile 或 resultFiles 非空） */
  hasFile: boolean;
}

/** 纯函数：输入页面已有状态，输出该显示哪一种提示。 */
export function deriveJobsReadState(i: JobsReadInput): JobsReadState {
  if (i.loginWaiting) {
    // 弹窗已经开着：页面这条只说明「哪一步停了、哪些内容还在」，
    // 按钮只留弹窗那一份。两处同名按钮并存 = 用户不知道点哪个，
    // 还会以为点了一次要再点一次（R1 遗留）。
    return {
      kind: "login",
      title: "当前平台还没登录，采集正在等待",
      detail: i.dialogOpen
        ? "条件已经在这里，不用重新填写。登录窗口开着时，在提示弹窗里点「已登录，继续」即可；点完仍会在浏览器里等登录。"
        : "请切到浏览器窗口完成登录，然后点「已登录，继续」。条件已经在这里，不用重新填写。",
      action: i.dialogOpen ? null : { key: "login", label: "已登录，继续" },
      role: "alert",
      level: "warning",
    };
  }

  if (i.phase === "loading") {
    return {
      kind: "loading",
      title: "正在读取岗位",
      detail: i.jobCount ? "下面显示的还是上次结果，读完会替换。" : "读完会显示这个平台最新一批岗位。",
      action: null,
      role: "status",
      level: "info",
    };
  }

  if (i.phase === "offline") {
    return {
      kind: "offline",
      title: "连接中断，本次未能刷新",
      detail:
        "没能连上本地服务，这不是「没有岗位」。检查网络后重试即可，筛选项、关键词和选中的文件都不会变。",
      action: { key: "retry", label: "重新读取" },
      role: "alert",
      level: "important",
    };
  }

  if (i.phase === "failed") {
    return {
      kind: "failed",
      title: "读取失败",
      detail:
        "本地服务返回的结果读不出来，本次未能刷新，不能当成「没有岗位」。重试一次同样的读取即可，筛选项、关键词和选中的文件都不会变。",
      action: { key: "retry", label: "重新读取" },
      role: "alert",
      level: "important",
    };
  }

  // 以下都是「读取成功」。空列表要分清是「还没采」还是「筛没了」。
  if (!i.jobCount) {
    if (!i.hasFile) {
      return {
        kind: "no-collection",
        title: "这个平台还没有岗位",
        detail:
          "这次读取是成功的，只是这个平台还没有任何采集记录。去操作面板选好条件开始采集，采到的岗位会出现在这里。",
        action: { key: "collect", label: "去找岗位" },
        role: "status",
        level: "info",
      };
    }
    return {
      kind: "file-empty",
      title: "当前这个文件里没有岗位",
      detail:
        "文件读到了，但里面 0 条记录。可以换一个结果文件，或重新采集一批；筛选项和关键词都不用重填。",
      action: { key: "retry", label: "重新读取" },
      role: "status",
      level: "warning",
    };
  }

  if (!i.filteredCount && i.hasActiveFilter) {
    return {
      kind: "filtered-out",
      title: "当前筛选条件下没有匹配的岗位",
      detail: `读到了 ${i.jobCount} 条岗位，只是全被筛选条件挡住了。关键词和筛选项都还在，清掉就能看到。`,
      action: { key: "clear-filters", label: "清除筛选" },
      role: "status",
      level: "info",
    };
  }

  if (!i.filteredCount) {
    // 有岗位但筛选后为空、又没设筛选：数据本身字段全都缺失，属于异常文件
    return {
      kind: "file-empty",
      title: "当前这个文件里没有岗位",
      detail: "岗位记录读到了，但没有可显示的行。换一个结果文件试试。",
      action: { key: "retry", label: "重新读取" },
      role: "status",
      level: "warning",
    };
  }

  return {
    kind: "ready",
    title: "",
    detail: "",
    action: null,
    role: "status",
    level: "info",
  };
}

/** 还没读过（首帧）也算读取中：别让「暂无岗位」在请求发出前闪一下。 */
export function isBusyKind(kind: JobsReadKind): boolean {
  return kind === "loading";
}
