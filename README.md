# 物流承运商招标调度服务

货主发布运输需求，承运商参与竞标报价，系统根据报价时效和运力评分自动匹配中标方并生成调度指令，衔接电子运单和签收对账。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约。

```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送完成回执。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。

## 部分货损签收与异议流转

交接完成但部分货件货损待处置时，收货确认与异常结案分开办理：

- `receipt`：登记 `交付件数`、`签收件数`、`待定件号`，收货状态为 `已签收` / `部分签收`。普通 `异常备注` 只作说明，不能把待定件自动结案；司机可通过 `补交交接凭证` 补登交接单。
- `incident`：货损事件按件登记 `件数`、`破损件号`、`照片`、`封签号`，并关联 `临时隔离凭证`；`登记货损` 后按件生成证物。
- `evidence`：质检员按件保留证物，同一件货在同一场事件下只有一份可赔证物；`隔离入库` 需临时隔离凭证并服从签收更正门禁。
- `receipt_correction`：收货方签收更正，办理中保留 `原签收编号`，确认后按件回写原签收。
- `dispute`：货主发起异议处置，`提起异议 → 受理异议 → 登记隔离 → 申请结案 → 收货方确认结案 / 确认结案`。签收更正未确认前不得隔离或结案；结案只能由收货方确认或授权的异常处理人办理，并按件把核处结果写回原签收。

示例：`POST /api/intake/dispute` 传 `关联签收单` 与 `涉及件号`，再 `POST /api/dispute/{id}/actions` 执行 `受理异议`、`登记隔离`、`收货方确认结案`。动作参数放在 `values` 中，例如 `{"确认人": "刘建", "按件核处结果": {"3": "退回换货", "4": "折价收货"}}`。
