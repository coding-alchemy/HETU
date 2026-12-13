# 市场换手率历史分位

标识 `market_turnover_percentile`，定义版本 1。来源为《A股日线量化策略全景分析》§4.10。观察对象为市场、行业、主题，按所选交易日计算，结果单位为百分点。

## 介绍、公式与口径

市场总成交额、总成交股数／总可流通股，及两者在过去 L 期的历史分位。权重集中代理同时列出 T−1 权重最高 k 只及其余成分各自的指数收益贡献（原权重乘当日收益后分组求和）与两组贡献差，并展示上涨家数占比；分组、收益口径和成分生效日固定。

使用本次所选信息截止时已知的版本，默认截止为所选交易日北京时间 15:00。所需事实表为 daily_bars、calendar、shares、memberships、membership_coverage、security_status。工作台显示本次实际参数；默认参数为 `{"window": 2, "top": 1}`。

## 教学演算与易误读之处

两日原始股数各推出 5% 换手，当日分位 50 点；仅把当日降为 4% 得 0 点。

已执行的公式反例为 复算时按测试修改 `daily_bars` 的原始记录，期望读数为 `0`。

## 代码、逻辑自测和效果

实际 Python 函数为 `hetu_quant.factors.breadth.market_turnover_percentile`。证据中的实际输入、组件和结果可随教学样例复算。真实源缺少表、期间或可知字段时按本次计算显示具体缺口。该读数可作为未来同类对象相对同期基准研究的候选解释量，目前效果未验证，证据引用为空。

在工作台展开「完整档案 · 公式与示例」并点击「用合成数据演示公式」，即可点击「下载本示例输入（JSON）」下载 `market_turnover_percentile.json`（完成后可点击「返回本地数据试算」恢复研究草稿）。公式反例节点为 `quant/tests/test_factor_sensitivity.py::test_changed_known_fact[market_turnover_percentile]`。反例基于该原始样例变更，收据列出变化、独立预期与实际结果。
