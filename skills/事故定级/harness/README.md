# 事故定级领域 Harness

领域 harness 是定级专用的确定性执行层，位于顶层通用 harness 和 `事故定级` Skill 之间：

```text
Router → 事故定级 Skill → 定级领域 harness → Cooper / 监控 / Excel
```

## 责任范围

| 模块 | 负责内容 | 模型是否可替代 |
|---|---|---|
| `policies/` | 业务映射、术语和定级口径版本 | 不能；模型只可抽取待审核条款 |
| `scripts/grading_core.py` | 回升时间、故障点数、L0S 等纯计算 | 不能 |
| `scripts/grading_workflow.py` | 把已归一化证据组装成稳定的定级结果 envelope | 不能 |
| 取数适配器 | URL 参数、时间范围、字段和重试 | 不能 |
| 证据导出 | 对比表、完整明细、计算依据、回读 | 不能 |
| Skill | 询问、澄清、解释、报告叙述 | 可以 |

## 领域状态

```text
NORMALIZE_INPUT
→ RESOLVE_MAPPING
→ FETCH_STANDARD
→ FETCH_TIMESERIES
→ DETECT_FAULT_WINDOW
→ SELECT_BASELINE
→ COMPUTE_GRADING
→ COMPUTE_L0S
→ EXPORT_EVIDENCE
→ VALIDATE_RESULT
```

每个状态的输出必须是 JSON 产物，并记录 `policy_version`、数据源、窗口、字段、过滤维度和错误。缺失或不一致时状态为 `pending`/`blocked`，不让模型越过校验继续生成确定结论。

## 当前迁移策略

`policies/incident-grading-policy.md` 保存原有完整规则和映射表，作为迁移基线。新代码优先承载通用且高风险的算法；业务标准阈值逐个转换为带版本的机器可读规则后，才从 Markdown 中删除，避免一次迁移造成口径丢失。

`evidence-excel.md` 和 `scripts/export_incident_evidence.py` 属于领域 harness 产物，不再由 Skill 直接决定脚本参数之外的行为。

## 运行定级 workflow

Router 登记的实际入口为 `skills/事故定级/harness/scripts/run_incident_grading.py`，工作目录为项目根目录。输入为一个 JSON 对象，经 stdin 或文件传入。支持兼容旧格式的单业务 `business` 字段，也支持多业务 `businesses` 数组。每个数组对象应包含 `business`，可独立设置 `impact_metrics`、时间、基线和责任信息；未单独设置的值继承 case 顶层。示例：

```bash
printf '%s' '{"incident_time":"2026-09-11 17:11","timezone":"Asia/Shanghai","businesses":[{"business":"企业级","impact_metrics":["接驾量"]},{"business":"网约车","impact_metrics":["完单量"]}]}' | python3 skills/事故定级/harness/scripts/run_incident_grading.py
```

输出的 `business_results[]` 按业务分别包含状态、指标、该业务最高核心指标路径等级、标准/大盘证据和不确定性。顶层 `highest_core_grade` 只汇总各业务的核心指标路径等级，用于诊断。顶层 `final_grade` 仅在所有业务都完成各自适用维度评估后，取各业务最终等级中的最高者。计算过程中不合并不同业务的指标值、基线、时长或影响比例。任一业务 pending/blocked 时保留每条业务结果，整体最终等级为空。CLI 同时返回 `report_markdown`，作为用户可读报告，按固定字段顺序渲染并校验。

入口使用 `dws` wrapper 只读拉取 Cooper 标准，通过 `mcporter` 调用 `observe-cn.woater_query_metric_timeseries` 读取指定查询范围及基线，校验 `order_cnt`、`num`、`y` 数值字段和重复分钟，再把可评估结果传给 `grading_workflow.compute_result`。货运等看板维度会从映射表 URL 解析并完整传入。`endTime` 按接口排他语义延后一分钟。

适配器会自动按事故前 30 分钟水平和事故参考时间前后 10 分钟内的持续下跌证据识别开始时间。故障计算窗口截止于谷底分钟桶并含首尾分钟桶，谷底后的开始回升候选、确认桶和完全恢复时间分别留痕，不混入故障窗口。基线先查前一天和上周同期，触发差异条件后查上两周和上三周，对参与比较的日期取全天总量。企业级、网约车核心指标规则已迁移为可执行规则，其他业务仍需逐条迁移。核心功能、体验、资损和适用的舆情/政府侧规则尚未接入完整证据源，因此这两个业务可以得到独立核心指标等级，但完整维度未评估时 case 最终等级仍保持 `pending`。
