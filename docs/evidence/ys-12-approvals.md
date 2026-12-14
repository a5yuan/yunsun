# YS-12 A 切片证据：审批底座与全局暂停

日期：2026-12-14 · 分支 `legion/charlie-r5` · 提交见工单执行记录。

本切片交付迁移 `0005_approvals.sql`、`ApprovalService`（申请 / 决定 / 消费 /
全局暂停 / 审计）、六条路由与 24 条离线测试。GUI 审批页（Echo R3）、真实
邮件发送（保持关闭）与 YS-13 调度不在范围内。

## 1. 隔离环境

```bash
rm -rf D:/tmp/bh-ys12-evidence
mkdir -p D:/tmp/bh-ys12-evidence/data D:/tmp/bh-ys12-evidence/appdata
cd D:/桌面/AI项目/boss-helper-charlie
BOSS_DATA_DIR=D:/tmp/bh-ys12-evidence/data \
BOSS_APPDATA_DIR=D:/tmp/bh-ys12-evidence/appdata \
python -m uvicorn server.app:app --host 127.0.0.1 --port 8792 --log-level warning
```

全部数据为 `example.com` 假邮箱与「张三」假名；未读写真实 `%APPDATA%`，
未调用任何发信代码。Windows 命令行 curl 会把中文参数转成 ANSI，正文通过
UTF-8 载荷文件 + `--data-binary` 发送。

## 2. curl 全流程（真实输出）

```text
$ curl -X POST http://127.0.0.1:8792/api/tasks --data-binary @task1.json
{"ok":true,"task":{"id":"t-demo","rev":0,"state":"running","completed":[],"next":1,"updated_at":1797244924}}
HTTP 200

$ curl -X POST http://127.0.0.1:8792/api/approvals --data-binary @op1.json
{"ok":true,"approval":{"id":"a8778c1cc5aeb495d","task_id":"t-demo","seq":2,"draft_rev":1,
 "digest":"8bb8939152f393933b12b11ff4fe08af3fe20d8dc0dec6a5d167825cc7bfb7e2",
 "status":"pending","expires_at":1797245824,"decided_at":null,"decided_by":null,
 "consumed_at":null,"created_at":1797244924}}
HTTP 200
```

`op1.json` 的正文为「您好，这是我的简历。」，附件
`{"name":"张三-简历.pdf","sha256":"a"*64,"size":1024}`；响应不回传正文。

```text
$ curl 'http://127.0.0.1:8792/api/approvals?task_id=t-demo'
{"ok":true,"approvals":[{"id":"a8778c1cc5aeb495d",...,"status":"pending",...}]}
HTTP 200

# 助手自批：403，状态不变
$ curl -X POST .../api/approvals/a8778c1cc5aeb495d/decide \
  --data-binary @approve1-assistant.json
{"ok":false,"error":"助手不能批准或拒绝审批","code":"FORBIDDEN"}
HTTP 403

# 人工批准
$ curl -X POST .../decide --data-binary @approve1.json
{"ok":true,"approval":{...,"status":"approved","decided_at":1797244926,"decided_by":"manual",...}}
HTTP 200

$ curl http://127.0.0.1:8792/api/control
{"ok":true,"paused":false}
HTTP 200

$ curl -X POST http://127.0.0.1:8792/api/control/pause_all -d '{}'
{"ok":true,"paused":true}
HTTP 200
```

## 3. 暂停跨重启 + 消费恰好一次

暂停后先停掉 uvicorn，再用同一 `BOSS_DATA_DIR` 重启；控制状态来自 SQLite，
不是进程内存：

```text
$ （重启后）curl http://127.0.0.1:8792/api/control
{"ok":true,"paused":true}
HTTP 200
```

暂停中由执行器层调用服务（本切片不暴露 consume 路由）：

```text
consume refused: PAUSED HTTP 409
```

恢复后同一审批只允许消费一次：

```text
$ curl -X POST .../api/control/resume_all -d '{}'
{"ok":true,"paused":false}
HTTP 200

consume ok: consumed consumed_at= 1797244930
consume refused: ALREADY_CONSUMED HTTP 409
```

## 4. 内容变更：旧审批作废、旧 digest 不执行

先申请 `draft_rev=1`（正文「第一版正文」），再以 `draft_rev=2` 申请
（收件人改为 `lisi@example.com`、正文改为「第二版正文」、附件摘要和大小都变）：

```text
$ curl -X POST .../api/approvals --data-binary @op2b.json
{"ok":true,"approval":{"id":"a340a71a6e29645ed","draft_rev":2,
 "digest":"b39131f49a6bf7c95be759a66d97e0cc624ec651aa90b2cdaa525b49506966b0",
 "status":"pending",...}}
HTTP 200

$ curl '.../api/approvals?task_id=t-demo'
{"ok":true,"approvals":[
  {"id":"a340a71a6e29645ed","draft_rev":2,"status":"pending",...},
  {"id":"ae8bb63d3ee3f45b1","draft_rev":1,"status":"invalid",...},
  {"id":"a8778c1cc5aeb495d","draft_rev":1,"status":"consumed",...}]}
HTTP 200

consume refused: NOT_APPROVED HTTP 409      # 旧审批已作废，执行器调用 0 次
consume refused: DIGEST_CHANGED HTTP 409    # 新审批用旧 digest 被拒

$ curl -X POST .../a340a71a6e29645ed/decide --data-binary @approve2.json
{"ok":true,"approval":{"status":"approved",...}}
consume ok: consumed consumed_at= 1797244933
```

## 5. 并发双消费

两个独立 `ApprovalService` 实例、两个线程在 barrier 后同时消费同一条已批
审批（真实时钟、同一个 SQLite 文件）：

```text
concurrent consume results: ['ok', 'refused:ALREADY_CONSUMED']
```

数据库最终 `status='consumed'`，`audit_events` 只有一条
`approval.consumed`，执行器调用数为 1。

## 6. 审计时序可还原且不含原文

```text
1797244924 manual    approval.requested       a8778c1cc5aeb495d pending
1797244926 assistant approval.decide_denied   a8778c1cc5aeb495d forbidden
1797244926 manual    approval.approved        a8778c1cc5aeb495d approved
1797244926 manual    control.pause_all        global            paused
1797244930 manual    control.resume_all       global            running
1797244930 executor  approval.consumed        a8778c1cc5aeb495d consumed
1797244931 manual    approval.requested       ae8bb63d3ee3f45b1 pending
1797244931 system    approval.invalidated     ae8bb63d3ee3f45b1 invalid
1797244931 manual    approval.requested       a340a71a6e29645ed pending
1797244933 manual    approval.approved        a340a71a6e29645ed approved
1797244933 executor  approval.consumed        a340a71a6e29645ed consumed
...

audit contains 'zhangsan@example.com': False
audit contains 'lisi@example.com': False
audit contains '第一版正文': False
audit contains '第二版正文': False
audit contains '张三-简历.pdf': False
```

（上面按时序打印；同一秒内的顺序由自增 `id` 决定，查询用 `ORDER BY at, id`。）

## 7. 离线测试与静态检查

```text
$ BOSS_DATA_DIR=D:/tmp/bh-ys12-ci/data BOSS_APPDATA_DIR=D:/tmp/bh-ys12-ci/appdata \
  python -m pytest tests/test_ys12_approvals.py -q
........................                                                 [100%]
24 passed in 3.79s

$ python -m pytest tests/test_ys12_approvals.py tests/test_ys11_tasks.py \
    tests/test_ys10_goals_api.py tests/test_ys08_workspace_store.py -q
....................................................................     [100%]
68 passed in 9.92s

$ python -m ruff check src/approval_service.py server/app.py \
    tests/test_ys12_approvals.py tests/test_ys11_tasks.py
All checks passed!
```

覆盖：固定字段序 digest、键序无关、收件人/附件字节/正文各自改变 digest、
申请/批准/消费/重复消费、拒绝不执行、助手自批 403、pending 与 approved 两种
过期、草稿修订号冲突、摘要篡改、重复决定、内容变更作废旧审批、全局暂停跨
重启、控制行缺失失败关闭、助手不能解除暂停、并发双消费恰好一次、审计时序
与无原文泄露、API 全流程、旧库（0001–0004）升级到 0005。

## 8. 已知边界

- 本切片不提供 `POST /consume` 路由；执行器必须走服务层条件更新，避免 HTTP
  入口绕过 digest/暂停检查。B 切片接执行器时再定路由。
- `op_json` 存储在本地工作台库（`BOSS_DATA_DIR`），本切片不做字段级加密；
  与 `secrets.dat` 的加密方案不同，后续如需加密另立工单。
- 申请时 `op` 由调用方提交，服务尚未从权威草稿重读并比对；该职责在
  `docs/tickets/YS-12.md` 的后端契约里，但需要草稿服务落地后接入。
