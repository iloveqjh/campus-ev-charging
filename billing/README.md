# 充电计费试算

在 `campus-ev` 目录运行。

```powershell
python -m billing
python -m unittest -v billing.test_billing
```

本地订单统一按免费模式演示。`billing.free_quote(persona)` 每次返回一个新字典，包含 `persona`、`payableFen: 0`、`mode: "free"`、`ruleVersion: "free-demo-v1"`。服务端以演示会话中的驾驶人身份调用，运营角色 `operator` 不适用。部署方可根据各自的资格来源、优惠、收费时段和收款流程评估后续接入。

## 模拟规则

`DEMO_TARIFF` 是 UTC+08:00 的合成费率 `sim-campus-ev-v1`。`campus` 模拟校园白名单，`staff` 模拟教职工，`visitor` 模拟校外人员。各栏为电费与服务费，单位为分/kWh。

| 每日时段 | 校园基准电费 | 校园基准服务费 | 校外电费 | 校外服务费 |
| --- | ---: | ---: | ---: | ---: |
| 00:00–07:00 | 50 | 20 | 60 | 30 |
| 07:00–17:00 | 80 | 30 | 90 | 40 |
| 17:00–21:00 | 110 | 40 | 120 | 50 |
| 21:00–24:00 | 50 | 20 | 60 | 30 |

样例设定教职工按校园基准电费的 100% 和服务费的 80% 试算。用 `Tariff` 配置时，两项应付比例可分别取 0–100 的整数。`80` 表示八折，`100` 表示按基准价。`PriceBand` 用距本地零点的整数分钟表示左含右开时段，按顺序连续覆盖 0–1440 分钟。可为每档分别设置校园和校外的两项费率。省略某项校外费率时沿用该档对应的校园基准费率。费率快照始终保存解析后的两套费率。

`billing.tariff_preview()` 使用命令行相同的 2,000 Wh 合成读数，经 `estimate_charge` 计算运营预览。返回 `ruleVersion`、中文 `sample` 和校园、教职工、校外三行 `rows`。每行提供 `persona`、`energyWh`、`electricityFen`、`serviceFen`、`totalFen`，后四项均为整数。

## 用电量和快照复算

```python
import json

from billing import DEMO_TARIFF, MeterReading, estimate_charge, tariff_from_snapshot

readings = (
    MeterReading("2026-12-02T20:30:00+08:00", 10_000),
    MeterReading("2026-12-02T21:00:00+08:00", 10_500),
    MeterReading("2026-12-03T00:30:00+08:00", 12_000),
)
quote = estimate_charge("staff", DEMO_TARIFF, readings)
saved = json.dumps(quote["tariffSnapshot"])
assert quote["payableFen"] == 170
assert estimate_charge("staff", tariff_from_snapshot(json.loads(saved)), readings) == quote
```

每条 `MeterReading` 带时间与以整数 Wh 表示的累计读数。输入至少两条，顺序按实际时刻严格递增，累计值不得下降。传入带时区的 ISO 字符串或 `datetime`，按快照的固定 UTC 偏移确定费率时段。跨档时在有效费率变化的时刻分别取得累计读数，依据读数差计算各段用电量。相邻端点累计值相同可确定该段用电量为 0。样例中午夜两侧费率相同，21:00 才是换档点。

缺失有效分界的读数且用电量增加时，试算返回 `status="insufficient_readings"` 和 `missingBoundaries` 中的本地时间戳。`energyWh` 仍为首尾实测差，`electricityFen`、`serviceFen`、`payableFen` 都是 `null`。缺失判定按该身份实际适用的两项费率进行，任何一项变化都需要分界读数。

电费和服务费各自累加 `Wh × 费率 × 应付比例 ÷ (1000 × 100)`，全程使用整数分子。每一项汇总后四舍五入到整数分，最终合计两项金额。成功时 `status="priced"`，样例 2,000 Wh 的三种身份分别试算 180、170、220 分，免费演示订单应收均为 0 分。所有试算结果的 `mode` 为 `simulation`。

复算时保留身份、原始读数和 `tariffSnapshot`。快照含费率版本、结构版本、时区偏移、全部时段费率、优惠比例和取整规则，加载时直接用已保存的数据。调整模拟费率时建立新版本。`get_tariff_snapshot(tariff)` 可单独生成同样的快照。
