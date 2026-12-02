---
name: incident-grading
version: 5
kind: skill
harness: ./harness
policy: ./harness/policies/incident-grading-policy.md
description: 通过定级 harness 完成事故指标取数、故障窗口识别、基线比较、等级计算、L0S 判断和证据 Excel 交付；Skill 只负责用户交互、歧义澄清和结果解释。
---

# 事故定级 Skill

## 职责边界

本 Skill 是 Router 调用定级 workflow 的交互层，不自行实现定级算法。所有确定性逻辑必须通过 `harness/` 执行：

- 业务方、指标、时间和时区归一化；
- 大盘映射、完整维度参数解析和监控取数；
- 历史同分钟基线选择、事故开始、谷底恢复时间、再次下跌和完全恢复时间识别；
- A/B/I/C、下跌比例、累计影响、等级和 L0S 公式；
- 缺失、重复、非法值、权限失败和证据完整性检查；
- Excel 生成、回读校验和结构化结果输出。

数据故障、资损故障和监控报警异常按对应定级标准直接判定，不查询业务大盘曲线。只有业务核心指标影响才执行监控取数、故障窗口和基线计算。资损使用对应受影响业务的条款及实际金额、币种，不同业务的金额阈值不得混用。监控误报按标准固定为 P7，监控漏报沿用被漏报业务等级。

政策原文和现行口径保存在 `harness/policies/incident-grading-policy.md`。政策升级必须产生新的 `policy_version`，不能只编辑本文件中的提示语。

## 启动输入

用户只需要提供：

1. 一个或多个受影响业务方；
2. 带日期和分钟的事故发生参考时间；
3. 可选的各业务方影响指标。

业务方或指标无法唯一匹配时，列出候选并等待选择。用户不知道影响指标时，展示候选后让 harness 计算全部可自动取数指标，不能要求用户手工填写监控数值、基线、故障时长或恢复时间。

多业务事故必须按业务方拆成独立输入对象。每个对象各自解析指标映射、定级标准、看板维度、故障窗口、基线、指标量级、等级和证据；某业务的统计值、基线、时长、阈值及证据不能并入其他业务。单个业务内有多个影响指标时也要逐指标计算，再按该业务标准得出该业务等级。Case 最终等级只能取所有已完成业务线最终等级中最高者，不得把多个业务的指标值或影响比例混合计算。

## 调用协议

Router 创建 `run_manifest` 后调用领域 harness，输入至少包含：

```json
{
  "run_id": "run-...",
  "incident_time": "2026-10-12 14:41",
  "timezone": "Asia/Shanghai",
  "businesses": [
    {
      "business": "企业级",
      "impact_metrics": ["接驾量"]
    },
    {
      "business": "网约车",
      "impact_metrics": ["完单量"]
    }
  ],
  "execution_date": "2026-11-13",
  "policy_version": "2026-12-02.3"
}
```

共享事故时间可放在 case 顶层；业务线时间或 `baseline_date` 不同时，放在对应 `businesses[]` 对象中覆盖。历史单业务输入 `{ "business": "货运", "impact_metrics": [...] }` 继续兼容。

领域 harness 按以下阶段执行并为每阶段保存产物：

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

任一指标或业务线取数失败时，记录该业务对应错误和大盘链接，继续处理其他互不依赖的指标与业务线。每条 `business_results[]` 独立返回 `status`、指标明细、定级因素、该业务等级、证据和不确定性。各业务已取得的等级都参与 case 最高等级计算，包括业务仍有其他维度待核验但核心指标已有等级的情况。部分业务待定时，仍输出已有等级中的最高者，并标注“按当前已获取信息”；待定业务单独显示待定原因。没有任何业务取得等级时，case 等级才为待定。各业务证据和影响始终独立。

每个指标先比较事故参考日期的前一天和前一周。使用早于起点搜索区间的 4 小时同分钟曲线，计算归一化绝对误差。首轮有数据完整且误差不超过 5% 的候选时，从两天中选最贴合的一天。首轮没有符合条件的候选时，再加入前两周和前三周，从所有数据完整的候选中选误差最小的一天。误差相同时优先使用用户偏好的候选日期，其次取较近日期。显式传入 `baseline_date_mode: "fixed"` 时使用用户指定的历史日期。报告记录选择阶段和各候选误差或缺口。

选定基线后，先用用户给出的参考分钟作为比较点，向后 10 分钟逐分钟寻找实际值和实际值相对同期基线的比值都开始下降、且后续总体走低的首分钟。允许中间短暂回升，以候选点后的整体走势确认，取消起点判定中的固定 90% 低位门槛。向后未找到起点时，检查参考分钟本身及前 10 分钟。沿总体下降趋势取实际最低点，由后续整体回升确认故障恢复时间。故障时长和 A/B/I 都包含起点和谷底，整体回升起点和完全恢复分别留痕。

整体回升后再次出现总体下降、且相对同期基线的表现变差时，列出回升、二次下跌及候选谷底的时间和数值，请用户核实是否由故障尚未恢复引起，以及采用哪个谷底。归因未确认时，该指标的恢复时间、时长、影响量和等级保持待定。确认后在对应业务对象中传入 `confirmed_fault_recovery: {"<大盘指标 ID>":"<确认的谷底时间>"}` 复算。

本地 harness 运行入口为 `harness/scripts/run_incident_grading.py`。入口通过 `dws doc fetch` 读取 Cooper 标准，通过 `mcporter call observe-cn.woater_query_metric_timeseries` 取数，自动沿用映射表完整维度。数据、资损和监控报警异常直接读取相应定级标准，执行时不调用监控 MCP。直接定级对象需要提供 `incident_category` 和 `direct_assessment`；数据/资损评估包含 `grade`、`standard_clause`、`reason`、`evidence`，资损另需 `loss_amount`、`currency`。监控异常使用 `monitoring_alert_outcome`，取值为 `false_positive` 或 `missed_alert`；漏报另提供 `inherited_business_grade`。没有标准正文、具体条款或事实证据时，该业务待定。其他业务按迁移状态判断规则覆盖范围；不得把未评估的适用维度伪装成已完成。

直接定级对象示例：

```json
{
  "business": "企业级",
  "incident_category": "financial_loss",
  "loss_amount": 12500,
  "currency": "CNY",
  "direct_assessment": {
    "grade": "P2",
    "standard_clause": "从 Cooper 原文摘录或准确概述的金额区间条款",
    "reason": "说明金额为何命中该等级",
    "evidence": ["经核实的资损事实和来源"]
  }
}
```

Router 的 `incident-grading.entrypoint` 是执行契约。处理定级请求时必须把归一化后的事故对象通过 stdin JSON 传给该命令，读取 stdout JSON 并按退出码处理 `computed` 与 `pending/blocked`；只阅读本 Skill 或政策文件不算执行定级。不得自行设置“维度已完整”标记来绕过 harness。

## Skill 的交互规则

- 输入不完整：只询问当前阶段最小缺口。
- 业务方和用户时间相差超过 10 分钟：展示两者和判定依据，等待用户选择；不得静默覆盖。
- 数据缺失、基线不稳定或政策条款无法核验：明确标记 `待定/待核验`，不以估算值补齐。
- 模型输出必须引用 harness 返回的结构化字段，不得自行重新计算或改写时间端点。
- 定级报告直接输出 CLI 返回的 `report_markdown`，不得跳过或自由改写。该字段由代码固定生成，必须包含政策要求的字段顺序和逐业务结果。按当前已获取信息可计算等级时，首行直接给出最高等级，并在每个业务方字段列出该业务等级；业务完整性状态另用简短说明表达。故障时长只展示分钟数，不展示分钟桶话术。影响指标名链接到本次使用的监控大盘。
- 批量评测逐条输出完整 `report_markdown`，将预期、实际、阶段状态和差异原因追加在该条报告之后。评测等级与预期理由不作为定级输入。运行时使用 `--evidence-xlsx` 导出可核实的曲线窗口，无法导出时在对应字段说明缺口。
- 定级完成后可提示继续进行定责、通报或复盘，但不得把这些能力隐式执行。

## 结构化结果到报告的映射

harness 返回的 `grading_result.schema.json` 是唯一事实来源。报告渲染顺序固定为：最终定级、受影响业务方、影响指标、影响指标量级、故障时段、故障时长、下跌比例及同比日期、累计影响、不可用时长扣除、定级标准、故障数据源、计算依据和不确定性。

故障恢复使用 `fault_window.recovery_time`（谷底）。整体回升起点使用 `fault_window.recovery_start`，完全恢复使用 `fault_window.full_recovery`。若 `recovery.status` 为 `needs_attribution`，用 `recovery.phases` 展示候选与再次下跌证据。Excel 使用已确认的故障恢复时间作为统计终点，并链接到实际生成且回读通过的文件。

## 不允许的行为

- 不从模型记忆臆造标准阈值、业务映射、指标字段或大盘维度。
- 不把最终等级代替核心指标路径等级计算 L0S。
- 不把确认回升分钟顺延成开始回升分钟。
- 不把已生成草稿、已调用发送接口描述成已发布或已发送。
