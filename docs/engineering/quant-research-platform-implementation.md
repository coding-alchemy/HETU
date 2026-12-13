# HETU 量化研究工作台实现说明

> 版本 v1.0 · 2026-12-13 · 对应代码 `e817e4b`
>
> 面向维护工作台、排查读数和核对发布物的开发者。安装与操作步骤见[使用手册](../quant-research-platform-usage.md)，字段、单位和磁盘布局见[数据字典](../../quant/DATA.md)。

工作台有三种执行方式。**因子试算**在当前会话的后台线程执行，**排名和回测**先写入持久队列，**盘后研究**由网页进程直接发布。排查“点过计算，为什么在任务列表里找不到”时，先区分这三条路径，再核对数据根和结果编号。

## 1. 从七个页面找到执行入口

[主入口 `app.py`](../../quant/src/hetu_quant/ui/app.py) 的 `main` 负责侧栏、跨页跳转和草稿交接。新会话默认打开「任务列表」。网页基于 Streamlit，交互会触发重绘，页面函数再次执行并不代表用户又提交了一次。

| 页面 | 入口与职责 | 结果归属 |
| --- | --- | --- |
| 因子库 | [`render_factor_page`](../../quant/src/hetu_quant/ui/factor_page.py) 解析对象、版本和参数，预查后按点击时的配置试算 | 会话内的 `Attempt`，含本期和可选历史参考 |
| 数据 | `_page_data` 调用[共享数据页](../../data/src/hetu_data/ui/data_page.py)及[因子证据导航](../../quant/src/hetu_quant/ui/factor_navigation.py) | 已提交的查询、试算中的一条依据，或数据根下的维护任务 |
| 研究提交 | `_page_research` 分派排名、数据请求和[盘后研究](../../quant/src/hetu_quant/ui/after_close_page.py) | 前两者返回任务号，盘后发布直接返回发布号 |
| 策略目录 | [`render_strategy_page`](../../quant/src/hetu_quant/ui/strategy_page.py) 读取当前目录或所选研究交接包 | 结论、试验和附件归同一来源。配置策略只带入回测草稿 |
| 回测 | [`render_backtest_page`](../../quant/src/hetu_quant/ui/backtest_page.py) 管理配置、资格预查、提交和账户比较 | 提交后按任务号找进度，发布后按 `run_id` 找账户 |
| 任务列表 | `_page_jobs` 读取研究根的队列，处理取消、重试及产物跳转 | 任务记录保留原定义和重试关系 |
| 结果与导出 | `_page_results` 按 `result_id` 读取排名或盘后发布，绑定导出目标 | 选中的发布及其关联材料 |

### 1.1 三个目录各自保存什么

- **研究根**由 `HETU_QUANT_ROOT` 指定，默认是仓库下的 `.hetu/quant`。这里保存研究任务、排名和盘后发布、回测账户、策略交接包。主工作台的任务列表只查这个根。
- **数据根**由 `HETU_DATA_ROOT` 指定，缺省沿用研究根。数据页、因子库和盘后研究从这里读本地发布。两根分开时，数据页提交的维护任务要在对应根的[独立数据网页](../../data/src/hetu_data/ui/app.py)查找。排名与回测的普通快照取自研究根，[按日输入](../../quant/src/hetu_quant/daily_research.py)可来自任一已配置的根。
- **公式自测目录**可用 `HETU_FACTOR_EVIDENCE_ROOT` 指向包含 `factor-selftests/` 的目录。它保存某个定义版本和参数组合的验证收据。当前证券有无资料、公式是否按预期执行、指标能否预测未来，分别取证。

### 1.2 重绘时如何保护一次操作

[`bind_click` 和 `take_click`](../../quant/src/hetu_quant/ui/submission.py)把按钮渲染时展示的条件保存到会话，点击后的重绘只取走一次。因子页重建有效请求并与点击时的请求比较。研究提交核对根和定义，盘后评价核对发布、来源和截止，导出核对结果根及发布号或运行号。条件变了就提示用户重新核对，后续刷新不会补交旧动作。

离开因子库和回测页前，主入口分别调用 `save_factor_draft` 和 `save_backtest_drafts`。草稿独立于暂时消失的控件。切换视图、目录筛成零项或从证据页返回时，可以恢复编辑值。旧回调不能把已撤下的控件值写入当前表单。普通侧栏进入数据页会清除旧证据定位，只有主动查看依据才打开对应明细。

## 2. 一次查询如何固定数据

[数据引用](../../data/src/hetu_data/models.py)回答“读哪一份资料”。信息截止回答“当时能知道什么”。查看和交付时还要核对当前许可。三者分别传递，因此能在原发布上重查，又能响应后来收窄的权限。

| 引用 | 固定内容 | 读取入口 |
| --- | --- | --- |
| `SnapshotRef` | 根目录和快照号，定位单次发布的表、原件及登记 | [`query_archive`](../../data/src/hetu_data/archive.py) |
| `LibraryRef` | 根目录和库号，保留成员、替代关系及库内裁决 | [`query_library`](../../data/src/hetu_data/library.py) |
| `DailyRef` | 根目录、根身份和已提交序号，同一序号在不同根不能互换 | [`pin_daily`、`read_daily_facts`](../../data/src/hetu_data/daily_read.py) |

「档案与维护」保存已提交的 `selection`，其中有固定版本、代码、市场、期间、列和筛选。网页 CSV、[命令行查询](../../data/src/hetu_data/cli.py)、Python、SQL 和[档案 Notebook](../../quant/notebooks/data_archive.ipynb)可沿用这些条件。下载时按交付操作重新查询。

「因子输入」用 [`BrowseSelection`](../../data/src/hetu_data/browse.py) 另记用途、表、产品、日期口径、排序、信息截止和复算方式。`browse_page` 返回明细、总数、缺口与覆盖。仅改表单时，表格标题、翻页和带入继续指向上一次提交。股票和指数日线带入实际行日期，财报报告期和公告公开日保留各自的业务含义。

### 2.1 版本、字段与覆盖

1. **先判断哪条记录生效。** 在固定版本和适用截止内处理明示替代关系，再按查看、排序或下载权限返回内容。若 4 月 2 日已从收盘 101 元、成交额 830 元改为 102 元、825 元，撤掉新版下载权不会让旧版回到 CSV。独立的 4 月 1 日记录仍可交付。
2. **同值合并保留各自出处。** 一份副本可披露原件路径，另一份可披露证券和日期。两份报价等价时可以只显示一行，`source_ref_origin` 记录出处所属资产，带入坐标绑定能证明证券和日期的资产。档案裁决写回也要匹配同一产品、证券、日期和报价，不能借用被排除的异值原件。
3. **覆盖按证券和市场核对。** 共用日历只适用于其覆盖市场，专属日历按日期判断。快照和固定库中，若成交与适用休市证明并存，保留获准成交并报告 `conflicting_trade_evidence`，应有数待证。其他市场的休市记录不会消除本市场的行情缺口。
4. **最近有据日期独立于明细排序。** 常规股票和指数日线按所选有效字段向前查，零值有据，空值不推进日期。库和快照可查到查询起点之前。带试算截止进入时，这两个入口只列「查询范围内最近有据日期」。按日查询保留市场和序号，向前查找的上限取查询结束日与北京时间截止日中较早的一天。

### 2.2 大库为何能按范围读取

[库枚举](../../data/src/hetu_data/library.py)优先读 `summary.json`。大库首次建立[范围索引](../../data/src/hetu_data/range_index.py)时才需要解析相应的完整登记。索引将公共分区、按证券分组的行情分区和其他业务表的登记分开，按表、代码和日期缩小候选。索引保存定位信息，行情值、原件内容和当前授权结论仍由读取入口取得。

[文件校验](../../data/src/hetu_data/store.py)按路径、文件身份和锁定摘要复用已有核验结果。工作台将成员索引放在研究根的 `member-index/`。数据页的结果缓存跟踪**已提交查询**真正用到的成员根、许可、清单和文件。即使上方草稿已换库，撤销原成员权限或移走原文件也会使受影响的读数和带入入口失效。

## 3. 一次因子试算如何产生读数

以「上涨日成交额占比」为例。从页面中的百分比往回查，可以找到原定义、采用的 60 个涨跌判断、对应的 61 个可比收盘和每一笔成交额。

```mermaid
flowchart TD
    A["目录、对象与配置草稿"] --> B["确认对象、选源、定日"]
    B --> C["build_trial 固定有效请求"]
    C --> D["preview_inputs 检查覆盖与许可"]
    D -->|"显式点击并复核"| E["SessionRuns.start 登记一次尝试"]
    E --> F["compute_factor 读取事实并调用公式"]
    F --> G["本期读数与缺口"]
    G -->|"有行缺价时"| H["同一发布内查找历史参考"]
    G --> I["按本期或参考定位依据"]
    H --> I
    I --> J["查看、查表或单项下载"]
```

### 3.1 对象和日期共同决定资料版本

[因子目录](../../quant/src/hetu_quant/factors/catalog.py)将因子标识关联到定义版本、对象、字段依赖、参数及计算函数。[中文说明](../../quant/src/hetu_quant/ui/factor_summaries.py)按标识给出衡量对象和读数解释，103 份[因子档案](../../quant/src/hetu_quant/factors/cards)保留公式、手算及代码出处。合成演示从档案独立进入，演示的证券、日期、试算记录和下载输入各归该示例。

| 方式 | 选源与取日 | 信息截止 |
| --- | --- | --- |
| [按时点试算](../../quant/src/hetu_quant/factors/workbench_selection.py) | 按对象、公式依赖和有据业务日比较快照或库。手选历史日期时，名称从首次查找就按当时资料核验。按日数据固定序号、手选日期 | 默认观察日北京时间 15:00，可手选 |
| [使用已入库日线复算](../../quant/src/hetu_quant/factors/archive_inputs.py) | 只用发布时间可证的固定库。自动模式先看适用行情及业务日，再比较当日字段和发布时间。手选后只核对该库 | 合集发布时间，允许使用收盘后才到达且在此截止前可证的资料 |

自动选源比较的是**这只证券的可用业务日期**。例如周五成交额 1,234 元已经入库，另一个发布更晚的库只有周四 456 元，自动模式选周五。若要复查周四，可手选那份库。下拉中的时间表示合集发布或快照入库时间，完整编号在「高级参数 · 查看有效配置」中核对。

### 3.2 冻结请求、执行与解释

[`build_trial`](../../quant/src/hetu_quant/factors/workbench.py)把来源、因子版本、用途、有序对象、请求日、带时区的截止、完整有效参数及复算方式写入 `FrozenTrial`。[`preview_inputs`](../../quant/src/hetu_quant/factors/workbench_inputs.py)核对依赖和覆盖。非法配置、来源无权使用会阻止提交。已获准的来源缺少某项公式输入时，可显式计算取得具体缺口。

[`SessionRuns`](../../quant/src/hetu_quant/ui/factor_attempts.py)每个会话同时只执行一次试算。`start` 为请求登记 `Attempt` 并交给后台线程，`collect` 按原尝试号接收结果或异常。运行中切换因子不改变结果归属。读取失败可按原配置重试。试算记录跟随会话，关闭会话后不能从研究队列找回。

[`compute_factor`](../../quant/src/hetu_quant/factors/__init__.py)通过 [`read_facts`](../../quant/src/hetu_quant/factors/sources.py)取得事实，调用定义对应的公式。普通发布核对表行、凭据、可知时刻及修订。[按日取数](../../quant/src/hetu_quant/factors/daily_inputs.py)沿原序号取业务表及获准的独立登记补证。档案复算验证相邻两日的连续性，先比当日供应商前收和上日原始收盘，不能证实时再查两日是否各有唯一且相同的正复权因子。

[上涨日成交额占比](../../quant/src/hetu_quant/factors/market_activity.py)取窗口内收盘严格上涨的交易日成交额之和，除以全部交易日成交额之和。平盘计入分母，分母为零时给出缺口。`components` 中的 `observations` 逐日保留前收、当日收盘、涨跌判断与成交额。北方华创 `002371.SZ` 在[既有固定库验收](../../specs/2026-11-07-quant-research-platform-implementation.md#83-工作台增量验收)中，2026-12-04 收盘 548.87 元，60 日读数 **41.384436%**。含义是每 100 元成交额中约 41.38 元发生在收盘上涨的日子。

[结果渲染](../../quant/src/hetu_quant/ui/factor_result_view.py)区分读数、信号、排名和缺证。取价表和算式沿用[生产公式的报价尺度](../../quant/src/hetu_quant/factors/series.py)。10 元到 1,200 分先统一成 10 元到 12 元，价格动量为 +20%。独立可比价 `close` 缺单位时，不能直接借用 `close_raw` 的单位。价格品种或单位无法从可见证据确认时，保留有据数字并标明待证。

### 3.3 三种容易混淆的日期

| 场景 | 工作台怎样处理 | 如何复查 |
| --- | --- | --- |
| 请求日休市 | 本地日线、指数日线或市值试算启用 `use_previous_session`。内地周末或已证休市时，向前查找截止前已收盘的适用交易日，配对取共同交易日 | 例如请求 2026-12-05，确认周五开市后，`requested_trade_date` 保留 12 月 5 日，`trade_date` 为 12 月 4 日 |
| 开市日有行但缺取价 | 本期保留缺口。符合条件时，[`latest_reading`](../../quant/src/hetu_quant/factors/workbench_reference.py)从同一发布由近到远查找首个可算日期 | 每个候选取当天收盘和主请求截止中较早的时刻。周五 18:00 才取得且无法证明此前已公开的价格，不进入周五 15:00 的参考 |
| 仅查询最近有据日期 | 按字段是否有获准值做日期汇总 | 一条收盘价不能证明整个公式窗口齐备。此日期不保证存在因子读数 |

普通工作日缺日历证明、个股停牌或缺报价时，工作台不会因此擅自更换本期日期。回看证据时，`FrozenTrial.for_result` 使用实际观察日和对应截止。本期与参考属于同一次尝试，各有自己的取价和缺口。

## 4. 从结果回到依据，再到实际下载

[证据导航](../../quant/src/hetu_quant/ui/factor_navigation.py)按尝试号、本期或参考、结果行号或缺口序号定位。`visible_evidence` 先核对结果归属，再按当前许可筛选可见内容。已打开的页面和已注册的下载按钮都不能沿用先前较宽的授权。

点击「查看缺口」先看到证券、期间、缺少的字段和原因。能定位资料表时，「去因子输入查询」构造 `InputBrowserLocation`，携带原版本、对象、市场、缺口期间、信息截止和复算方式，进入数据页直接查询。同一版本内编辑条件后重查仍沿用该截止。点击「退出试算定位，进入常规查询」可解除限定。缺口没有对应原件时，界面明确说明无可下载的原件。

### 4.1 查看和下载的边界

| 入口 | 核对内容 | 交付结果 |
| --- | --- | --- |
| [快照和固定库的行情 CSV](../../data/src/hetu_data/archive.py) | `product_query_rights` 按产品核对读取许可。导出时已声明的操作清单都要允许 `read` 与 `download`，任一方明示 `allow_export=false` 即禁止该来源交付 | 按原筛选重新查询，受限字段省略或留空。筛选字段不可用于导出时，对应行可能被排除 |
| [按日数据](../../data/src/hetu_data/daily_read.py) | `permitted_fields` 核对原序号下各行的产品、授权和来源声明。下载至少要有一份操作清单，且每份声明都应允许读取和下载 | 只交付获准内容，固定序号不会随翻页或新发布改变 |
| [快照或库的单项试算证据](../../quant/src/hetu_quant/factors/workbench_inputs.py) | 除原有读权外，至少一方明确 `allow_export=true`，没有一方禁止，且各份已声明的操作清单都允许下载。主材料与附属覆盖证明分别核对 | 交付所选一项的 JSON。必要依据不能导出，或筛选后没有可交付内容时拒绝下载 |
| [盘后发布 ZIP](../../quant/src/hetu_quant/reporting.py) | 核对所选发布实际采用的产品、字段、关联发布和嵌入排名。生成和点击下载时分别检查 | `deferred_result_download` 交付时重新生成。撤销所需下载权后旧入口也无法取包 |

本地因子试算在已有读权内执行。来源没有声明用途限制时，读取不额外要求 `factor_calculation` 标签。已经声明的用途清单、对象、字段、期间及操作限制仍然有效。试算可读不会自动取得下载权或正式研究资格。

### 4.2 普通快照的合并行情怎样导出

一条行情可由多个产品共同证明。合并后，行上的单个产品编号不足以说明每个字段的归属。[`_merged_quote_fields`](../../quant/src/hetu_quant/factors/workbench_inputs.py) 沿 `field_evidence` 逐字段核对主凭据与同值副本。每份凭据按来源根、快照和产品取权限，有登记产品时再与登记范围取交集。下载字段在可读字段内取各份 `export_fields`、`allowed_export_fields` 声明的交集。

以[合并行情回归](../../quant/tests/test_factor_workbench_review.py)中的两组材料为例。

- **同一行，不同字段。** 收盘 12 元和成交额 1,500 万元由不同产品提供。限制收盘导出后，附件仍保留独立获准的成交额及出处。原始收盘、由原价生成的可比收盘、专属单位和凭据都隐藏，依赖该价格的结果值、单位和中间量也一并移除。
- **同一字段，不同原件。** 成交额主凭据失去金额导出权，另一份同值副本仍可证明金额时，金额和有据的派生结果可以保留。附件只展示获准的凭据，副本的权限不能用来披露主凭据的出处。

回看和交付都从原试算提取内容。收窄权限不改写冻结结果，恢复许可后可再次查看或下载，无需重新计算。

## 5. 研究任务与发布物如何落盘

### 5.1 排名、数据请求和回测

1. **保存定义。** [`ExperimentStore.save_definition`](../../quant/src/hetu_quant/experiments.py) 将定义写入 `definitions/<definition_id>.json`。排名先由 [`freeze_ranking_protocol`](../../quant/src/hetu_quant/ranking.py) 固定完整有效参数。核对旧排名时看发布保存的参数，用户填写的覆盖项单独展示。
2. **绑定提交。** [`JobService.submit`](../../data/src/hetu_data/jobs.py) 在同根 [`catalog.sqlite`](../../data/src/hetu_data/catalog.py) 登记提交与任务。同一提交标识绑定同一定义时复用原任务，绑定不同定义时拒绝。显式重试产生新的任务和提交标识，并保留父记录。
3. **领取与执行。** [研究 worker](../../quant/src/hetu_quant/worker.py) 的 `run_job` 按任务号领取，重读定义后分派。数据请求准备并核对资料，排名运行 `run_ranking`，回测依据定义和资格选择执行路径。[回测入口](../../quant/src/hetu_quant/backtest.py)在需要引擎时用独立 Python 进程启动 [`runner.py`](../../quant/engine/runner.py)。[数据维护 worker](../../data/src/hetu_data/worker.py)另按维护任务所在根执行。
4. **重开与恢复。** 页面刷新只读状态。排队任务可以直接取消，运行中先记 `cancel_requested`，由 worker 在执行边界处理。只有失败、已取消或中断的任务可以重试。打开产物前按记录核对实际发布文件，不能从一个任务号推断已经有可用账户。

| 要复核的内容 | 研究根下的定位 | 读取原则 |
| --- | --- | --- |
| 排名 | `results/<result_id>/result.json` 和相应表 | 走势以自身起点为 100，回撤相对自身历史高点。相对基准走势单独读取 `relative_bench` |
| 模拟账户 | `backtests/<run_id>/backtest.json`、账户表及冻结输入包 | [账户摘要](../../quant/src/hetu_quant/backtest_reporting.py)依据冻结日历的最后交易日取期末金额。缺该日净值时只列最近有据净值，完整成交可证明零佣金 |
| 策略研究交接 | `research/<study>/releases/*.zip` | 选择历史发布后，按包内主试验、运行、结论与附件重开。当前目录的最新试验不能替换旧包结论 |

### 5.2 盘后观察、修订与到期评价

[`generate_after_close`](../../quant/src/hetu_quant/after_close.py) 在网页进程中读取固定输入，将观察、覆盖、信号及关联材料写入暂存目录，完成后发布到 `results/<result_id>/`。请求日、实际行情截止和信号的信息截止可以不同。行情实到数量也不能代替低波信号所需的独立原池分母。

- **另存修订**生成新发布。比较时按证券、日期和字段定位，原版与新版各自使用自己的输入引用和裁决。旧库包含多个成员时保留整库选择。`read_after_close` 重开时重新核验名单、身份、普通行情、冲突证据和修订两侧。前收撤权可能影响日涨跌幅，独立有据的当日收盘仍可显示。
- **发布到期评价**调用 [`publish_after_close_evaluation`](../../quant/src/hetu_quant/backtest_evaluation.py)，把评价输入与截止关联到原信号。期限未到可保存 `pending`，已到期却缺证可保存 `limited` 和原因。资料齐备时记录相应期限的结果，保留原信号归属。
- **导出**按所选发布或运行绑定。普通排名和回测下载已生成的包，切换目标撤下旧入口。盘后发布额外执行[交付时核验](#41-查看和下载的边界)。

## 6. 维护时从哪一处查起

下表列出已有的离线回归入口。先按症状找到决定结果的步骤，再核对下游页面或附件。

| 现象 | 优先核对 | 直接对照 |
| --- | --- | --- |
| 切换因子后旧读数出现在新配置里 | `FrozenTrial`、`Attempt.id` 与后台返回的尝试号 | [延迟结果、重试与历史参考](../../quant/tests/test_factor_attempts.py) |
| 周末或周一缺价时日期不符合预期 | 请求日、实际观察日、适用市场日历及每个参考的独立截止 | [休市回找](../../quant/tests/test_factor_workbench_effective_date.py) · [自动选源与缺价参考](../../quant/tests/test_workbench_17_quant_fixes.py) |
| 从缺口查表与试算输入不同 | 原发布、市场、日期口径、`cutoff`、`archive_replay` 及已提交条件 | [证据往返与按截止查表](../../quant/tests/test_factor_browse_navigation.py) |
| 页面可读，导出少列或少行 | 按原选择核对操作、字段、筛选和替代关系，再打开实际 CSV 或 JSON | [数据导出](../../data/tests/test_workbench_17_data_fixes.py) · [合并凭据](../../quant/tests/test_factor_workbench_review.py) · [独立覆盖证明](../../quant/tests/test_factor_buyback_scope.py) |
| 选中旧发布后读数或附件归属异常 | 先核对根和发布号，再查包内清单、原版及修订各自的输入 | [研究结果](../../quant/tests/test_web_workflow.py) · [盘后观察](../../quant/tests/test_after_close_observations.py) · [策略目录](../../quant/tests/test_strategy_catalog.py) · [回测](../../quant/tests/test_backtest_web.py) |

**排查读取耗时**时，分别记录首次建索引和复用索引，区分 Python 应用读取与 DuckDB 文件读取。以[既有工作台测量](../../specs/2026-11-07-quant-research-platform-implementation.md#83-工作台增量验收)为例，已有索引时跨 43 库自动选源用时 2.771 秒，固定库 60 日试算用时 2.732 秒。仅预置固定库索引时，自动选源还要为其他候选建索引，用时 15.006 秒。三项测量对应不同操作和缓存状态，累计读取量也不能直接当作物理磁盘流量。

以上说明覆盖当前工作台实现。固定版本的读回只证明对应输入及操作。正式数据根的迁移、生产采集和正式研究按各自授权与验收范围处理，103 个因子的预测效果仍为「效果未验证」。
