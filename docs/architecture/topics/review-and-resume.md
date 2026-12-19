<a id="review-and-resume"></a>

# 评审与恢复

> **状态：** 已实现评审与恢复。Assembly 内部质量迭代及相应的模型故障恢复暂缓。
>
> **阅读场景：** 修改人工门禁、决策持久化、审批绑定、恢复校验或评审后路由。
>
> **来源：** 阶段拥有的不可变评审请求与紧凑阻塞 checkpoint。
>
> **下游：** [运行时编排](runtime-orchestration.md)、新参数尝试、资源采纳或终态失败。
>
> **依赖契约：** [运行数据](../reference/data-contract.md)、[执行生命周期](../reference/execution-lifecycle.md)、[阶段契约](../reference/stage-contracts.md)。
>
> **代码依据：** `app/review/gates.py`、`app/review/persistence.py`、`app/review/approval.py`、`app/review/recommender.py`、`app/llm/recommender.py`、`app/llm/json_response.py`、`app/control/resume_transaction.py`、`app/control/inspection.py`、`app/control/terminal.py`、`app/control/resume.py`。

<a id="durable-gate-model"></a>

## 持久门禁模型

评审门禁是四状态持久协议：

1. `awaiting_decision`：阶段已发布不可变评审请求产物，checkpoint 仅携带有界中断游标，含请求引用、哈希、`workflow_step_id`、阶段、门禁和绑定。
2. `decision_committed`：规范化的 `ResumeReviewRequest` 已作为该精确请求身份的不可变评审意图写入。
3. `application_prepared`：门禁已准备并发布类型化评审应用产物，包含已验证的决策产物与必需引用。
4. `applied`：存在已验证决策，且重读 checkpoint 能证明同一已验证应用引用已投影，或证明绑定的 `review_applied` 事件记录了已完成的 checkpoint 转换。若 checkpoint 有证明但事件缺失，恢复必须在图继续前补写 `review_applied`。

展示给人的提示是请求投影，不是恢复权威。checkpoint 不得嵌入完整请求、意图、决策或应用正文；Ledger 事件也不得替代这些产物。

阶段名不是评审身份：冻结计划可多次包含同一阶段。每个评审请求、决策、Ledger 事件与评审路径都绑定当前 occurrence 的 `workflow_step_id`；请求和决策产物位于 `artifacts/steps/<workflow_step_id>/<stage>/reviews/`。恢复拒绝 occurrence 与当前冻结工作流步骤不匹配的请求。

分离检查遵循同一权威边界。冻结工作流输入缺失、无效或与请求的阶段/occurrence 不一致时，可暴露原始 Ledger 请求用于诊断，但必须隐藏当前 occurrence、活动中断、决策要求和可执行评审下一步。未经验证的 Ledger 投影不能授权恢复。

可选 LLM 评审推荐器通过共享 `StructuredRecommender` 调用和解析模型。提供方边界只接受非空字符串或提供方文本块列表，不把任意对象转成看似模型输出的字符串。移除 Markdown 围栏和仅接受 JSON 对象的解析使用共享 `parse_json_object` 契约。Review 保留响应格式绑定兼容处理、`RecommendationError` 分类、会话/阶段/允许决策校验及推荐持久化职责，不维护另一套提供方内容提取器。

附着状态与分离产物检查均通过 `_review_request_decision_context` 投影已验证评审请求。载荷、绑定、阶段、工作流步骤、门禁和请求身份必须一致。两者保留独立信任检查：附着检查验证活动中断和冻结 occurrence；分离检查在投影前验证索引不可变引用及 Ledger 绑定请求身份。

评审注册表集中拥有门禁声明、允许决策、occurrence 校验、类型化 prepare/apply 分发和时序元数据。外部恢复 DTO 是唯一严格的 `ResumeReviewRequest`，decision 字段为字符串。规范化只验证提案，不写入；prepare 拥有门禁专属持久决策/证据创建；验证后 apply 是将注册类型化应用投影到 checkpoint 的纯函数。参数批准、Assembly 采纳、Hi-C 采纳和 T2T 采纳因此仍拥有不同门禁词汇与效果，入口不另设 apply 路径。

<a id="foreground-review-policy"></a>

## 前台评审策略

[运行数据契约](../reference/data-contract.md#review-wait-policy)统一定义等待值、终端要求和各门禁的零等待动作。冻结策略写入不可变请求。执行器根据注册表和请求判断是否可自动推进，正数倒计时允许回车接管。自动决定与人工决定都进入同一持久事务。

倒计时只存在于原前台进程。中断后，`review` 或 `resume` 从持久请求继续，不根据经过的时间补做自动决定。AutoHiC 没有可采纳结果时，按[人工交接](autohic.md#adoption-and-retries)处理。

基本有效性包括产物存在、哈希和来源绑定，以及组装 FASTA 非空、序列合法、标识不重复。执行失败、输出损坏或推荐错误不得记为成功沿用输入。

最终 QUAST 与比较评估共用表结构校验；最终报告还检查基本组装指标、数值及单候选列。BUSCO 检查必要计数、百分比及计数自洽。合法缺测值保持缺测；损坏报告进入 collect 失败，不能标记为 available。Dedup 在发布候选前检查 FASTA 格式、字母表和标识唯一性。

自动规则以 `decided_by=auto_rule` 记录动作，保留原输入、候选、尝试历史和评估。修改等待配置不会改写已暂停或终止的会话。

LLM 的最终复核建议写入 notes，不能提交为终止决策；提示词不得要求它生成显式人工停止动作。非零等待路径遇到旧 `stop_human_review` 建议时保留暂停点供人工处理；只有显式人工停止可以将该审查终止。

<a id="parameter-approval-timeout-behavior"></a>

## 参数审批超时行为

只有参数推荐已解析、验证、持久化到完整性根目录下并绑定到不可变 `parameter_approval` 请求后才开始倒计时。它只能解决该精确推荐，不能生成、编辑、合并或替换参数。精确计时数值契约留在运行数据参考中。

一个共享超时请求规范化器强制 `decision=approve_parameters` 和 `decided_by=auto_rule`，补充审计元数据。它不改变状态或持久应用；公共意图/应用协议随后委托注册阶段门禁完成准备和验证后的纯 apply。只有 Assembly 和 AutoHiC 注册此参数审批门。T2T 顾问使用 `finishing_recommendation`，确定性基线不打开参数审批门。

自动决策绑定不可变评审请求与推荐哈希，并记录前台倒计时来源、配置秒数和实际经过秒数。已认领门禁仍是人工决策。若自动规范化或事务准备在意图提交前失败，零等待运行报错退出并保留 checkpoint；非零等待且持久 checkpoint 仍可验证为 `blocked_human` 时，同一前台终端返回人工评审。已提交意图只能恢复，不能人工替换。请求、证据、checkpoint 或 occurrence 完整性损坏时必须拒绝，不伪造审批。

<a id="resume-validation"></a>

## 恢复校验

更改状态前，恢复重载当前 checkpoint，验证会话、工作流步骤身份、阶段、门禁、请求 ID 和哈希、决策词汇、manifest 身份及推荐/尝试绑定。缺失、过期、跨会话、冲突或已消费输入都拒绝。相同不可变字节的重复发布幂等，但不授权再次应用已消费门禁。

恢复不使用前次前台调用已过去的墙钟时间。它等待提供的人工决策（交互 `review` 或已验证决策文件），不把持久阻塞转为自动批准。只有恢复事务的可信来源和哈希绑定倒计时元数据识别当前 `foreground_countdown` 时，才接受倒计时触发的自动决策。决策来源和理由仍来自门禁 resolver（`llm_provisional` 或 `auto_rule`）；即使决策文件自称自动超时，人工 `review`/`resume` 来源也不能冒充。

恢复流程如下：

```text
获取活动 FrozenExecutionLease
  -> 读取 checkpoint 并投影共享评审状态
  -> 仅在 awaiting_decision 时规范化传入提案
  -> 持久化不可变意图
  -> gate prepare 创建类型化决策/证据效果
  -> 持久化并验证不可变应用
  -> 验证后的 gate apply 返回纯紧凑状态更新
  -> graph.update_state(..., as_node="<评审所属阶段>_stage")
  -> 重读 checkpoint 并证明应用已落入 checkpoint
  -> record_review_applied
  -> graph.invoke(None, ...)
  -> 到达终态时完成权威终态单例
  -> 记录恢复完成或失败
```

这是跨产物、Ledger 和 SQLite checkpoint 操作的幂等感知 saga，不是跨存储 ACID 事务。每个持久步骤都支持回放并验证前序证据。共享状态投影是恢复决策点：后续 `request=None` 调用恢复已提交或已准备应用的意图；只有 `awaiting_decision` 允许替换决策。

恢复更新必须显式归属于评审所属阶段节点，使其后续边返回 `route_controller`，由控制器结算已完成步骤并初始化下一步骤。阻塞运行的最后写入节点是 `route_controller`；让 LangGraph 自动推断恢复更新的节点会绕过控制器，直接调度尚未进入的下一阶段。

<a id="decision-effects"></a>

## 决策效果

决策可批准参数、接受/拒绝生物学候选、保留旧资源、授权有界重试或停止；不得静默创建未注册方法或绕过冻结尝试边界。

终态完成或失败可触发报告生成与 checkpoint 压缩。不可变评审请求、决策、执行证据及已采纳生物学产物独立于 checkpoint 历史保留。

<a id="assembly-quality-retry"></a>

## Assembly 内部质量迭代与单次审批（暂缓）

[Assembly 的尝试预算](../reference/stage-contracts.md#assembly-attempt-budget)决定是否启动内部评估。多轮模式在当前 Assembly 步骤内完成比较和采纳，随后向 Dedup 等下游交付一个候选。独立的 [Assembly Review](../reference/stage-contracts.md#6-assembly-review) 仍评审计划指定的产物。

**每轮评估后最多调用两次模型，用户只处理一个决定。** 首次方法确认和初始参数审批沿用既有流程。每产生一个新候选，内部 QUAST 成功后按下列顺序处理。

1. **Reviewer 选出当前最佳候选，判断是否值得继续。** 独立请求包含各轮 QUAST 指标、实际参数、可用的 QC、Genome Survey、物种先验及剩余额度。输出候选 ID、比较依据、证据缺口和停止或继续的理由。达到上限仍要选择候选，此时只允许停止。
2. **仅在决定继续时调用参数顾问。** 复用 [Assembly 参数推荐器](../reference/parameter-recommendation.md)，用结构化诊断、历史参数和选定方法的目录单独构建请求。输出下一轮的参数映射、依据和预期改善。系统按冻结输入与默认值解析后比较所有历史质量轮的有效参数，忽略输出路径等运行差异。等价提案结束迭代，转为采纳当前最佳候选。
3. **一次展示并审批。** 复用 Decision Brief 和持久评审事务。若继续，同一请求绑定诊断、当前最佳候选、参数差异、预期收益和剩余额度，批准后才执行下一轮。若停止，只审批候选采纳。系统验证候选来源、产物完整性、参数合法性、执行授权及预算。允许选择任一有效历史候选。

此处的 Reviewer 是拟议的 Assembly 内部质量判断组件，与独立的 Assembly Review 阶段分开。多轮模式拟在进入门禁前完成质量判断，门禁本身沿用[前台等待策略](../reference/data-contract.md#review-wait-policy)。下表只描述暂缓方案，不改变已实现门禁的错误处理。

### 暂缓方案的中断与恢复

| 中断位置 | 继续方式 |
|---|---|
| 模型调用失败或响应无效 | 拟保留内部模型调用的恢复点，零等待时也不跳过失败调用。修复后只重试失败的模型调用。参数顾问失败时沿用已成功的 Reviewer 结论。保留失败记录，为显式重试分配新调用身份。 |
| 人工审批中断 | 从原请求恢复，复用已保存的模型结果，按已提交意图继续。 |
| 组装失败且重试额度耗尽 | 有有效候选时按等待策略采纳历史结果，零等待采用已有有效选择。没有有效候选时阶段失败。 |
| 内部 QUAST 失败 | 仅重试评估一次。仍失败则停止优化，标明缺测，按等待策略处理已验证的组装。缺测候选不得参与自动质量排名，只有一个有效候选时可保留并标记未评估。 |

每次模型调用独立保存请求、响应和解析结果，checkpoint 保留恢复位置及证据引用。沿用[恢复校验](#resume-validation)与已完成执行的回放机制，避免重复运行成功的组装或评估。恢复时沿用原尝试记录核算额度。[验收场景](../reference/conformance.md#assembly-loop-acceptance)
