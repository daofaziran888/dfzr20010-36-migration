# 体育赛事编排调度服务

赛程主管、裁判组和代表队通过调度服务管理比赛项目、场次编排、成绩录入和排名计算，确保每个赛项的赛程不冲突、成绩可溯源。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约。

```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送完成回执。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。

回执协议第二版：投递可声明 `session`（场次），领取可声明 `shift`（班次）与 `session`（按场次领取，租约未到期时其他班次不可抢占），回执可携带 `reference`（通知编号）与 `shift`，服务端按领取记录核对。仅含 `token` 的第一版回执继续可用，新旧客户端在分阶段上线与回滚期间并行：旧 token 只核销原通知，已送达通知的重复回执（含跨版本）返回原回执，不重置状态、不重复登记。`GET /api/dispatch/jobs/{id}/receipt` 查询送达回执（含班次与回执版本），升级与重启后仍可核对。赛程时间线「确认节点」需在动作请求中通过 `receipt` 字段出示该场次的续领判定回执，核实已送达后才登记检录通知已送达；属于其他场次或已失去领取资格的回执不能推进节点。
