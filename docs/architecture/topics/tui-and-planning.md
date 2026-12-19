<a id="tui-and-planning"></a>

# TUI 与规划

> **状态：** TUI 采集与共享启动已实现。同机 Coding Agent 可通过公开 CLI 只读规划，独立模型验收仍待完成。
>
> **阅读场景：** 修改对话输入采集、计划草稿、整次运行冻结或草稿恢复。
>
> **输入：** 操作者目标文本、确认的样本事实、描述符导出的方法目录，以及人工维护或由可选 [bootstrap 助手](bootstrap.md)维护的机器配置。
>
> **权威：** 冻结 RunConfig 拥有阶段 occurrence 和本地执行授权；上游证据具备后，Assembly 阶段拥有方法身份和参数。输入文本仅是路由提示，不是执行权威。
>
> **下游：** 不可变冻结输入与[运行时编排](runtime-orchestration.md)。
>
> **依赖契约：** [运行数据](../reference/data-contract.md)、[描述符](../reference/descriptors.md)、[阶段契约](../reference/stage-contracts.md)。
>
> **代码依据：** `app/entrypoints/tui.py`、`app/entrypoints/tui_intake.py`、`app/entrypoints/ask_planner.py`、`app/entrypoints/planner_catalog.py`、`app/schemas/tui_intake.py`、`app/storage/frozen_inputs.py`。

<a id="mutable-draft-boundary"></a>

## 可变草稿边界

`gene-agent tui` 是可选的对话式新运行入口。确认前，它拥有带版本的可变草稿，生命周期如下：

```text
intake -> planning -> ready_to_confirm -> frozen
                                      -> running
                                      -> blocked_review | terminal
```

草稿不是图 checkpoint，也不是可执行契约。未冻结时可以修改或恢复。正常对话中唯一的顶层 TUI 命令是 `/resume`，通过对应恢复路径选择已有草稿或阻塞会话。

已有 manifest 和 RunConfig 的用户可直接[结构化启动](runtime-orchestration.md#public-entry-boundary)。

当前输入模型直接支持 PacBio HiFi、ONT、子代 Illumina 短读段 paired reads、Trio 母本/父本读段、明确配对的 Hi-C lane、明确无 Hi-C 的事实、物种事实及提供时的端粒基序。短读段必须由操作者分别显式声明 R1 与 R2；TUI 不根据文件名或目录顺序推断配对。短读段事实物化为 `raw_short_dna_reads` 的 `layout: paired` 输入，并可驱动独立 `read_qc`（fastp）及可选 `genome_survey`，但不会单独虚造 Assembly 路线。Trio 父母读段虽使用短 DNA 输入类型承载，仍以独立的母本/父本角色绑定，不作为子代短读段 QC 输入。HiFi 与子代短读段可以在同一 Assembly 采集流程中同时确认；Hi-C 清洗则依据当前意图和已确认的配对 Hi-C 输入绑定。显式中途入口采集带平台的 clean 长读段或一个已有组装 FASTA；见[中途阶段入口](tui-midstage-entry.md)。CLR 和 CycloneSEQ 仍通过文件 manifest 声明。

<a id="intent-is-not-the-execution-plan"></a>

## 意图与执行计划的边界

意图解析器决定 TUI 还需要询问哪些事实，不授权工具，也不拥有最终阶段集合。采集完成后，规划器接收已确认 manifest 视图与描述符注册表导出的方法目录，生成可编辑的阶段与注意事项草稿。固定阶段方法取自注册表内部默认值，不是用户方法字段。Assembly 延迟绑定：阶段先依据上游 QC/Survey 证据推荐并确认 `assembly_selection`，再推荐已绑定方法的参数。

输入解析可识别组装工具名，但仅作为临时资产角色提示，用于判断需要收集 HiFi、ONT 还是两者。它不是持久化 `WorkflowIntent` 字段，不得创建第二执行路径、预选 `assembly_selection` 或向计划草稿模型传递方法名。包含方法字段的持久化输入文档必须在 schema 校验时失败。

默认推荐、完整基因组模板和指定终点的区别见[阶段契约](../reference/stage-contracts.md#shared-stage-shape)。例如“只跑到 Assembly”不能自动追加 Dedup 或 Assembly Review。

<a id="readonly-plan"></a>

### 同机 Coding Agent 的只读规划

调用方式为 `gene-agent plan --manifest PATH --through assembly_dedup --json`。长读段起点的 `--through` 支持 `read_qc`、`genome_survey`、`assembly` 和 `assembly_dedup`，已有组装起点支持 `assembly_dedup`。manifest 沿用现有格式和相对路径规则，提供文件、材料角色、已确认的平台及样本事实。此时用户尚在决定阶段，无需先编写 RunConfig。初次规划材料同时支持两种起点时，返回需要澄清的选择；用可选的 `--start-from reads|assembly` 传回用户决定。该选择只指定本次规划的起点，保留其他材料作下游证据，例如已有 FASTA 去冗余时使用的长读段。Coding Agent 不单凭扩展名认定平台或组装来源。

规划器复用阶段推荐、描述符与输入兼容规则，输出有序的生物学阶段及条件。Inventory 仍由正式运行隐式加入。对当前目标涉及的候选逐项给出注册、输入兼容、运行环境、选择状态。方法探测沿用 `app/execution/method_preflight.py` 和环境解析层的能力，按本次候选限定范围，在配置的 Conda 环境中用只读探针验证工具可调用及所需包可用。当前 bootstrap 的入口会遍历配置目录，不能直接拿全机结果充当单个候选的结论。未探测的环境明确标为未知，探针不处理样本。候选缺工具时仍展示其余兼容候选；必要阶段的所有可行候选都已证实不可用时返回阻塞及原因。

#### 从计划到启动授权

首次规划不要求 RunConfig。已有草稿时，`plan` 同时接收 `--run-config PATH`，只读核对草稿与目标、主机配置是否相符。草稿超出指定终点或与已确认起点冲突时，列出差异供用户决定，不改写文件或重排阶段。[配置与执行核对](runtime-orchestration.md#public-entry-boundary)

Coding Agent 依据公开 CLI 和 Skill 随附的字段说明整理草稿。每个受支持的起点和终点都应列明必填事实、条件必填项、可省略值及其实际默认行为。新草稿沿用运行配置的推荐默认值，已有草稿保留显式设置。`plan.decisions_required` 和 Skill 模板不要求用户选择内部推荐模式。配置摘要中的原始策略字段用于核对，不转成用户问卷。模板中的示例值只说明写法。

| 边界 | Coding Agent 可自行完成 | 需要用户决定或已有明确授权 |
|---|---|---|
| 输入与范围 | 整理文件、核实格式、规范化路径、按目标生成计划 | 样本归属、含糊的配对或平台、起点、倍性等先验、终点及超出目标的附加阶段 |
| 方法与资源 | 探测可用环境、提示不兼容项、在明确预算内安排执行 | 调整知识来源、切换模型、变更方法约束或预算 |
| 执行与恢复 | 写入草稿、校验、在授权范围内启动和查询、定位已交付产物 | 授予本地执行、批准过滤或 purge、改变等待策略、替用户采纳候选或更改条件重跑任务 |

先按已有事实和明确指示整理草稿，将缺项和冲突集中询问。仅请求规划时停在草稿。启动前用 `validate` 校验最终文件，用 `plan --run-config` 核对依赖主机设置的生效值，向用户汇总起点、终点、输入、有序阶段、关键假设、模型与案例来源、执行授权、审批和等待方式。已有明确授权且摘要与之相符时直接执行，无需重复确认。由 `run` 重新预检和冻结。若受主机能力限制，报告阻塞与替代方案，变更设计须重新取得同意。已有自动审批策略由运行时按原契约执行。审阅配置的操作只针对新请求，不给脚本化 `run` 增加交互步骤。

### TUI 的阶段序列与恢复

操作者可在草稿中删除、移动或重复阶段。完整模板复用 [Assembly Review](../reference/stage-contracts.md#6-assembly-review) 评估 [Base Polish 交付的候选](../reference/stage-contracts.md#10-base-polish)。

`selected_stage_occurrences` 是唯一可编辑草稿序列。重复阶段仍是独立选择，各自具有本地进程授权。方法身份和参数不是用户编写或交互采集的草稿字段。TUI 可调整阶段顺序、本地执行授权及[推荐策略](../reference/recommendation-policy.md)，再确认草稿。确认通过结构化运行共用的规范 occurrence/冻结契约编译草稿；缺失必需事实时在边界拒绝，不转为参数询问。需要上游证据的运行时推荐继续延迟。规划模型失败或返回非法草稿时停止本次规划，持久草稿仍可恢复；TUI 不自行编造确定性备用阶段计划。

草稿区分三种选择状态：

```text
None  -> 尚未回答阶段序列；询问阶段选择
[]    -> 明确仅运行 Inventory；不询问授权、方法或参数
[...] -> 精确有序的生物学 occurrence；继续正常规划
```

纯文本与 questionary 阶段提示都将空推荐显示为 `Inventory only`，回车即接受。LLM 计划草稿载荷要求 JSON 列表，但不要求非空。接受空列表后清除过期方法和参数选择，最终摘要显示 `Inventory only`，冻结为 `requested_stages: []`。

<a id="whole-run-freeze"></a>

## 整次运行冻结

TUI 将已确认的 manifest 和 RunConfig 交给[共享启动函数](runtime-orchestration.md#unified-interactive-execution)。终端条件或[启动预检](../reference/execution-lifecycle.md#whole-run-readiness-boundary)未通过时保留可编辑草稿。冻结事务发布后，依赖按快照解析。部分发布或无效的冻结按[运行数据契约](../reference/data-contract.md)拒绝，不能静默重建。

整次运行冻结不生成所有未来方法命令。规划期共享事实采集由声明的延迟 Assembly 范围推导：本地 Assembly 在可获得时需要规范化 `read_type`，并且必须有 manifest 基因组大小先验或位于其前方的本地 Genome Survey；否则规划和冻结校验拒绝。各阶段之后再创建[方法执行](execution.md)所述更窄的方法尝试冻结。

两项 Assembly 推荐策略在整次运行冻结时固定。它们决定如何推荐，不预选方法。

<a id="post-freeze-convergence"></a>

## 冻结后汇合

可变 TUI 生命周期止于整次运行冻结。操作者确认计划草稿后，TUI 不得保留专属执行器、评审循环、倒计时策略或进度模型，而是调用结构化运行共用的 `execute_frozen_session`。冻结前一刻 stdin 和 stdout 必须仍是真实 TTY，否则草稿保持可编辑，不发布冻结契约。

结构化 `run` 直接使用文件，不创建 `TuiSessionDraft`。因此完整 RunConfig 能保留 TUI 尚不能采集的字段。
