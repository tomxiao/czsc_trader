# 策略运行时（Strategy Runtime，SRT）

## V5 策略编写与逐轮取数

当前 TDR 账户回放、隔离技术检验和正式 PTE 使用 `EquityStrategyDefinition(contract_version=5)`，
运行身份为 `ACCOUNT_REPLAY`。定义声明 `StrategyComputation.STATEFUL_STEP`、空
`FeatureGraph((), ())`、状态结构、执行政策和 `step_data_inputs`。
`step(ctx, state) -> AccountStepResult` 计算目标比例、结构化信号解释和续算状态。已有 V4
策略迁移时，把 `ctx.history`、`ctx.auxiliary_histories`、观察表和 `market_feature` 的
实际依赖改为按轮请求，并用同一可见数据和确认账户反馈核对行为等价。

每个 `StepDataInput` 指定逻辑名、DFLS 产品、标的、频率、最长日历跨度和
`ObservationAvailability`（时区、可用时刻、日期偏移）。美股等类型化 `Dataset.EQUITY_BARS`
还要指定 `InstrumentId` 和 `SourceRef`。`StepDataWindow` 的起止日期为含端点的市场本地日期，
截止日受 `ctx.point.observed_through` 限制。SRT 根据数据时间和可用时间选择可见行。
类型化 30 分钟行情的当日请求同时绑定最后完结时刻。信号年龄、上一目标等跨轮信息存入声明的状态。
参见 [DFLS 的 V5 数据读取规则](../dataflows/README.md#v5-策略逐轮取数)。

`SignalExplanationSnapshot` 由策略生成。把直接决定结果的条件及数值放在第一条
`basis` 中，供嵌入图展示；`explanation` 写完整依据，`next_watch` 写下一时点关注项。
区分策略判断、目标比例、委托计划和确认成交。

### 行情读取与特征复用

在各决策分支请求所需的最小窗口，按用途选择接口。

| 策略需要 | 接口 |
| --- | --- |
| 最新一条可见记录 | `ctx.dfls.last(window)` 返回字典。要求精确匹配某根 K 线时，核对返回的 `Date`。 |
| 从一个或多个可见窗口计算可复用的纯行情特征 | `ctx.dfls.feature(function, windows, rows=…, parameters=…)` 返回计算结果。 |
| 整个可见窗口的 DataFrame，例如调用需要表结构的模型或向量计算 | `ctx.dfls.fetch(window)` 返回可独立修改的 DataFrame。 |

例如，下列辅助函数读取最新盘中价格，并计算最近 20 根已完成日线的平均收盘价。
策略定义预先声明 `mu_intraday` 和 `mu_daily`。`observed_day` 为 `observed_through`
对应的市场本地日期。

```python
from strategy_runtime import StepDataWindow


def mean_close(windows):
    closes = tuple(row["Close"] for row in windows[0])
    return float(sum(closes) / len(closes))


def read_prices(ctx, observed_day, history_start, prior_day):
    latest = ctx.dfls.last(StepDataWindow("mu_intraday", observed_day, observed_day))
    if latest["Date"] != ctx.point.observed_through:
        raise ValueError("缺少决策时点对应的已完结行情")
    daily = StepDataWindow("mu_daily", history_start, prior_day)
    mean = ctx.dfls.feature(mean_close, (daily,), rows=20)
    return float(latest["Close"]), mean
```

`feature()` 调用策略源码中的顶层确定性函数。函数只依赖按请求顺序传入的记录窗口和显式
`parameters`，账户、持仓和策略状态由 `step()` 处理。`rows` 指定每个窗口所需的末尾记录数。
省略时使用窗口内全部可见记录。预热不足或没有可见数据时读取失败。参数为不可变标量或由其组成的
元组，返回值为不可变标量或最多包含 256 个标量的扁平元组，浮点数须为有限值。

同一策略加载作用域内，SRT 按函数、准备引用、可见数据指纹、`rows` 和参数复用结果。
三个接口均执行当轮的授权和时点检查，回执均记录完整请求窗口、准备引用和可见数据指纹。
性能验证覆盖最大声明窗口和主要决策分支，计量方法见 [TDR 策略 CPU 与回放墙钟验收](../../src/czsc_trader/README.md#策略性能验收)。

### 策略侧执行说明

需要展示计划和执行结果的业务含义时，在冻结定义声明
`execution_explainer="execution_text:explain_execution"`，并把 `execution_text.py`
加入 `source_files`。入口为源码闭包中的顶层函数，从 `strategy_runtime.execution_explanation`
导入类型。接收 `ExecutionPlanContext` 或 `ExecutionResultContext`，返回纯文本
`ExecutionExplanation(summary, detail)`。摘要和详情上限分别为 240、1200 字符。

- 计划上下文提供策略判断、目标比例、决策时持仓、委托方向和股数、规划状态、限制，以及适用时规划引用的上轮事实。
- 结果上下文提供原计划、执行状态及原因、已记录的委托和确认成交。用传入的记录区分过期未提交、已提交未成交、结果待确认和部分成交。

说明函数由 PTE 后台调用，只读取传入快照。成交回报发生在策略决策之后，由独立的说明入口处理。
图表展示策略原文，计划、订单与账本由渠道事实确定。参见
[PTE 的事实来源及展示验收](../paper_trading_engine/README.md#前瞻事实怎样产生)。

## 冻结来源与当前运行候选

新同版本升级包的 `release_manifest.json` 使用 schema 2，显式记录严格 `C####` 格式的
`runtime_candidate_id`；该字段进入 `package_hash`。版本元数据的 `source_candidate` 与 manifest
的 `source_candidate_id` 仍保留原历史来源，可包含 `S002-C001` 等旧标识，不能拿它构造当前候选。
`VerifiedReleasePackage` 与 `StrategyDeployment` 返回认证后的运行候选 ID，PTE 依此加载原生 V5。
旧 schema 1 的字段集、来源解释和包字节不变；普通首次冻结仍采用 schema 1。缺字段、非法运行 ID
或指纹不一致明确拒绝，不替换历史来源，不放宽候选键格式。

## V4 数据表观察与目标仓位

本节及后文的 V4 数据表、辅助窗口和批量入口说明保留供旧证据审阅。当前策略的行情与特征取数使用
`step_data_inputs` 和 `ctx.dfls`。

`EquityStrategyDefinition.observation_inputs` 声明 `DatasetObservationInput`，用于现有 DFLS 周线、
指数、成分权重、资金流、宏观、ETF份额及冻结种子产品。它与 `auxiliary_inputs` 行情及
`execution_input` 执行报价分开；指数不伪装成股票，成分面板不伪造 OHLCV。
声明包含产品、标的、频率、覆盖要求、可选固定历史边界和发布时间假设。
`DatasetObservationBinding(input, request, content_sha256)` 保存精确请求与数据身份，放入
`EquityInputBinding.observation_bindings`；原股票 `request_bindings` 编码保持不变。
显式请求可在抓取前调用 `input.validate_request(request)`；同一物理请求不能绑定不同内容指纹。

`PreparedObservationTable.from_frame(frame, identity, declaration=...)` 读取 DFLS 时间契约和复合主键，
允许同日多只证券，拒绝重复键、缺少时间及源时间晚于可用时间。
主键通过 `DataIdentity.primary_key` 的 DFLS 产品契约取得，包含旧元数据未显式记录主键的
正式 ETF 行情等产品；不改写历史身份。权重使用 `Date + ConstituentSymbol`，资金流使用
`Date + Symbol`，不能退化成仅按日期去重；未知产品或声明冲突明确报错。
日期型、无时区的可用时间必须显式声明 `ObservationAvailability(timezone, available_time, day_offset)`，
不能默认日期午夜已知；声明属于研究输入假设，不把它描述成已核实的供应商发布时间。
带时区的可用时间按原值保留。平台通过 `TableHistoryView` 只提供当前决策时刻已可得的只读行；
`to_frame()` 返回独立副本。`minimum_observations` 按行数，`minimum_sessions` 按源日期数核对；
可选 `max_staleness_days` 明确约束最新源日期。
S003 的严格前日快照、SPX 对齐及既有填充规则仍由策略表达。

动态观察可显式声明 `required_from: date`，将开始必需的源日期与 `history_start` 读取起点分开；
前者不得早于后者，须同时声明发布时间，且不能用于固定区间或冻结资源。未声明时仍全程严格要求数据，
默认字段不序列化，已有定义身份保持。激活时刻为 `required_from + day_offset` 当天的声明发布时间。
激活前 `TableHistoryView.status=INACTIVE` 且无行，不执行最少行数和陈旧度检查；激活后为 `ACTIVE`，
正常覆盖检查恢复，缺数据明确失败。准备截止源日期早于 `required_from` 时完全不请求该产品或其日历，
绑定只记录声明和 `inactive_through`，没有伪造的请求、内容哈希或 DataIdentity。跨越激活日准备时从
`history_start` 读取预热历史，但在早期决策视图中仍保持 INACTIVE；策略自行选择种子与增量分支。

`PreparedObservations.from_frames(..., observation_tables={alias: prepared_table})` 接入相同观察内核；
状态策略读 `AccountStepContext.observations`，批量策略读每个 `BatchObservation.observations`。
准备阶段构建时间索引，视图复用不可变行；相同决策时点复用视图。

冻结 CSV 用 `FrozenDataAsset(relative_path, sha256)` 声明，定义通过 `frozen_assets` 汇总；
资源相对候选源根目录，路径必须在包内且不能经过链接。资源进入候选定义和发布清单，
声明同时拒绝大小写不同但在 Windows 上指向同一文件的资源路径。
不加入只允许 Python 的 `source_files`，也不改变 `source_sha256` 的代码闭包含义。
冻结种子必须声明固定起止日期；准备层通过现有 DFLS evidence 产品读取，策略不得自行读磁盘。

策略不再接收 `planning_context` 或 `ctx.planning`。V4的 `execution_policy` 为必填强类型声明，
由宿主显式投影给EC；策略只输出目标仓位及解释，预算、报价、股数、订单和依赖腿由EC计算。

## 历史模型与账户宿主

原生V4由TDR应用层连接SRT观察/策略提议与EC历史渠道；账户快照、订单规划、成交和状态归并
均由EC负责。旧 `replay_kernel` 及执行协议入口已删除。TDR 宿主分别组织账户区间与交易日循环，
通过 EC 历史渠道推进执行；PTE 宿主调度模拟渠道。SRT 不导入 EC，也不驱动账户执行。

`replay_contracts` 的 `ReplayPoint`、`AccountSnapshot`、`ReplayOrder`、`ReplayLeg`、
`CycleBudget` 和 `AccountExecutionPlan` 使用有时区的因果时间、整数数量、显式可用资金和执行腿依赖。
这些类型不固定市场、100股单位或跨交易日执行；具体合法数量、价格和交易时点仍由执行规则认证。
`ExecutionPrecision` 区分交易日范围、K线区间和检查点，不能把范围成交解释成精确时刻。
冻结日线提案由宿主投影到 EC `planning.session`，规划结果通过 EC `planning.projection` 交给历史渠道。
交易日模型的零点到次日零点区间是日期级容器，不是声明盘中实际成交时刻。

`StrategyInstance.prepare_data(..., persist=False)` 明确选择内存研究准备，完成相同输入认证，
但不保存input-binding文件。`binding`与`policy`仍必须且只能指定一个；既有持久化准备默认行为不变。
批量历史先在准备实例上计算 `WINDOW` 信号，再用
`fork_for_replay(execution_policy=...)` 创建独立账户视图。账户复用已认证输入与批量计算结果，
不重新获取数据、保存绑定、计算全历史或读取源码。公共历史检查仍返回防御性副本。
账户视图只持有不可变策略定义和计算事实，不持有可执行的批量实现及模块全局状态；
未预先计算的历史模式明确拒绝。费用覆盖只改变账户的 `execution_policy`，不改写原策略定义和身份。
依赖真实成交反馈的 `StatefulStep` 则保持每账户独立装载一次、逐步提交状态。

事务边界由明确执行模型声明：单个模拟区间执行及策略状态原子提交；已确认的依赖腿成交
不会因为后腿失败而撤回。各渠道明确实现这两类失败语义。循环内不进行数据获取、文件发布或源码装载。


## 跨市场账户研究 V4

历史 V4 账户定义使用 `EquityStrategyDefinition(contract_version=4)`，运行身份为 `ACCOUNT_REPLAY`。
CN/US共用策略计算、回放内核与计划契约；市场差异由 `ResearchExecutionSpec`、独立交易日历和
逐执行区间约束表达。既有A股 `StrategyCandidate` 与已有美股V2冻结包不自动转换，原有价格单位和身份保持原契约。V1回调与V3研究定义不再接纳。

| 声明 | V4契约 |
| --- | --- |
| `computation` | 必须显式选择 `StrategyComputation.BATCH_HISTORY` 或 `STATEFUL_STEP` |
| 决策时钟 | `BarFrequency.DAILY` 或 `M30`；两者都要求真实交易段、可用时间及完整网格 |
| 输入 | 主行情、辅助行情及历史执行报价统一HFQ；观察按可用时间裁剪，不读取公司行动或RAW执行价 |
| 历史窗口 | `market_features: tuple[MarketFeature, ...]` 声明自定义有界窗口、参数及结果形状 |
| 决策 | `AccountDecision(target, explanation)`，目标为有限0至1；不含报价、资金、股数或订单 |
| 状态 | `StrategyStateSchema`及匹配的 `initial_account: StateRecord`；字段非空时必须声明初值 |
| 成交反馈 | `AccountSnapshot`、`PositionFeedback`和已确认的 `RecognizedAccountEvent` |

状态策略入口为 `step(ctx: AccountStepContext, state: AccountStrategyState) -> AccountStepResult`。
V4的 `feedback_mode`固定为 `CONFIRMED_EXECUTION`；旧V2闭合周期模式仅供原冻结合同使用。
`AccountStepResult`返回决策、账户记录及周期记录；仅真实成交改变持仓，全部卖出才关闭周期。
`ctx.position`保留多次加减仓的数量、累计买入成本、卖出收入、费用和成交次数。
框架通过 `ctx.events` 提供已确认的 `POSITION_ADJUSTMENT` 和 `SALE_SETTLEMENT`。
数量对账的 `reason=UNKNOWN`，不附带或推断拆股比例；历史HFQ账户只产生交易交收。
`event_cursor` 在状态提交时推进，缺失行情抑制不会吞掉确认事件。

批量入口为 `calculate(ctx: BatchAccountContext) -> tuple[AccountDecision, ...]`，按
`ctx.observations`逐项返回决策。每项行情、特征、辅助历史均按该观察时点截断，不提供未来账户和执行报价。
批量计算只适用于不依赖实际成交反馈的信号，不能声明账户或周期状态字段。任意Python实现仍须通过
研究侧前缀／未来扰动检验；拿到全部观察项不等于平台已证明策略不存在跨项前视。

资金模式属于冻结 `execution_policy`，不属于策略决策。`TARGET_POSITION` 的 `capital_mode`
支持 `target_equity_fraction` 和 `full_available_cash`；`FROZEN_RULE` 的 `signal_cash_fraction`
将首次正目标作为资金比例，EC锁定预算到退出。EC不从解释中读取交易参数；无法买入最低单位时返回委托受阻结果，保留策略目标并继续账户处理，不能伪装成策略无入场意图。
订单、依赖腿和 `FILLED_ALL` 条件由EC生成并按确认成交处理。

日线策略若需开盘、11:30等盘中检查点，声明
`execution_input=ExecutionInput(instrument, source, BarFrequency.M30)`。
该产品只供执行器读取，独立绑定行情和会话哈希，不进入特征或辅助历史；不从日线OHLC推测盘中成交。
同一物理产品可以通过明确逻辑角色共享。普通订单仍按主决策柱的价格区间执行。
V4研究回放沿用一次装载、不可变可见历史、内存复用和完整证据闭包。
正式 PTE 从已部署的精确冻结包加载 V5 定义，并校验该发布身份的资格。部署、账户启用和生产变更分别按授权执行。

## 可见特征与显式状态

TDR与PTE通过共用的 `AccountDecisionEngine.propose(...)` 生成无副作用的策略意图及状态提议，
由应用层投影到EC的订单规划器，再由具体渠道执行并提交账户状态。SRT不导入EC或市场规则。
在线观察显式选择前向日历模式；该区间必须存在于独立交易日历，历史OHLCV只包含已完成且已可用的观察，
不要求或伪造当前未完成区间的行情。当前交易规则由宿主提供给EC，不进入SRT观察准备。
默认研究路径仍要求执行区间存在于完整行情网格。PTE日线前向准备按每个新区间保存精确输入绑定，
重启复用原绑定；自动M30前向准备尚不支持，须先具备DFLS部分会话产品。
特征类型位于 `equity_features`，准备及可见性基础位于 `equity_replay`，
决策／状态上下文位于 `account_strategy`，历史渠道生命周期位于EC，宿主编排位于TDR应用层。
旧V1回调与V3回放循环、类型及计划投影已删除；已有V2冻结运行独立按其合同加载。

```python
graph = FeatureGraph(
    nodes=(
        RawField("close", BarField.CLOSE),
        RawField("high", BarField.HIGH),
        RawField("low", BarField.LOW),
        TrueRange("tr", "high", "low", "close"),
        Mean("atr13", "tr", 13),
        Lag("atr_before_prior", "atr13", 2),
    ),
    outputs=("close", "atr13", "atr_before_prior"),
)
```

支持的有限窗口节点为 `RawField(key, field)`、`Lag(key, source, bars)`、
`TrueRange(key, high, low, close)`、`Mean(key, source, window)`、
`SameLocalSlotMedian(key, source, sessions=20, anchor_lag=1, timezone="America/New_York")`。
同槽中位数的 source 必须为原始 Volume 节点；取锚点当天之前、相同美东 RTH 起始时刻的不同实际交易日，
缺槽不补零，DST 通过当地时区处理。图拒绝未知节点、缺失依赖、循环和非法窗口，不接受任意 Python 算子。

数值版本 `FLOAT64_CHRONOLOGICAL_V1` 固定均值为在绑定的 Python 运行环境中，
将窗口转换成按时间顺序的 Python float 后执行 `sum(values) / window`；
保留 Python 3.12 的补偿求和行为，不用 NumPy 归约、前缀和或增减滚动和替代。
首根 TR 缺少前收盘时为未就绪。
`ctx.features.get(key)` 返回 `ReadyValue(value)` 或 `NotReady`，未就绪不是信号为假。

可见时间取 `max(Date, AvailableDate + latency)`。运行器按可见事件推进有序索引，所有 Lag 和窗口
均针对当前决策可见、按 Date 排序的 OBSERVED 序列。较早柱晚到时，只影响此后决策的当前特征；
已经返回的 FeatureView 不被改写。不能把按全历史预计算的特征列遮住不可见行来替代这个语义。
当准备数据的有效可见时间经认证为非递减时，每次可见历史都必然是观察序列的一个前缀，
相同特征图可在回放初始化时生成因果特征列。Raw/Lag/TR 和同槽中位数按列计算，Mean 仍对每个固定窗口
使用上述 Python float 规则。非单调到达保持逐时点求值；这是同一算子的内部计算选择，不提供用户切换模式。

`ctx.history` 与 `ctx.auxiliary_histories` 提供 `DecisionHistory`。`last(0)` 和 `last(1)`
读取最近两根已可见柱的只读行，`len(view)` 返回已可见柱数。`DecisionTable` 提供最新可见行
`last()`、就绪状态和计数。上述接口移除 `to_frame()` 和整表 `rows`。状态模式和批量观察使用相同输入契约。
可用性由运行时逐时点推进，晚到行只影响其可见时间之后的决策。

长窗口优先使用特征图。自定义计算在 `EquityStrategyDefinition.market_features` 声明后，决策按名称读取。

```python
from strategy_runtime import MarketFeature, MarketWindow

# 策略源码 strategy.py
def mean_close(windows, scale):
    rows, = windows
    return float(sum(row['Close'] for row in rows) / len(rows) * scale)

# 策略定义中的 market_features 字段
market_features = (
    MarketFeature('mean_close', 'strategy:mean_close', (MarketWindow(None, 20),), ('scale',)),
)

# step(ctx, state) 或批量模式中的单条 BatchObservation
# scaled_mean = ctx.market_feature('mean_close')
```

`MarketWindow(None, rows)` 指主行情，字符串指声明的辅助行情，`table=True` 指观察表。
行情窗口上限受相应 `warmup_bars` 约束。观察表返回当时可见的至多 `rows` 行，未启用时返回空元组。
回调必须是源闭包中的顶层纯函数。回调接收按声明顺序排列的只读行元组，随后是按顺序声明的参数。
启用 `session_date=True` 时，会话日期位于窗口之后、策略参数之前。返回有限标量或不超过
`max_values` 的标量元组。相同准备输入、可见窗口、声明、源码及相关参数的结果在进程内有界复用。

迁移时将逐根 `to_frame()`、整表读取及旧式 `market_feature(function, windows=..., parameters=...)`
改为声明式窗口。参数影响历史长度时声明获准范围内的最大窗口，在纯函数内按实际参数选取后缀。
依赖成交的累计量继续用账户或持仓周期标量状态。研究和 PTE 统一执行此契约。
契约限定平台交付给策略的数据和状态形状，纯 Python 回调的实际 CPU 成本由代表性回放测量。

### 状态与成交事务

`StateField(key, StateValueType, nullable=False)` 声明严格字段类型；BOOL、INT、FLOAT、STR、DATETIME
不相互隐式转换，浮点必须有限、时间必须带时区。`StrategyStateSchema(account_fields=(), cycle_fields=())`
覆盖全部字段；`StateRecord(values=((key, value), ...))` 是不可变标量记录，不接受任意对象或隐式附加字段。
`EquityStrategyDefinition.from_dict` 在定义边界还原冻结包中 `initial_account` 的不可变 JSON 容器，
保留日期、标量类型及内容身份；独立 `StateRecord.from_dict` 仍严格校验 JSON 结构和字段类型。
账户字段非空时，调用方必须明确提供符合 schema 的初始账户记录。

```python
def step(ctx: AccountStepContext, state: AccountStrategyState) -> AccountStepResult:
    # decision 必须是带结构化事实的 AccountDecision。
    # cycle_values 是本次观察后的提议，不代表买单已成交。
    return AccountStepResult(decision, account=StateRecord(), cycle_values=proposed_cycle_values)
```

`AccountStrategyState`包含revision、account、cycle、binding和event_cursor。`CycleState` 包含平台真实 cycle_id、
entry_at 与策略 values。首次真实买入后才激活 cycle；买单未成交不会启动周期。
已有持仓的卖单未成交时，仍保留提议中的止损锁存等观察状态；实际全部卖出后才清除 cycle。
空仓准备买入和已有持仓均要求显式 `cycle_values`，即使 schema 为空也传入 `StateRecord()`。

每个历史执行区间由EC事务包含决策前事件应用、step、执行、实际成交归并及状态提交。
失败时撤回本区间账户、账本、幂等键与状态；成功的前序区间保持已提交。
`ReplayFailure` 通过 `committed_state`、`next_execution_start` 和 `cause` 显式交接失败位置，
不自动重试、不返回伪成功；KeyboardInterrupt/SystemExit 保持取消语义。
同一 executor 的显式重试必须使用同一候选、账户 owner、交易合同、费用和准备数据身份。
binding 覆盖上述身份，替换输入后不能承接旧状态。
受管检查点当前按完成账户恢复；需要中途交接时，调用方保存异常给出的状态及匹配执行事实。

### 准备、辅助上下文与执行

PTE、TDR和技术检验通过 `data_preparation.fetch_prepared_products` 读取同一DFLS准备引用，
逐角色校验身份并复用相同物理请求；`prepare_observations` 统一构建主行情、辅助行情、日历和数据表观察。
观察准备不读取交易规则、不生成执行约束，也不依赖EC。宿主将DFLS动态交易事实和日历投影后，
交给 [EC](../execution_channels/README.md) 内的市场规则模块生成历史执行约束；在线动态可交易性由渠道核定。

`EquityInputBinding.scope` 显式区分历史执行所需的 `EXECUTION` 与策略观察 `OBSERVATION`。
新在线登记及重绑通过 `for_observations()` 保留主/辅助HFQ行情、日历和观察数据表。
SRT不读取RAW执行价和公司行动；PTE为EC独立准备RAW，历史宿主为EC准备HFQ。
新价格语义产生新身份，旧RAW定义必须显式迁移，不能静默回退。
未迁移的历史配方不能直接用于前向准备。`forward_requests` 按各数据产品的实际可用时点展开范围，
日历可包含已声明的未来会话，行情只能包含已完成会话；不以假行情填补未来。

```python
prepared = PreparedObservations.from_frames(
    bars, graph, latency_seconds=0,
    frequency=definition.execution_spec.decision_clock, timezone=definition.instrument.timezone,
    auxiliary_histories=auxiliary_frames, sessions=session_frame,
    trading_sessions=certified_calendar,
)
# 由宿主分别传入观察和EC执行数据；SRT没有run_replay执行入口。
```

准备阶段认证时间和 OHLCV、构建可见性及本地槽位索引，并固定原始观察数据和延迟的摘要。
执行约束由EC及宿主单独绑定，新的观察身份不与旧回放身份混用；旧研究证据保持原样。
已确认为带时区 datetime 类型的列批量转为 Python datetime；字符串及其他时间输入保留原解析路径，
时间精度处理和无效时间拒绝保持原规则，不改变晚到语义。
身份 JSON 对原生 `datetime` 且 `tzinfo is UTC` 的值直接使用 `isoformat()`；其余类型沿用原转换，规范字节、非有限值拒绝及 Timestamp 亚微秒处理不变。
`prepared.with_graph(graph)` 共享这些不可变输入，不能改变候选声明的特征图。
辅助行情仍需显式声明；`ctx.auxiliary_histories[name]` 提供完整可见 HistoryView，保留最新柱状态、
warmup 和 max_age 检查。首版主特征图不隐式读取辅助别名，辅助指标由策略显式访问视图计算并承担相应成本。
V4主 `analysis_price`、主特征、辅助行情及历史执行报价统一为 `HFQ`。
BARS请求使用 `PriceAdjustment.BACKWARD`，SESSIONS使用 `NONE`。DFLS可提供供应商HFQ或按其
已声明合同计算HFQ，元数据保留 `adjustment_origin`；SRT不先访问RAW再换算。
HFQ不承诺派息再投资总回报，因子基准、含息方式及历史修订语义由来源元数据解释。
观察按 `AvailableDate` 加延迟裁剪，不将复权柱提前暴露。
`EquityInputBinding.request_bindings` 固定逻辑角色与完整请求；同一物理产品可绑定多个角色，身份须一致。
session 上下文通过认证日历的精确执行区间索引选择，并核验日历可见时间。

TDR宿主的 `ReplayOutcome` 返回EC的 `execution_result`、最终 `state` 和 `statistics`。
统计包含 `feature_seconds`（特征图初始化/因果列生成、主特征及辅助/session上下文）、`replay_seconds`（含启动源码装载、策略、EC及结果表构造）、
执行区间 `rows` 和实际调用 step 的 `decisions`；准备耗时应由调用方另行计时。
`source_checks` 为 0，回放不逐步重读或检查源码；`source_bytes_read` 记录本账户作用域启动时
实际读取的声明源码字节数，不表示物理磁盘 I/O 次数或磁盘吞吐。
`module_loads` 记录账户作用域的入口模块装载次数，默认且正常完整回放为 1；相对导入的辅助模块不另计次数。
缺失/零量完成柱引起的抑制区间不调用 step，仍由EC执行WAIT并记录账户状态。

owner 默认候选编号；共享基准必须传独立基准身份，不能把研究候选编号加入其计划与账本身份。
每个账户启动时读取全部声明源码，固定内存快照，只装载一次入口模块并在整个账户回放中复用。
回放运行器不重复调用候选 verify，也不进行源码身份或元数据检查；身份认证保留在 TDR 准备、候选构造和登记等原有边界。
后续相对导入同样从启动快照装载；启动后修改或删除磁盘源码不改变本次回放，下一账户启动时读取当时的声明文件。
同一账户的模块全局变量跨 step 保留，不同账户使用独立命名空间；成功、装载失败或 step 异常退出均清理命名空间及导入器。
模块全局变量不属于EC事务或 `StrategyState` 检查点。需要成交归并、失败回滚或中途恢复的策略状态仍必须通过显式状态字段表达。
`EquityDecision.from_facts` 对完全相同的普通字符串键与文本复用不可变依据对象，缓存最多 4096 项；
事实仍逐次转为原始字符串，保持输入顺序、完整强类型解释及原有校验。字符串子类沿用直接构造，不引入额外哈希或相等比较。
复杂度由可见事件索引、声明窗口、显式历史导出和状态大小共同决定；有限窗口不会自动使任意 Python 策略达到固定耗时。

本文面向策略研究员（RSCH）。安装、源码维护及包级验证见
[DEV Agent](../../docs/DEV_AGENT.md)。

SRT 是研究、回测、模拟交易及未来实盘共用的策略计算锚点。它把一个候选或冻结策略转换为
`StrategyInstance`。实例推导数据需求、认证主调方绑定的数据并执行策略计算，输出与渠道无关的执行计划。

SRT 不管理策略生命周期，不评价策略优劣，也不记录成交和账户账本。SM 管理策略身份与治理，
SE负责数值评估；EC承载历史回放、CN模拟、US模拟三个执行及账户渠道，PTE负责编排在线生命周期。

RSCH通过显式源码绑定构造`StrategyCandidate`并复用同一实现进行研究评价。正式研究运行通过
TDR/REX受管入口；候选登记、首次检验冻结及同版本发布包升级见[TDR说明](../../src/czsc_trader/README.md)。
升级生成新的内容身份并归档原包，部署和生产账户切换分别授权；版本号相同不代表运行内容相同。

## 公共门面

调用方只需要使用以下入口：

- `StrategyRuntime.describe(source, symbol=None)`：校验策略及源码绑定，返回只读
  `RuntimeDefinition`；
- `StrategyRuntime.identify(candidate, *, dependencies)`：校验候选源码和运行定义，返回
  `CandidateContentIdentity`，依赖显式使用`tuple[ImplementationDependency, ...]`；
- `StrategyRuntime.create(StrategyInit(...))`：创建一个不可变的 `StrategyInstance`；
- `StrategyInstance.calendar_request()`：返回推导计算范围所需的日历请求；
- `StrategyInstance.plan_inputs(calendar)`：基于已准备日历返回强类型`StrategyInputPlan`；
- `StrategyInstance.prepare_data(binding=...)`：只读并认证`StrategyInputBinding`指定的输入；
- `StrategyInstance.prepare_data(policy=...)`：按显式`PreparePolicy`完成日历和输入准备；
- `StrategyInstance.propose_at(point=..., history_mode=...)`：输出 `SessionProposal`，包含策略信号、
  价格参考、输入身份和冻结执行政策，不接收账户快照、不计算委托；
- `StrategyInstance.decision_points()`：返回准备窗口内的日历决策时点，供宿主逐点驱动；
- `inspect_signals()`、`inspect_price_history()`：测试和诊断使用的只读接口。

`StrategyRuntime`是实例工厂，不持有运行中的策略状态。准备数据时必须通过关键字参数`dataflows`
注入宿主配置的DFLS；纯`describe`和`identify`不需要数据入口。策略状态、计算上下文及信号缓存
归属于`StrategyInstance`，原始数据资产由DFLS的数据空间统一管理。

## 平台技术检验边界

`validate_release_package(strategy_root, release_id) -> VerifiedReleasePackage`供正式部署与隔离检验
共用。它认证实际schema 5版本、manifest、完整文件清单、运行绑定和源码闭包，返回
`release/package_sha256/runtime_binding/source_root`。该认证不授予模拟交易资格，也不生成部署回执。
`load_strategy_deployment`继续要求正式回执；共享认证按manifest声明的安全相对路径读取，
既有冻结发布文件与内容身份无需改写。

平台构造`InspectionRuntimePermit`，将run、发布、包、协议和受管临时根绑定。PTE以
`StrategyRuntime(strategy_root, inspection_permit=permit)`进入检验路径；每次描述或实例化发布
都会通过`load_inspection_deployment`重验实际包和隔离根。显式源码覆盖也必须与认证包一致。
技术许可不写成正式部署回执，普通入口不接受技术许可封套。许可不替代PTE自身的隔离账户准入。

`InspectionControl/InspectionProgress/InspectionStage`提供无宿主依赖的预算、取消和进度类型。
`ExecutionResources`是研究执行的共享资源契约，包含`max_workers`、
`native_threads_per_worker=1`和`random_seed=0`。它与`InspectionControl.max_workers`
均默认使用`max(1, os.cpu_count() * 75 // 100)`；16个逻辑核默认12个工作进程。
默认值在构造时读取本机，显式指定`max_workers`可覆盖；无法识别逻辑核数时拒绝默认构造，
要求显式提供预算。该预算表示并发上限，不是CPU使用率保证，实际并发还受独立任务数量限制。
同一执行会话及其子任务共享预算，不在嵌套阶段再次申请75%；不同顶层会话各自管理预算。
`InspectionEnvironment/ImplementationFileIdentity`记录实际执行环境；
`collect_inspection_environment(repository_root)`从当前解释器解析到的平台包源码位置采集清单和
精确依赖版本，数据仓库或隔离仓库路径不能替代执行文件身份，Git提交仅作辅助信息。
环境配置摘要覆盖固定的检验协议、渠道模型和准入模型；请求预算和场景配置在各自运行记录留证。

## 实例初始化

```python
from datetime import date
from pathlib import Path

from dataflows import Dataflows, DataSpace, ProviderConfig, PreparePolicy
from strategy_runtime import StrategyInit, StrategyRuntime, TradableWindow

# repository_root由宿主显式提供；source是已校验的候选或冻结策略。
# 正式研究通过TDR/REX受管入口执行。
flows = Dataflows(
    base_dir=repository_root,
    space=DataSpace(Path("data/research/S900")),
    providers=ProviderConfig(env_file=repository_root / ".env"),
)
runtime = StrategyRuntime(dataflows=flows)
init = StrategyInit(
    source=source,
    tradable_window=TradableWindow(date(2026, 9, 21), date(2026, 9, 21)),
    data_dir=repository_root / ".tmp/srt/S900/2026-09-21",
)
instance = runtime.create(init)
prepared = instance.prepare_data(policy=PreparePolicy.REUSE)
binding = instance.input_binding
```

初始化参数的业务语义：

- `source`：带实现身份和参数的候选，或 SM 发布的冻结版本；
- `tradable_window`：需要生成执行计划的闭区间，端点必须是`date`类型的可交易日，拒绝字符串和`datetime`；
- `data_dir`：由主调方分配的可写计算工作目录，保存输入绑定与计算上下文；原始数据存放在DFLS数据空间；
- `symbol`：仅用于冻结版本的显式标的绑定；不支持候选策略静默换标的；
- `execution_policy`：只允许在保持原策略执行策略类型不变时覆盖，用于受控复算；
- `source_root/runtime_binding`：用于平台在隔离空间加载拟冻结发布，分别使用源码根目录和
  强类型`RuntimeBinding`；候选拒绝这两项覆盖，普通部署按已认证的发布包加载。

输入范围由策略实现根据交易窗口和交易日历推导。主调方可取得具名请求，与成交回放等业务请求
合并准备；初始信号日和回看窗口仍由SRT负责计算。

## 策略实现契约

每个策略实现必须派生`StrategyImplementation`，并实现五项职责：

1. 类方法`from_parameters(parameters: ParameterSet)`：从显式参数构造同一业务实现，返回本类实例；
2. 只读`definition`：返回`StrategyDefinition`，声明参数、输入、决策、执行、能力、历史及观察契约；
3. `calendar_window(...)`：推导解析交易窗口所需的交易日历范围；
4. `derive_calculation_scope(...)`：推导信号日、初始计算日及每项输入的准确范围；
5. `calculate_history(...)`：使用已准备输入计算渠道无关的目标仓位和诊断信息。

候选和冻结版本通过同一构造方法执行；定义参数必须与输入`ParameterSet`一致。
`StrategyDefinition.observation`必填，使用`ObservationDefinition`绑定解释序列、事实及展示语义。
SRT加载器将业务定义与候选或发布身份组装为`RuntimeDefinition`，策略实现不自行构造运行身份。
支持部署时换标的的实现须显式覆盖`from_parameters_for_symbol`；默认实现明确拒绝换标的。

候选实现只从 `strategy_runtime` 顶层导入策略编写合同。稳定的编写接口包括：

- 定义合同：`CutoffRule`、`InputRequirement`、`InputContract`、`ImplementationRef`、
  `ParameterSet`、`HistoryPolicy`、`DecisionContract`、`ExecutionPolicy`、`MonitoringPolicy`、
  `RequiredCapabilities`、`StrategyDefinition`和`ObservationDefinition`；
- 跨市场对齐：`AlignmentRule`、`InputAlignment`、`AlignedInput`和
  `align_input_history`；
- 计算范围：`CalendarWindow`、`CalculationScope`、`InputRange`、
  `next_session_calendar_window`和`next_session_calculation_scope`；
- 实现与身份：`StrategyImplementation`、`StrategyCandidate`和`implementation_sha256`；
- 运行错误：`RuntimeContractError`和`RuntimeCompatibilityError`。

候选代码只从`strategy_runtime`顶层导入公共符号，不依赖`StrategyLoader`或各内部子模块。
候选由`StrategyRuntime.create(StrategyInit(...))`加载和运行。
候选编号为`C`加四位数字，例如`C0001`；完整引用包含策略ID，例如`S900-C0001`。

`StrategyCandidate`支持标准库pickle及进程spawn传输，重建时重新验证候选合同并保持嵌套参数
不可变、源码根目录和身份不变。该能力仅覆盖候选对象；调用方仍须验证自己的完整worker载荷，
并在子进程显式配置数据入口。源码绑定继续由SRT加载路径核验。

策略实现负责自身的因果滞后、特征构造、预热、状态推导和目标仓位。

跨市场或跨频率输入应在`InputRequirement.alignment`声明源时间列、源日历、决策日历、最大
陈旧天数和同日值规则，再调用`align_input_history(...)`。`STRICT_PRIOR`对每个决策时点选择
严格更早的最新源观测；`LATEST_AVAILABLE`由合同明确是否允许同日值；`EXACT`只接受同时点值。
返回的`AlignedInput.dataframe`始终携带`decision_time`、`source_time`和`staleness_days`，策略
必须保留这些审计列，禁止通过重索引后`shift(1)`替代跨市场对齐。

## 策略信号解释

`SignalPanelDefinition.explanation`声明三栏解释，使用`SignalExplanationDefinition(state_key, cases)`。
`state_key`引用已有`SignalStateDefinition`；`SignalExplanationCase.key`必须完整且唯一覆盖该状态的选项。
每个分支声明`judgment`、非空`basis`、`next_watch`及`explanation`，分别表示当前判断、依据、接下来关注
和详细说明。平台不按策略名称或数值重新推断交易原因。

正文使用`SignalText(parts)`，`parts`为纯文字和以下强类型引用的元组：

| 引用 | 来源 |
| --- | --- |
| `SeriesValueRef(series_key)` | 本次已声明数值，继承序列分组的单位与精度 |
| `GuideValueRef(series_key, guide_key)` | 本次参考线数值，继承相同单位与精度 |
| `StateValueRef(state_key)` | 本次状态选项的标签，可用于明确说明条件是否达标 |

不存在表达式求值、HTML、Markdown或脚本执行接口。文字按纯文本显示；参数阈值应通过引用填充，
不能在多份模板中手写。数值参考线应由策略当前参数或实际交易计算证据生成。示例：

```python
from strategy_runtime import (
    SignalText, SignalBasisDefinition, SignalExplanationCase,
    SignalExplanationDefinition, SeriesValueRef, GuideValueRef,
)

# 绑定到声明中的 decision 状态；该示例状态仅有 wait 一个选项。
explanation = SignalExplanationDefinition("decision", (
    SignalExplanationCase(
        "wait",
        SignalText(("暂不满足入场条件",)),
        (SignalBasisDefinition("entry", SignalText((
            "当前得分 ", SeriesValueRef("score"),
            "；入场门槛 ", GuideValueRef("score", "entry"),
        ))),),
        SignalText(("关注得分是否达到 ", GuideValueRef("score", "entry"))),
        SignalText(("得分描述模型定义的条件，不是上涨概率。",)),
    ),
))
```

`StrategyImplementationV2.observation_history(inputs, context, history)`接口不变。RSCH读取交易计算
已产生的原因码、条件结果和参数事实，返回声明所需的`obs_`字段，不能复制一套决策规则或修改交易历史。
解释采用实际命中的分支；模型入场、退出与账户成交分别表达。平台提供字段、引用和状态一致性校验；
RSCH负责金融含义、阈值边界、规则优先级及完整状态覆盖的审查。

观察声明和实现由RSCH随策略代码维护，可以沿正常继承链组织。交付时应使用实际交易分支产生的
事实验证入场、持有、各类退出、阈值边界及不可用状态；策略修改后的等价性结论也由RSCH负责。
SRT只认证新实现自身的类型、引用、源码和运行身份，不判断它是否与原实现具有相同金融逻辑。

`observe_execution_plan(definition, plan)`是运行消费者的统一入口，返回`StrategyObservation`或
`ObservationUnavailable`。它在异常隔离区外严格校验运行定义与执行计划身份；身份错误仍抛出异常。
只有之后的观察计算、解释解析和显示字段校验错误转为明确不可用，不影响已成功计算的交易计划。
`materialize_observation`保留严格抛错语义，适用于契约校验。所选解释引用`UNAVAILABLE`事实时整项观察
不可用；`INACTIVE`引用明确显示“不适用”，不替换为零。选择状态不可用、未知或缺失时不能生成解释。

解释快照`SignalExplanationSnapshot`保存`state_key`、`case_key`、已解析的三栏正文及详细说明，
`basis`为`SignalBasisSnapshot(key, text)`元组。回放消费当时快照，不用当前参数或代码重算历史文案。
带解释的声明和观察使用`strategy_observation.v4`；v2旧观察、v3旧面板仍按各自明确契约只读，
不得把新增解释塞入v3或将缺少解释的v3改标为v4。旧记录不自动补造解释，旧声明和哈希保持不变。

## 数据准备

主调方负责数据空间、取数策略及业务输入清单。SRT公开需求计划，DFLS通过`prepare`将数据写入空间，
通过`fetch(request, prepared=reference)`只读指定准备版本。三个调用场景使用相同接口。

需要把策略输入和成交输入统一准备时，对新建实例执行：

```python
from strategy_runtime import StrategyInputBinding

instance = runtime.create(init)
calendar_request = instance.calendar_request()
calendar_batch = flows.prepare((calendar_request,), policy=PreparePolicy.REUSE)
if not calendar_batch.ready:
    raise RuntimeError(calendar_batch.items)
calendar = flows.fetch(calendar_request, prepared=calendar_batch.reference)
plan = instance.plan_inputs(calendar)

# 主调方可在此合并本次运行的其他数据请求。
batch = flows.prepare(tuple(plan.requests.values()), policy=PreparePolicy.REUSE)
if not batch.ready:
    raise RuntimeError(batch.items)
binding = StrategyInputBinding(plan, batch.reference)
prepared = instance.prepare_data(binding=binding)
```

`StrategyInputPlan`包含具名请求、日历内容身份和计算日期。SRT消费绑定时重新读取其日历，
独立推导并核对整个计划；日历内容、策略身份、窗口或输入需求不同立即失败。固定哈希的本地证据
随发布包改变物理根目录时，仍读取原绑定资产；相对来源路径、来源哈希及其他请求字段必须保持一致，
绑定消费不重新打开物化后的文件。历史深度按首个信号日之前及当日的独立交易日计数，分钟条数不能
替代交易日数。

`prepare_data`必须且只能指定`binding`或`policy`之一。`policy`入口完成上述编排；`binding`入口
不访问供应商。准备成功后，实例固定使用该绑定；同一实例可以再次传入相同绑定，刷新数据则创建新实例。
`data_identity`覆盖策略身份、运行身份、窗口和输入内容。成功只表示声明输入完整可用。

`StrategyInputBinding.to_dict()`和`from_mapping()`供业务清单持久化及跨进程传递。重放时宿主打开
原数据空间、注入DFLS，再显式传入已保存绑定；资产缺失即失败。业务方负责保留被引用的资产。

SRT工作目录只追加可校验的绑定及计算上下文，不另存原始行情CSV，也不按目录或日期自动选择旧版本。
历史文件保留原样，新接口不读取旧准备格式。数据空间及资产管理见[DFLS说明](../dataflows/README.md)。

## 信号历史语义

`SignalHistoryMode`是公共枚举，接口拒绝同名字符串。

| 模式 | 计算语义 | 默认入口 |
| --- | --- | --- |
| `CONTINUOUS` | 调用`calculate_history`，使用完整计算范围，延续预热阶段状态 | `propose_at(..., history_mode=SignalHistoryMode.CONTINUOUS)` |
| `WINDOW` | 调用`calculate_window_history`，按窗口信号日期计算 | `inspect_signals(history_mode=SignalHistoryMode.WINDOW)`；历史宿主显式使用此模式 |

策略可覆盖`calculate_window_history`定义窗口初始化行为；基类实现将窗口信号日期传给`calculate_history`。
比较逐日计划与窗口回放时，调用方必须显式对齐历史模式。两类历史分别缓存，诊断接口返回副本。
历史必须使用有序且唯一的`DatetimeIndex`并覆盖所需日期；窗口历史日期必须精确匹配。
逐日计划按有序历史的位置读取当前及前一期目标，避免每天移动完整目标序列；第一期仍以前值0处理，
策略显式提供的动作保持优先。历史计算入口和诊断输出的必要隔离保留，避免策略修改输入污染其他模式或实例。
`target_position`必须为有限数值且位于策略声明的仓位边界内，违规时抛出`RuntimeContractError`。

## 执行计划

`propose_at(...)` 只计算目标及信号证据。PTE/TDR 将 `SessionProposal` 的显式字段与权威
账户快照分别投影到 EC，调用 `execution_channels.planning.session.plan_session_decision`。
订单数量、委托类型、委托价、资金预占及执行生命周期属于 EC。SRT 不导入 EC。
旧 `plan_at`、`run_window` 和本地执行规划入口已删除。

`TradingPoint.trading_date`必须为`date`，`calculation_time`必须是带时区的`datetime`。
EC 的计划保留策略、信号、计划和输入身份、目标数量、费用、资金模式及订单依赖等业务事实。
以下说明为策略声明与 EC 消费之间的业务语义，不表示 SRT 执行这些规则。

`FROZEN_RULE`的目标仓位与资金模式须配套声明：

| `capital.mode` | `target_scope` | 仓位语义 |
| --- | --- | --- |
| `full_available_cash` / `available_cash_fraction` | `entry_cycle` | 仅接受0/1目标；按既有开仓周期目标份额买入或补买，0表示清仓 |
| `target_equity_fraction` | `decision` | 接受有限的0至1目标比例；每次决策按当前实际现金与持仓重新计算目标份额，支持加仓、部分减仓与清仓 |
| `signal_cash_fraction` | `entry_cycle` | 策略每次开仓指定可用现金比例；采纳计划时锁定预算和目标份额，后续仅按剩余预算补买，退出结清后释放 |

多档位模式须显式设置`allocation_fraction=1`，例如：

```python
capital = {
    "mode": "target_equity_fraction",
    "target_scope": "decision",
    "allocation_fraction": 1.0,
    "fee_rate": 0.001,
}
```

设可用现金为C、实际份额为Q、同账户价格口径的信号日执行参考价为P、目标比例为w、整手单位为L，
目标份额为`floor((C + Q * P) * w / (P * L)) * L`。买入数量另受委托价含费现金上限限制；
减仓只卖出实际份额与目标份额的差额。比例不变时，价格变化也可能触发再平衡。
费用、整手取整、未成交及次日成交价格变化均可能使实际仓位比例偏离信号目标；目标比例不保证精确成交比例。
该模式不沿用上次开仓周期目标来限制新目标。非法比例或资金模式组合明确失败。

### 信号指定周期投入比例

使用`DecisionContract("CYCLE_TARGET", 0., 1., "NEXT_SESSION")`，资金声明为：

```python
capital = {
    "mode": "signal_cash_fraction",
    "target_scope": "entry_cycle",
    "fee_rate": 0.001,
}
```

该声明禁止静态`allocation_fraction`。策略历史须同时输出二元`target_position`与
`entry_allocation_fraction`：正目标必须给出有限的`(0, 1]`比例；零目标的比例为空值。
SRT将其校验为公开强类型`CycleTarget(active, entry_fraction)`。比例不能从观察/诊断字段推断。
固定比例对照也通过该列明确输出常数，从而在同一资金契约下比较。

EC 订单规划为纯计算。首份开仓计划被渠道账户采纳后，
`ExecutionState.entry_cycle`保存`EntryCycleState`：周期及开仓信号身份、分配比例、
含买入费用的现金预算、目标份额、实际累计买入成本及`ACTIVE/EXITING`阶段。
其数量与`cycle_target_quantity`一致；新模式不能从旧目标数量或已有持仓猜测预算。
`EntryCycleState.to_dict()/from_dict()`使用显式字段及十进制字符串。

首次预算为可用现金乘信号比例，目标份额按限价、费用和整手规则向下取整。
后续补买同时受剩余目标份额、剩余预算及实际可用现金限制，不再次乘开仓比例。
日内价格变化、持有期间的新比例都不重设该周期的预算或目标，也不触发每日再平衡。
实际买入成本按确认成交和费用累计；异常实际费用导致超预算时保留事实，剩余可买预算为零。

`ExecutionPlan`明确携带`cycle_target`、`entry_cycle_before`、`entry_cycle_after`和
`cycle_status`。后者为`OPEN/HOLD/EXIT/IDLE/INSUFFICIENT_LOT/BUDGET_LIMIT`，
表达周期计划结果，不表示订单已成交。预算不足一手时不建立周期；需要退出时进入
`EXITING`，即使随后收到正目标也继续退出。持仓归零且相关委托终结后由宿主释放周期。
未知委托/成交状态不允许推断为已结清。计划采纳验证旧状态，成交增量更新新状态，二者均须幂等。

信号身份包含当日`CycleTarget`，计划身份包含前后周期事实、状态、实际可用现金和费用率。相同比例的不同周期、
相同目标但不同预算的计划不可混用。新模式字段缺失、旧状态混入或预算/份额越界明确失败。
EC `session_contracts.validate_entry_cycle_plan_facts(...)`用于计划与账户采纳的纯校验，
显式接收类型化目标、前后周期、状态、仓位/目标数量、比例/现金/费用、信号身份及订单。
它验证唯一合法阶段转移、开仓/补买数量、预算及订单方向，不修改账户，也不代替宿主核验
账户归属、状态版本和未终结委托。`CYCLE_TARGET`与`signal_cash_fraction`必须双向配套声明。
现有固定比例周期与权益再平衡模式维持各自业务语义；新模式的预算上限使其补买路径可能与
旧固定比例模式不同，研究对照须统一资金契约，不能假定逐笔等价。

执行结果必须返回`ExecutionOutcome`：`status`显式使用`ExecutionOutcomeStatus.SETTLED`或
`FAILED`，`portfolio`和`state`分别使用`PortfolioSnapshot`和`ExecutionState`，
`plan_identity`必须对应当前计划。`SETTLED`表示执行已完成并对账，可以包含未成交订单；
成交情况仍由订单与成交明细表达。

历史宿主按 `decision_points()` 顺序取得账户快照，调用 `propose_at(..., history_mode=WINDOW)`，
再交给 EC 规划并执行。PTE 使用 `CONTINUOUS` 信号历史与同一 EC 规划路径，
由自身调度事务驱动，渠道按实际富途回报记账。能力不匹配、错误计划身份或非完成结果必须明确失败。

## 身份与冻结版本

候选`CandidateContentIdentity`包含`content_sha256/source_sha256/dependency_sha256`。
内容身份覆盖参数、输入、决策、执行、监控、能力、历史模式、交易标的、源码闭包、依赖和
扩展载荷，排除机器绝对路径及候选编号。内容相同的不同编号仍有各自登记键；身份计算不写SM。

运行身份由以下内容共同决定：

- SM 冻结版本的 `release_hash`；
- 策略实现及其声明源码闭包的 `source_sha256`；
- 参数身份和完整运行定义。

三者形成`runtime_sha256`。`RuntimeDefinition`只接受schema 3，按完整运行定义及观察定义计算身份。
源码、资源文件或绑定发生变化时，须通过获准的首次冻结或同版本升级入口形成新发布，不能直接修改
当前包后继续使用旧身份。原包及历史证据保持不可变；加载时任何哈希不一致都会失败。

新增多档位资金模式不会自动改变既有冻结策略的执行定义。启用该模式须由新实现显式声明，
由责任方完成适用验证并按授权形成新发布身份。PTE消费该模式前也须升级到支持该资金契约的版本，
旧PTE会拒绝未知资金模式。现有发布是否可用仍以其身份、加载及相应执行验证为准。

`RuntimeBindingSpec`使用schema 2，绑定`source_files/implementation_sha256/install_files/observation_sha256`；
`RuntimeBinding`再绑定发布ID和哈希。平台从候选定义生成绑定，加载时核对观察定义哈希。
SRT物化版本化观察事实；新解释使用`strategy_observation.v4`，旧v2/v3记录按其原合同读取。
TDR和PTE通过共享图表组件渲染回测及前瞻图，冻结包不绑定策略绘图代码。

同版本升级由TDR的`prepare_frozen_runtime_upgrade`和`apply_frozen_runtime_upgrade`组织。
输入为强类型`StrategyCandidate`或原生V4的`EquityStrategyCandidate`，不强制先登记候选或取得技术检验PASS；
SRT负责校验源码闭包、独立声明的数据资源、运行绑定和观察身份。首次冻结与同版本升级共用材料构建规则。
数据资源纳入`install_files`及发布清单，Python源码哈希仍只覆盖`source_files`。
TDR归档旧包、授权与验证材料并记录提交事实，不裁决研究结论。升级同步已有本地安装记录的精确哈希，
但`COMMITTED`不授予PTE资格、不修改生产账户；新发布哈希的准入、部署及账户改绑另行处理。

冻结版本的可用性以当前治理事实和TDR `strategy_info` API查询为准，不以本说明中的历史版本清单判断。

`StrategyRelease.from_mapping`只接受显式整数`schema_version=5`；旧版本、缺失、
布尔值、字符串或未知版本立即失败。发布记录保存来源实验、候选编号和固定策略载荷；研究检验、
批准与冻结日志独立保存。部署加载核对版本、发布包、运行绑定及部署凭据哈希，不读取研究日志。
`strategies/deployments/` 根目录的凭据组成当前发布集合；`deployments/history/` 保存退出集合的
凭据原件，冻结包、版本与资格历史继续保留。`deployment_inventory` 返回当前集合，同时核验
历史凭据及其冻结文件的完整性；历史包不解析为当前策略运行合同。两处出现同一版本会明确报错。
`load_strategy_deployment` 拒绝加载历史集合，不因保留凭据而授予执行能力。
TDR技术检验可以在隔离空间验证拟冻结发布包，检验通过不等于已冻结或已部署。
历史发布原件保留；完整性核验不代表原合同重放或研究结论复验，平台不承诺旧包在当前运行时执行；升级须单独授权。

## 既有V2冻结／PTE区间决策

`ResearchExecutionSpec`、`EquityCandidate` 和 `EquityStrategyInstance` 提供显式市场与时间合同的研究规划。
原 A 股策略及冻结运行时不变。输入、支持范围及因果时序见[TDR美股研究接口](../../src/czsc_trader/README.md#us-equity-research)。

以下说明既有 V2 冻结／PTE 的历史合同。新账户研究使用 V5。

### 冻结V2定义与加载

本节说明旧包的只读解析格式；当前 TDR/PTE 账户执行要求显式迁移到 V5。旧定义使用
`EquityStrategyDefinition`：标的、执行合同、预热、`module:function` 入口、相对源码清单、
`equity_source_hash` 源码闭包哈希、有限 JSON 参数及精确 `ImplementationDependency`。
`definition.to_dict()/from_dict()` 可序列化；`definition.content_identity` 不依赖机器路径和候选名称。
本地源码采用相对导入并纳入清单，外部导入须有已安装且版本一致的声明依赖。

函数 `decide(context: EquityDecisionContext) -> EquityDecision` 接收因果历史、不可变参数、
交易点和权威账户快照，返回整数 0/1 目标及非空 `reason`。每次决策使用独立模块命名空间，
不以模块全局变量保存跨决策状态。账户提供周期进入时间、成本和反馈来源；区间成交时点不解释为逐笔时点。
`StrategyRuntime.identify/create/describe` 支持正式候选；加载、登记和运行前认证源码与依赖。
`EquityInputBinding` 绑定三类准备产品的内容身份、执行合同和预热，可序列化供回放复用。

声明 `auxiliary_inputs` 或 `session_context` 时，`build_equity_decision_context` 按决策时点
构造辅助行情与当前交易会话；直接调用候选 `decide` 也重新检查这些输入。辅助行情按完成时间和
可得时间共同截取，检查预热、最大年龄、OHLCV、金额和最新观察状态；传入策略的是独立副本。
日历仍须整体满足类型、顺序、唯一性及表与会话一致性，30分钟日历还要求所有时段完整整除。
当前执行区间必须精确属于唯一会话；半日市、时区变化及分段休市不能通过推测补齐。
上下文计算的性能优化不改变上述拒绝条件，不缓存调用方的可变行情，也不改变历史证据身份。

正式美股定义还固定 `parameter_schema_json`（类型、可选上下界或枚举）、`feedback_mode`
及 `analysis_price=RAW`。未显式提供参数 schema 时以初始参数的实际类型建立不可变类型声明；
后续参数变更仍须满足同一 schema。MARKET_INTENT 不向策略暴露账户快照。
`CONFIRMED_EXECUTION` 仅提供原有持仓反馈；需要最近一次真实完成周期的定义须显式声明
`CONFIRMED_CLOSED_CYCLE_V1`，该声明进入内容身份。新模式要求
`EquityPortfolio.closed_cycle_feedback: EquityClosedCycleFeedback`：外层 `None` 表示执行器没有该能力，
运行时明确拒绝；`latest=None` 表示能力可用但尚无完成周期。`latest` 为不可变 `EquityClosedCycle`，
记录周期标识、真实买入和清仓的成交区间、原始买入数量、含买入费的总成本及退出决策观察截止时间。
区间统一为 UTC，满足 `entry_interval.end <= exit_observed_through <= exit_interval.start`；
退出区间完成且退出观察范围不超过当次决策观察范围后，策略才可消费该事实。直接调用 `decide` 同样校验。
该事实不包含止损原因或止损线；策略用当时可见行情和参数自行重建条件。旧模式不向策略暴露新增周期事实。
正式 `EquityDecision` 必须包含共享 `SignalExplanationSnapshot`，其 target 状态与 flat/long 分支
必须匹配；可用 `EquityDecision.from_facts(..., facts={...}, next_watch=...)` 从当次条件／参数
建立结构化依据。解释进入计划及账户证据；平台核验结构和状态，金融解释由 RSCH 负责。

### 显式行情缺口研究口径

DFLS 的 `UsEquityBarPolicy` 在美股行情上标记 `BarStatus`。运行窗口只向策略传递已完成、已可得的
`OBSERVED` 行，不传入缺失、零量行或执行阻断标记。预热按有效观察数计算；不足时明确失败。
如果最新已可得行情为 `MISSING` 或 `ZERO_VOLUME`，平台不调用策略，记录
`signal_status=SUPPRESSED_UNOBSERVED_BAR`、`side=WAIT` 的零数量计划；该计划没有策略解释，
不代表策略改变目标，原持仓保持。新的有效行情完成后恢复调用。正常调用标记为 `EVALUATED`。

当前执行区间的行情缺口或已知中断只交给执行器判断成交，不能据此提前撤销区间开始时的决策。
因此缺口首段可能存在有效下单尝试，但最终未成交；平台保留该尝试及失败原因。
未显式启用政策的严格数据路径及原 A 股运行路径不变。
直接调用 `propose` 时也过滤历史缺失、零量行；最新观察无效则明确拒绝生成信号。
窗口中的自动等待由执行宿主负责，调用方不能把缺失行情直接交给策略。
