# 故障数据源 Excel

定级完成时生成真实 `.xlsx`，并在报告“故障数据源”字段中提供可点击文件链接。此文件是监控自动取数的证据交付，不要求用户提供 Excel。

## 数据范围和对齐

- 对每个指标，取故障开始前 10 分钟至定级终点后 10 分钟，证据展示含首尾分钟。例：14:48 为接上持续回升的转折点，证据取到 14:58。计算依据另存首个更高分钟、原始止损时间及起止状态。
- 时间统一转换为 Asia/Shanghai。输入故障端点若有秒，取其所在分钟作为对应分钟桶；端点的原始精度保存在“计算依据”。监控记录的 `__time` 必须在整分钟；不能靠改写时间戳把非分钟数据伪装成分钟数据。
- 同比日期对应事故参考日期。传入 harness 返回的 `baseline.reference_date` 作为 `reference_date`，用于按天平移同比窗口，保留时分和跨日关系。
- 两端都包含，每行一分钟。监控接口若用左闭右开窗口，请求终点在所需最后一分钟之后再加 1 分钟，导出时裁剪。
- 故障开始边界和前后缓冲范围只供核对。A/B/I 只统计 `(故障开始, 定级终点]`。脚本分别保存 `fault_minute_points` 和 `fault_duration_minutes`，二者在分钟级监控中一致。

## 布局（按用户截图）

| 单元格/区域 | 内容 |
|---|---|
| A1 | 空白 |
| B1 | 最终同比日期，Excel 日期格式 `yyyy/m/d` |
| C1 | 故障开始日期，Excel 日期格式 `yyyy/m/d` |
| A2 | 时间 |
| B2、C2 | 实际业务指标名称，如“发单数”或“完单量” |
| A3 起 | 每分钟时间，显示 `hh:mm`；跨午夜时显示完整日期和时分 |
| B3 起 | 同比日期该分钟的原始指标值 |
| C3 起 | 故障当天该分钟的原始指标值 |

每个指标单独一个对比 sheet；多指标可放在同一工作簿。脚本另生成“完整时间明细”sheet，保存故障日期、同比日期各自完整时间和值；“计算依据”sheet 保存 A、B、I、C、比例、原始字段、指标 ID、维度、时区和数据源。

真实零保留数值 `0`；缺失显示“缺失”，不能插值或补零。故障窗口中任一侧有缺失，则 A、B、I 和比例均不计算；只在缓冲区缺失时，保留计算结果并披露缺口。重复分钟、非数字、负值、无穷值或多维度未拆分的数据会报错，应先核对监控请求，不应伪造修复。

## 脚本输入与调用

依赖 Python 3.9+、`openpyxl`。先检查运行环境；可用时复用工作区提供的 Python 和库。脚本只读取已取数的 JSON，不请求监控、不定级、不执行发送。

每个输入 JSON 对应一个业务指标和一个最终同比日期。示例中的记录数组必须替换为真实监控返回的完整窗口，不能作为真实事故数据使用：

```json
{
  "business": "货运",
  "metric_name": "发单数",
  "metric_id": "freight_order_create_and_dispatch_cnt",
  "unit": "单",
  "incident_start": "2026-10-12T14:41:00+08:00",
  "first_affected_minute": "2026-10-12T14:42:00+08:00",
  "window_start_inclusive": false,
  "fault_recovery_time": "2026-10-12T14:51:00+08:00",
  "reference_date": "2026-10-12",
  "baseline_date": "2026-09-21",
  "baseline_day_total": 800000,
  "source": "observe-cn.woater_query_metric_timeseries",
  "standard_url": "https://cooper.didichuxing.com/knowledge/2204014852542/2205506034112",
  "filters": {"说明": "这里记录本次实际使用的维度过滤"},
  "incident_records": [
    {"__time": "2026-10-12T14:31:00+08:00", "num": 12286}
  ],
  "baseline_records": [
    {"__time": "2026-09-21T14:31:00+08:00", "num": 12792}
  ]
}
```

`incident_start` 取首个明确受损的监控分钟的前一分钟。提供 `first_affected_minute` 时，脚本校验它与开始时间相差一分钟。`fault_recovery_time` 取 `fault_window.recovery_time`（定级终点），并可传 `curve_valley`、`mitigation_time`、`fault_end_basis`、`first_rising_minute`、`start_status`、`end_status` 留痕。旧格式的 `recovery_start` 仍可作为旧数据的统计终点。`baseline_day_total` 使用所选历史日同指标全天总量，缺失或为零时累计比例无法计算。脚本分别按 `order_cnt → num → y` 选择两侧实际字段，记录选择结果。

当业务标准使用事故日全天量判级时，`grading_day_total` 记录 `date`、`value`、`value_field`，证据表保留该日总量和定级占比，基线日总量仍记作 C。

默认 I = max(B−A, 0)。若标准要求其他受影响总量公式，Agent 必须从真实数据算出 I 后增加 `impact_amount`（数字）和 `impact_formula`（完整公式及代入值）；脚本记录来源而不自行猜测公式。无论是否自定义影响量，故障窗口缺失时仍不输出确定结果。

在 Skill 目录下执行（路径由 Agent 按实际文件填写）：

```bash
python3 harness/scripts/export_incident_evidence.py \
  --input /absolute/path/发单数证据.json /absolute/path/完单量证据.json \
  --output /absolute/path/故障数据_货运_20261012_144100.xlsx
```

输入文件由 Agent 从已有监控结果整理，用户无需补数。输出文件名包含业务方和故障开始日期时间；若已存在则换一个带版本后缀的名字，脚本不会覆盖原文件。报告中链接到实际生成文件的绝对路径，路径含空格时使用尖括号包裹 Markdown 链接目标。

## 交付校验

1. 回读生成文件，核对两行表头、首末分钟、每分钟连续性及双方日期；不得只凭脚本退出码声称内容正确。
2. 在故障窗口内分别求和并核对 A、B、I、下跌比例以及 I/C，确保缓冲区数据没有参与计算。
3. 检查开始分钟是否排除、终点分钟是否纳入、缺失是否已披露、真实零是否保留、字段及过滤维度是否和报告一致。
4. Excel 生成失败应返回错误并标明交付未完成；只有已有文件可作为“故障数据源”链接。有可采用的同比日和起止时间时可导出暂按窗口，并在计算依据中保留状态。数据不足以形成窗口时，在对应指标说明未生成原因。
