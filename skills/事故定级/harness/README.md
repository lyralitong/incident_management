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
→ SELECT_BASELINE
→ DETECT_FAULT_WINDOW
→ COMPUTE_GRADING
→ COMPUTE_L0S
→ EXPORT_EVIDENCE
→ VALIDATE_RESULT
```

每个状态的输出必须是 JSON 产物，并记录 `policy_version`、数据源、窗口、字段、过滤维度和错误。缺失或不一致的数据按对应指标记录。任一业务取得可核验等级后，顶层状态为 `computed`，退出码为 0，并返回当前已取得等级中的最高者。全部业务按规则跳过时，顶层状态为 `skipped`，退出码为 0。其余无可用等级的情况为 `pending` 或 `blocked`。

## 当前迁移策略

`policies/incident-grading-policy.md` 保存原有完整规则和映射表，作为迁移基线。新代码优先承载通用且高风险的算法；业务标准阈值逐个转换为带版本的机器可读规则后，才从 Markdown 中删除，避免一次迁移造成口径丢失。

`evidence-excel.md` 和 `scripts/export_incident_evidence.py` 属于领域 harness 产物，不再由 Skill 直接决定脚本参数之外的行为。

## 运行定级 workflow

使用 `--report-html /完整路径/报告.html` 导出可在浏览器查看的同源报告，红色粗体由 HTML 样式显示。使用 `--evidence-xlsx /完整路径/证据.xlsx` 导出有可采用窗口的指标及同比分钟数据，包含暂按的窗口。报告链接只引用通过回读的文件。评测入口为 `scripts/run_grading_evaluation.py`，逐条运行 CLI，保存输入、状态、输出和证据。用 `--analysis` 提供按样本编号组织的差异说明，并用 `--output` 指定输出文件名（无扩展名），生成逐条完整定级报告和 JSONL。

Router 登记的实际入口为 `skills/事故定级/harness/scripts/run_incident_grading.py`，工作目录为项目根目录。输入为一个 JSON 对象，经 stdin 或文件传入。支持兼容旧格式的单业务 `business` 字段，也支持多业务 `businesses` 数组。每个数组对象应包含 `business`，可独立设置 `impact_metrics`、时间、基线和责任信息；未单独设置的值继承 case 顶层。示例：

```bash
printf '%s' '{"incident_time":"2026-09-11 17:11","timezone":"Asia/Shanghai","businesses":[{"business":"企业级","impact_metrics":["接驾量"]},{"business":"网约车","impact_metrics":["完单量"]}]}' | python3 skills/事故定级/harness/scripts/run_incident_grading.py
```

输出的 `business_results[]` 按业务分别包含状态、指标、定级因素、已取得等级、标准/大盘证据和不确定性。顶层 `highest_core_grade` 汇总各业务已取得的核心指标路径等级。顶层 `final_grade` 取已取得等级中的最高者；尚有未核验数据时，`final_grade_scope` 记录证据范围，`unresolved_businesses` 列出尚有指标缺口或无等级的业务，`unassessed_dimensions` 记录各业务未评估的维度。计算过程中不合并不同业务的指标值、基线、时长或影响比例。CLI 同时返回并验证 `report_markdown`。报告按总的事故定级、事故的影响、待人工确认内容、计算依据输出。事故影响逐指标使用 `core_grade`，业务标题显示业务方最高等级。未完成的指标保留映射或取数缺口。人工确认仅列实际需要判断的事项并使用红色粗体。每项计算依据保留本次监控大盘及已回读的分钟证据。

业务方 `Fintech` 直接返回 `skipped` 和 `skip_reason`。其影响指标不进入取数、判级、待确认事项或汇总。报告仅在总体定级处记录该业务已跳过。

入口使用 `dws` wrapper 只读拉取 Cooper 定级标准。事故输入由用户提供，故障影响由监控与规则计算。wrapper 优先读取 `DWS_WRAPPER` 环境变量，支持 `~` 展开；未配置时自动探测 `~/.agents/skills/.../dws-unix.sh` 和 `~/.codex/skills/.../dws-unix.sh`。监控通过 `mcporter` 调用 `observe-cn.woater_query_metric_timeseries` 读取业务指标，校验 `order_cnt`、`num`、`y` 数值字段和重复分钟，再把可评估结果传给 `grading_workflow.compute_result`。数据故障、资损故障和监控报警异常直接按 Cooper 标准定级，不调用大盘 MCP。货运等看板维度会从映射表 URL 解析并完整传入。`endTime` 按接口排他语义延后一分钟。

使用 `metric_value_fields` 固定已核实的字段，`metric_baseline_dates` 指定逐指标同比日期，`verified_metric_values` 提交按指标和日期时间核实的监控点。用确认的数值计算，并保存 API 原值。字段与维度已核实时替换对应分钟，整窗结论仍要求同口径且连续的证据。Woater 参数通过 `--args` 传递，`extra_query` 保持 JSON 字符串。

货运发单和完单按对应 Woater 指标查询，报告和证据记录实际数值字段。已有可核验的正向损失且 P1–P4 均未命中时，按用户补充口径取 P5。

适配器先比较事故参考日期前一天、前一周的同分钟曲线。比较窗口最多有 240 个点，使用两侧都有数据的分钟计算归一化误差。首轮没有可用且误差 ≤5% 的曲线时，再加入前两周（T−14 天）和前三周（T−21 天）。候选在报告中带相对日期标签。误差相同时优先上周同一天，再取较近日期。选定后比较参考时间前后 10 分钟，使用故障前同分钟的实际／基线比估计正常波动。候选分钟自身要有超出正常波动的受损证据，再用后续趋势确认。

故障开始取首个明确受损的监控分钟的前一分钟，故障结束取业务开始恢复上涨的转折分钟。短暂反弹后仍未恢复的片段继续比较。若只回落一分钟却比上个转折受损更重，并有后续回升支持，也采用该转折。稳定完全恢复后的波动单独留痕。止损动作、首个更高分钟和完全恢复时间分别记录。故障时长和 A/B/I 按左开右闭窗口计算，排除开始分钟，纳入结束分钟。17:10–17:12 统计 17:11 和 17:12，共 2 分钟。

有监控证据支持采用窗口时先计算；尚需人工判断的窗口标注“暂按”，报告写明采用的时间、证据和候选。后续监控缺分钟时保留已证实的起点，并在数据源中列出缺口。窗口或规则证据不足时，对应字段保持待定。用户可通过业务对象的 `confirmed_fault_recovery` 指定经确认的监控转折分钟。
