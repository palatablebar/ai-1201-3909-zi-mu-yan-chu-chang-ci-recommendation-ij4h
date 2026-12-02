# 字幕演出场次推荐接口契约

## 请求与状态

`at`、`starts`、`ends` 使用同一时钟的整数秒，区间包含开始、不包含结束。`region` 与 `roles` 由运营入口提供。`actor` 表示业务主体，`request_id` 是一次决定的幂等键，在同一个激活代际内必须绑定相同请求体。

同一激活代际内，相同 `request_id` 只要 `at` 或任何请求条件不同，裁决入口立即返回 409 `REUSED_REQUEST_ID`，已存回执（含响应体与 `at`）保持不改写；原条件的重复调用仍回放原回执。代际变化后同一请求号允许按新状态重新求值。

不带 `request_id`、或换用新请求号的短时刷新属于新决定，必须完整重算，不得回放旧回执。系统按“除 `at`、`request_id`、`cursor` 外的请求条件指纹 + 300 秒短窗”把这些刷新关联为同一条重试链（`decisions.chain`/`chain_seq`）：链首以自身 run 为链号，相邻刷新与最近同条件决定的时刻差不超过 300 秒即入链，超过短窗则另起新链。重试链只用于漏斗去重与审计关联，不改变幂等冲突规则。

`records[]` 是登记的完整修订，含 `key`、`revision`、`title`、`body`、有效区间、敏感角色、展示分组、标签、分面和业务属性。删除写入 `remove[]`，元素只需业务键和新修订号。发版、回滚和实时冻结均比较 `expected_epoch`。固定 `version` 标识内容版本，`epoch` 则在激活内容版本或实时冻结变化时前进。

## 决策

- 匹配现场或公开发放许可的版本与角色，并计算最迟可领时间。
- 最长词典匹配保留字符跨度，候选按二元片段覆盖和近似短语排序。
- 兼容百分比与带置信度的新格式，使用过去的核验数据保守兜底。在线得分是候选相关性与信号权重之积。`signals.origins` 声明各信号来源及退化原因计数。
- 核验步行通道和字幕视角并投影遮挡平面。通过的条目在 `operator_check` 证据中附带该场景的计算结果。
- 按分数和修订号稳定排序，翻页游标绑定代际与请求身份。候选分数必须有限，`selection_metrics` 来自当前可见集合及最终展示条目。
- 请求时钟跨过最迟领票/截票边界（`MISSED_RELEASE_CUTOFF`）或场次有效区间右端（`OUTSIDE_VALIDITY`，右端闭区间外）时，新请求重算并把该场淘汰；预测观测超过 `signal.history` 即 `EXPIRED_SIGNAL`，按既有核验备份/保守基线降级并在信号来源计数。每次决定的 `freshness` 块列出 `eliminated`、`boundary_eliminated`、`downgraded` 与 `forecast_expired`，作为淘汰或降级的可审计证据。

## 漏斗与重试隔离

`POST /funnel`（CLI `funnel` 子命令）接受 `at` 与可选 `epoch`，对 300/1800/3600 秒滚动窗口返回原始 `observed`、`failed`、`error_rate`（按 `outcomes` 行，审计口径不变），并追加短窗重试隔离结果：`retry_window_seconds`、`retry_chains`、`logical_observed`、`logical_failed`、`logical_error_rate`、`retry_observations` 以及 `isolated.by_route`。每条重试链按终端结果（窗口内最晚一条 outcome 的 `failed`）计为一个逻辑尝试；原始重试行仍保留在原始计数与 `isolated` 明细中。

## 返回状态

- `ready` 返回可执行的条目，`no_match` 返回空列表和解释字段。
- 发布回执中的 `rejected` 标识未进入状态的坏行，歧义变更与陈旧输入分别返回 422 与 409。
- 不可见的条目由后台在召回前排除。实时冻结在回滚时继续生效。已提交的决定可以通过原来相同条件重试（回放同一回执），当前登记代际变化后使用新状态重新求值。同代际同 `request_id` 换时刻或条件返回 409 `REUSED_REQUEST_ID`，原回执不被改写；跨截票窗或预测过期的新请求重算并淘汰/降级对应场次，短窗刷新在漏斗中按重试链隔离。

## 本地样本

`register.json` 初始化在班记录以及策略，`request.json` 重放带听障字幕偏好和替代剧名的订座搜索，`late_changes.json` 同时携带修订、撤回和期限上下界颠倒的坏行。`hold.json` 适合交接时临时冻结备用项。
