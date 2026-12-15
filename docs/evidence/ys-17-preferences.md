# YS-17 证据：结构化记忆与偏好

日期：2026-12-15
分支：`legion/delta-r11`（base `feat/yunsun-workspace`）

## 隔离环境

```text
BOSS_DATA_DIR=<临时目录>/data
BOSS_APPDATA_DIR=<临时目录>/appdata
```

只用假目标、假岗位 `j1`、假反馈与可注入时钟 `T0=1797206400`；不调用模型、
向量库、浏览器或任何真实投递。下面的输出由仓库外 `D:/tmp` 的临时脚本在
隔离目录运行，与 `tests/test_ys17_preferences.py` 覆盖同一条路径。

## 迁移与备份恢复演练

先造一个只应用到 0013 的旧库，再让 `WorkspaceStore.prepare()` 升级到 0015：

```text
DRILL_OLD_DB {"state": "ready", "versions": [1, 2, 3, 4, 5, 8, 9, 10, 11, 12, 13]}
DRILL_UPGRADE {"applied": [15], "backup_id": true, "state": "ready"}
DRILL_RESTORE {"state": "restored", "versions": [1, 2, 3, 4, 5, 8, 9, 10, 11, 12, 13]}
DRILL_REPREPARE {"applied": [15], "state": "ready"}
```

升级前自动生成快照；恢复旧快照后再 prepare 能重新应用 0015，说明迁移与
YS-08 的备份/恢复链路兼容。

## 学习开关与衰减

```text
DEFAULT_LEARNING {"enabled_at": null, "learning": false}
OFF_RECORD {"code": "LEARNING_DISABLED", "status": 409}
ENABLE {"enabled_at": 1797206400, "learning": true}
INFERRED {"confidence": 0.8, "id": "pref-cacd...", "kind": "inferred",
          "observed_at": 1797206400,
          "source": {"available": true, "feedback_id": "f1", "job_id": "j1"},
          "value": "混合办公", "weight": 0.8}
DECAY_30D {"usable": true, "weight": 0.4}
```

`0.8 × 0.5^(30天/30天) = 0.4`，与工单验收一致。继续推进到 91 天后
`weight < 0.1`，条目仍可查看，但 `usable=false` 且 `blocked_by` 含
`LOW_WEIGHT`。

## 修订冲突、确认、撤销与删除

```text
CONFIRMED {"kind": "confirmed", "revision": 2, "value": "混合办公"}
CONFLICT {"code": "CONFLICT", "current_revision": 2, "status": 409}
REVERT {"kind": "inferred", "observed_at": 1797206400, "revision": 3,
        "value": "混合办公"}
DELETE {"deleted": true, "mode": "soft", "revision": 4}
AFTER_DELETE []
DELETE_HISTORY_ROWS 4
```

- 修订号过期返回 `409 CONFLICT`，带 `current_revision`，旧输入不落库。
- 撤销复制上一版为新修订，并保留上一版的 `observed_at`；首版撤销则移除
  全部修订。
- 显式删除是 tombstone 软删：`list` 为空，但四个修订仍在库中供核对；
  重启后仍为空，原复核记录不受影响。

## 关闭学习与迟到反馈

```text
LATE_OFF {"code": "LEARNING_DISABLED"}
LATE_REPLAY {"code": "LEARNING_DISABLED", "enabled_at": 1799798410,
             "observed_at": 1799798405}
```

关闭学习后新的反馈直接拒绝；重新开启后，观察时间早于 `enabled_at` 的反馈
也拒绝，不会回放关闭期间的行为。已确认项在关闭学习后仍保留且可用。

## 硬条件与跨目标

```text
HARD_CONDITION {"code": "HARD_CONDITION", "key": "city", "status": 409}
CROSS_GOAL {"a": [{"feedback": "f-a", "value": "互联网"}],
            "b": [{"feedback": "f-b", "value": "制造业"}]}
```

- 目标当前硬条件 `city` 不能通过偏好写入；白名单外的键同样拒绝。
- 同一岗位 `j1` 在两个目标下各写各的反馈，`list` 只返回本目标条目；
  确认目标 A 的偏好不会改变目标 B 的推测。

## 无全文扩展与重启

```text
NO_FTS {"indexes": ["pref_lookup", "sqlite_autoindex_preference_history_1"],
        "migrations": [1, 2, 3, 4, 5, 8, 9, 10, 11, 12, 13, 15],
        "virtual_tables": []}
RESTART {"goal_a": [{"id": "pref-8644...", "kind": "inferred", "revision": 1}],
         "learning": {"enabled_at": 1799798410, "learning": true}}
```

当前修订查询只走普通索引 `pref_lookup`，没有 FTS/向量虚拟表；新实例重启后
仍能读回当前修订和学习开关。

## 自动化回归

```text
python scripts/run_tests.py tests.test_ys17_preferences -v
... 15 tests ... OK
```

覆盖：迁移/索引/无 FTS、默认关闭、30 天衰减与低权重、幂等、修订冲突、
确认/纠正/撤销/软删、首版撤销、重启、关闭学习与迟到反馈、硬条件拒绝、
跨目标隔离、来源岗位移除，以及五个 HTTP 路由的 200/400/404/409 分支。
