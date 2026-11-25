# S019-v1 同版本性能升级与交易等价性

本地发布包原地升级已完成。使用 V5 的最新记录读取与同可见窗口纯特征复用。沿用 S019-v1 的交易规则、参数、执行时点、取数窗口、解释、状态结构与版本号。 新发布身份资格为 `RESEARCH`。

原发布指纹 `d8c48dee1414cde2011bb7d0c8e80724853221854760d4fcabc36383ce011fa9`。新发布指纹 `2dfad85ed2ecdc91b70e10ffc64c99e5cfd2dde870df76f973689357110b4aac`。运行候选 `C9998`。

## 历史账户对照

2024-01-02 至 2026-10-30，711 个交易日，四账户共 36,828 次决策。初始资金每账户 100,000 美元，费率 0.1% 或 0.2%，固定四个物理核。对发布源身份及其派生的标识做一致重命名后，决策、计划、订单、成交、账户流水、估值、回合、指标、信号解释和取数凭证逐表一致。本轮原版用时 42.86 秒，优化版 24.68 秒。

## 隔离 PTE 与决策解释

五个场景均通过，核对 8 次决策、2 笔订单及 3 笔成交，并核对账户、持仓状态和重启续算。实际渲染的前瞻图解释通过核验。开盘等待的目标为 0%，入场显示 56.60% 目标和两笔合计 610 股的成交，持有延续 56.60% 且无对应下单，达到五个交易日持有期限后目标清仓并成交 610 股。到期未提交、提交状态不确定及渠道拒绝样例保留原信号解释，执行状态和成交记录按渠道事实展示。对账阻断场景在决策前拦截，无可展示的策略决策。生产生效需单独授权。

[升级回执](../../../../strategies/revisions/S019-v1/d8c48dee1414cde2011bb7d0c8e80724853221854760d4fcabc36383ce011fa9/upgrade_receipt.json)

- [user-upgrade-instruction](../../assets/evidence/EX058_20261125/316588a60adc7ef4adf5a50cfd1cbf6086999ad2a4a3d6528d75ce786eb90107.json)
- [history-proof](../../assets/evidence/EX058_20261125/0159bf73ae28e6e7510c0053a74a4d17524ba87e5443002eff54397f92479b55.json)
- [isolated](../../assets/evidence/EX058_20261125/85b4b3bbc65399b483cd144bbd5d308786ac629f7359611df09eea9330fec1c8.json)
- [chart-review](../../assets/evidence/EX058_20261125/09b009680dcd005116904ee05d681cc66c227078ac195bc26c0c694f7ce324d6.json)
- [isolated-original](../../assets/evidence/EX058_20261125/8463328d2a685920d9b0a81d86ea9bd9a7fd1250ff93548894149bdd7f029bba.json)
- [isolated-candidate](../../assets/evidence/EX058_20261125/da0fa6b2cad8faa1013e55cd10bdffbf39d2762d387bc54d19bc91261b2168c6.json)
- [forward-chart-wait](../../assets/evidence/EX058_20261125/5b3a329cdea063f40b25ecd17fec131b276f11462a4aa76454fa7ba02da4493d.png)
- [forward-chart-entry](../../assets/evidence/EX058_20261125/04e57c7d67b5dc07a3654a944e2b5880a492ac4c9cea3ad364f3796bf945c557.png)
- [forward-chart-hold](../../assets/evidence/EX058_20261125/038f2bdce0cb324e9704914c270138912a91b3d39e42866e4ea65b5c7a729628.png)
- [forward-chart-exit](../../assets/evidence/EX058_20261125/a1dd07c42c524eb5d14e7146ef1c4df56a1e7f6c58abfddcd0542dc4ded20b7e.png)
