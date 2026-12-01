---
name: incident-grading
version: 2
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
- 历史同分钟基线候选、事故开始、开始回升、完全恢复时间识别；
- A/B/I/C、下跌比例、累计影响、等级和 L0S 公式；
- 缺失、重复、非法值、权限失败和证据完整性检查；
- Excel 生成、回读校验和结构化结果输出。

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
  "policy_version": "2026-11-12"
}
```

共享事故时间可放在 case 顶层；业务线时间或 `baseline_date` 不同时，放在对应 `businesses[]` 对象中覆盖。历史单业务输入 `{ "business": "货运", "impact_metrics": [...] }` 继续兼容。

领域 harness 按以下阶段执行并为每阶段保存产物：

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

任一指标或业务线取数失败时，记录该业务对应错误和大盘链接，继续处理其他互不依赖的指标与业务线。每条 `business_results[]` 独立返回 `status`、指标明细、最高核心指标路径等级、该业务最终等级、证据和不确定性。整体结果提供 `highest_core_grade` 供诊断；只有所有业务线都完成全部适用维度评估后，才将各业务线 `final_grade` 取最高值写入 case 的 `final_grade`。任一业务线仍为 `pending` 或 `blocked` 时，case 最终等级为空，并逐条保留成功、待定或阻断原因。

窗口识别使用事故前 30 分钟正常水平和事故时间前后 10 分钟内的持续下降证据。定级故障时段从首个持续下跌分钟桶到谷底分钟桶，含首尾分钟桶；开始回升另记为谷底后的首个上升分钟，并用后续两分钟确认；完全恢复取达到正常水平 95% 且后续 10 分钟不低于 90% 的首分钟。基线先比较前一天和上周同期；两者均偏离正常水平、彼此差异超过 20%或数据不可用时，扩展比较上两周和上三周，并查询候选日全天总量。无法形成稳定基线时只阻断该业务线。

本地 harness 运行入口为 `harness/scripts/run_incident_grading.py`。入口通过 `dws doc fetch` 读取 Cooper 标准，通过 `mcporter call observe-cn.woater_query_metric_timeseries` 取数，自动沿用映射表完整维度。企业级和网约车核心指标规则已迁移；其他业务按迁移状态判断规则覆盖范围。基线不稳定、适用规则未迁移或其他适用定级维度未评估时必须保留 `pending`，不得把核心指标等级冒充事故最终等级。

Router 的 `incident-grading.entrypoint` 是执行契约。处理定级请求时必须把归一化后的事故对象通过 stdin JSON 传给该命令，读取 stdout JSON 并按退出码处理 `computed` 与 `pending/blocked`；只阅读本 Skill 或政策文件不算执行定级。不得自行设置“维度已完整”标记来绕过 harness。

## Skill 的交互规则

- 输入不完整：只询问当前阶段最小缺口。
- 业务方和用户时间相差超过 10 分钟：展示两者和判定依据，等待用户选择；不得静默覆盖。
- 数据缺失、基线不稳定或政策条款无法核验：明确标记 `待定/待核验`，不以估算值补齐。
- 模型输出必须引用 harness 返回的结构化字段，不得自行重新计算或改写时间端点。
- 定级报告直接输出 CLI 返回的 `report_markdown`，不得跳过或自由改写。该字段由代码固定生成，必须包含政策要求的字段顺序和逐业务结果。按当前已获取信息可计算等级时，首行直接给出最高等级，并在每个业务方字段列出该业务等级；业务完整性状态另用简短说明表达。故障时长只展示分钟数，不展示分钟桶话术。影响指标名链接到本次使用的监控大盘。
- 定级完成后可提示继续进行定责、通报或复盘，但不得把这些能力隐式执行。

## 结构化结果到报告的映射

harness 返回的 `grading_result.schema.json` 是唯一事实来源。报告渲染顺序固定为：最终定级、受影响业务方、影响指标、影响指标量级、故障时段、故障时长、下跌比例及同比日期、累计影响、不可用时长扣除、定级标准、故障数据源、计算依据和不确定性。

“开始恢复”必须使用 harness 返回的候选分钟；谷底分钟和后续确认分钟只能作为计算依据，不能替换开始恢复时间。Excel 必须链接到真实生成且回读通过的文件。

## 不允许的行为

- 不从模型记忆臆造标准阈值、业务映射、指标字段或大盘维度。
- 不把最终等级代替核心指标路径等级计算 L0S。
- 不把确认回升分钟顺延成开始回升分钟。
- 不把已生成草稿、已调用发送接口描述成已发布或已发送。
