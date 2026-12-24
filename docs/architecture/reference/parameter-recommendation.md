<a id="parameter-recommendation-contract"></a>

# 参数推荐契约

> **状态：** 证据与超时审批契约已实现。
>
> **阅读场景：** 精确模型 DTO、schema-3 持久化、稀疏响应、审批或重试语义。
>
> **来源：** [参数推荐](../topics/parameter-recommendation.md)。
>
> **下游：** 已批准方法尝试冻结与评审。
>
> **相关契约：** [执行生命周期](execution-lifecycle.md)、[运行数据](data-contract.md)。
>
> **代码依据：** `app/domains/parameter_recommendation/`、`app/schemas/parameter_recommendation.py`、`app/schemas/parameter_catalog.py`。

<a id="definition"></a>

## 定义

参数推荐器在方法选择后运行。Assembly 的方法选择有意属于阶段：上游 QC/Survey 证据具备后，持久化并确认 `assembly_selection`，推荐器再接收已验证 `primary_method`。它请求 LLM 提出参数，绑定到可评审的审批请求，不选择方法、不路由父图、不批准自身答案、不合成后备答案。

本页 schema-3 事务适用于 Assembly、Hi-C 与 T2T deterministic_baseline；T2T baseline 只使用策略请求与批准记录，不建立交互式 `parameter_approval` 门。没有通用生物学 DTO。T2T advisor 与 GapCloser/Base Polish 使用独立的 finishing 共同任务契约，见[运行数据](data-contract.md#finishing-task-evidence)。本页的稀疏映射、parameter_approval 和 ParameterAttempt 规则不适用于 finishing 提案。

Assembly 的 `facts.reads.shortest_read` 来自当前 QC 汇总的 `min_len`，单位 bp，缺失时保持未知。对基因组大小仅使用有效值生成 L1 和覆盖度，复核中的测量不得进入检索观测。画像的确定性路线来源标为 `deterministic_baseline`，与参数推荐策略分别记录。基线保存模拟请求供审计，不读取外置参数案例，不调用参数模型。

<a id="reusable-model-boundary"></a>

### 可复用模型边界

`app/llm/recommender.py:StructuredRecommender[T]` 拥有一次模型调用、原始响应捕获、JSON/函数参数提取和任务解析。调用者提供解析器，子类可绑定输出 schema 与任务提示词。`RecommendationResult[T]` 保留解析数据、原始文本、可获得的提供方消息和明确失败信息。

支持 `prompt_json`、原生 `json_schema`、通过唯一 `submit_recommendation` 函数强制 `function_calling`。函数仅提交数据；不会执行模型给出的函数名。没有隐式传输回退或额外模型重试。端点能力必须匹配所选传输；严格提供方 schema 要符合其支持的 JSON Schema 子集，本地解析仍必需。

Assembly/Hi-C 稀疏参数推荐器和 T2T finishing 基序解析复用此边界，各自保留任务输出契约和持久封装；T2T deterministic_baseline 只构造并校验策略证据，不调用模型。任务请求构建器和规范化器仍独立。Review 决策也复用调用/解析边界，同时保留请求/决策校验与发布。调用者拥有的格式适配器保留绑定时 `json_schema` 到 `json_object` 的既有后备（以及没有 `bind` 的可注入模型），绝不重试失败的模型调用。FinishingRecommender 也继承此边界，支持三种结构化输出；模型调用组件复用不意味着持久参数链复用。

Dedup 的 QUAST/执行/推荐/评审循环由阶段拥有，不隐藏在模型基类中。评审门禁拥有确认与前台倒计时，执行生命周期拥有进程恢复。见[去冗余阶段契约](stage-contracts.md#5-assembly-dedup)和[操作者配置](../../user_guide/parameter_recommendation.md#iterative-purge_dups-recommendations)。

<a id="module-ownership"></a>

## 模块所有权

```text
app/llm/parameters/
├── assembly/
│   ├── request.py       # 严格模型输入 DTO
│   ├── prompt.py        # DTO -> 精确提供方消息
│   ├── recommender.py   # 模型调用与 JSON 解析
│   └── response.py      # 唯一声明的响应契约
├── hic/
│   ├── request.py       # AutoHiC 专属模型输入 DTO
│   └── recommender.py   # 提示词渲染、模型调用、响应解析
└── t2t/
    └── motif.py         # finishing advisor 的基序请求、模型调用、响应解析

app/domains/parameter_recommendation/
└── facts.py             # 权威映射 -> 规范类型化事实

app/schemas/
└── parameter_recommendation.py
                         # 规范事实、类型化上下文、v3 快照/manifest

app/stages/assembly/parameters/
├── context.py           # 类型化 Assembly 阶段上下文
├── basis.py             # 不可变目录/证据快照
├── catalog.py           # 执行器/目录元数据
├── workflow.py          # 持久化、审批、重试转换
└── storage.py           # Assembly 产物适配器

app/stages/hic_scaffolding/parameters/
├── catalog.py
├── context.py
├── workflow.py
└── storage.py

app/stages/t2t/parameters/
├── catalog.py
├── context.py
├── policy.py            # 空 L2 策略请求/响应及加载校验的共同定义
├── execution.py         # 已批准证据加载和执行输入
├── workflow.py
└── storage.py

app/storage/
└── parameter_evidence.py
                         # 严格 v3 链加载器与已批准包边界
```

`llm/parameters/<stage>` 包拥有模型边界全部内容。阶段包拥有工作流状态、持久证据、审批、重试和执行交接。目录留在阶段侧，因为它也定义命令构建，不只是提示词资产。

<a id="required-flow"></a>

## 必需流程

Assembly/AutoHiC 的 `advisor` 使用以下流程：

```text
固定阶段所选方法，或已验证 Assembly assembly_selection
  + 允许列表中的生产者输出/运行事实
  -> 经防腐边界转为规范类型化事实
  -> 带类型化阶段上下文和依赖引用的 schema-3 输入快照
  -> 不可变依据快照
  -> 严格阶段专属请求 DTO
  -> 持久化精确渲染消息
  -> 将同一消息对象发送给模型
  -> 捕获客户端响应并解析
  -> 持久化响应和解析诊断
  -> 持久化精确稀疏参数
  -> 不可变哈希绑定参数审批门
  -> 已批准参数交给冻结/命令构建
```

Assembly 的参数推荐统一探索一套有依据的候选配置。首次只参考工具构建对应的默认值和运行前证据，独立 Baseline 的结果不进入请求。已有尝试时，使用上下文中的实际配置和已提供的观测指标。模型解释证据、预期收益、不确定性与风险。是否重跑、如何评估及是否批准由上层处理。没有新增质量评审触发的自动重试。

前台时序、默认值、阶段继承与倒计时触发由[评审契约](data-contract.md#12-review-contract)拥有。参数门注册的超时 resolver 为同一持久映射、请求和推荐哈希提交 `approve_parameters`，然后沿类型化意图/应用事务执行。它不得编辑映射、调用推荐器、选择后备，或绕过请求、occurrence、manifest、前驱和尝试链校验。

执行是独立边界。审批后，命令构建仍可拒绝所选工具不能安全表达的参数。这是执行定义错误，不是 LLM 推荐校验器，也不允许静默替换值。

Assembly/AutoHiC/T2T 的 `deterministic_baseline` 从规范事实与不可变依据生成空 L2，持久化策略响应，并以 `source=policy` 自动批准初始尝试后冻结执行；不调用模型，也不打开交互式参数审批门。Assembly/AutoHiC 仍保存精确渲染请求和模型格式的策略响应；T2T 直接保存纯策略请求与响应。各自的记录格式见[持久证据](#durable-records-and-checkpoints)。

<a id="request-dtos"></a>

## 请求 DTO

Assembly `AssemblyParameterRequestDTO` 包含：

- `schema_version: 3`。
- `recommendation_contract: parameter_recommendation_v1`。
- `method_id` 和 `task`。
- 严格 `CanonicalRecommendationFacts` 类型的 `facts`。参数顾问结合读段 QC、`facts.genome.survey_assessment` 中的主 Survey、`assembly_context.long_read_profiles` 中对应组装读段的 HiFi 或 ONT 测量，以及相关知识卡和检索案例比较候选参数。跨平台可来自不同个体。`effective_genome_size` 传递组装采用的大小，`raw_coverage` 使用所选读段总碱基数除以该大小。启用 Survey 专家估算时，若主拟合只给出杂合度区间，使用信息有效的区间中点。缺少直接重复比例时，可用同一拟合重复长度与总长度的中点之比。派生值标为 `derived`，原始区间同时保留。
- `assembly_context` 包含确认路线、读段类型、目标层级、材料数量、分相模式和重试历史。可选字段 `threads`、`memory_gb`、`output_goal` 和 `sample_evidence` 来自运行配置。普通 ONT 不自动视为超长读段，仅供 scaffolding 的 Hi-C 不用于组装分相。
- 请求在同组数值来源一致时共用一个 `origin`，恢复时还原逐项来源并比对输入快照。长读段画像省略与已有点值相同的零宽区间，保留实际观测的 k-mer 峰。只有支持成对峰时才报告低峰和主峰的位置及高度比。
- `adjustable_parameters` 展示本轮可调参数的含义、原生选项、注意事项及参考默认值。单一构建用顶层 `defaults_build` 配合每项的 `default` 或 `default_behavior`。多构建时按版本分别列出。默认值不自动写入命令。
- `knowledge_evidence` 保留可比案例和原生设置，仅跨工具案例附实际用到的 `source_method.setting_explanations`。完整选定证据留在 basis。
- `material_context` 保留读段范围。材料绑定只在 `assembly_context` 展示一次。`method_decision.fixed_options` 预览已确定的非路径 L0/L1 选项。`assembly_context.output_mode` 表示确认路线交付的主组装（`collapsed_primary`）或分相单倍型（`phased_haplotypes`），顾问应指出它与用户目标的冲突。
- `method_guidance` 只提供适用参数、调参机制与风险。来源链接保存在知识卡中。依赖评审指标的卡片仅在评审失败重试时发送。

hifiasm 的 draft 请求省略端粒参数。只有 Hi-C 分相或超长 ONT 辅助输入才展示 scaffold 选项。`unskew` 需要 Hi-C，`integer_correct` 和两个路径剪枝比例需要超长 ONT。trio 模式将 `purge_level` 限制为 0 或 1。缓存提取、仅输出报告及未确认有效的选项（含当前版本的 `kpt_rate` 和 `--low-het`）不进入推荐。完整执行目录保存在 basis。

当前边界依据 [hifiasm 0.25.0 的参数检查](https://github.com/chhylp123/hifiasm/blob/0.25.0/CommandLines.cpp#L506-L620) 和 [sketch 窗口断言](https://github.com/chhylp123/hifiasm/blob/0.25.0/sketch.cpp#L451-L465)。例如 `-w` 的整数范围为 1 到 255，剪枝比例满足 `0 <= -y < -x < 1`。内部默认值可能在可推荐范围之外，如 `--somatic-cov` 的 -1。需要自动行为时省略该参数。

AutoHiC `AutoHiCParameterRequest` 包含：

- schema-3 与推荐契约。
- 当前任务和固定方法 ID。
- 规范物种事实。
- 类型化 `autohic_context`：文库协议、明确提供的限制性内切酶、重试时有界时间顺序历史。
- 可调整目录包含限制性内切酶、3D-DNA 初始编辑轮数、AutoHiC 后续校正、校正开关和错误检测阈值。有执行器默认值的参数通过 `executor_default` 展示该值，限制性内切酶保留文库事实来源。AutoHiC v1.3.3 对预测错误区间的长度使用严格上下界，执行前检查二者之间至少存在一个整数 bp 值。

T2T 默认 advisor 使用 finishing 任务契约；只有该 advisor 路径可在缺少规范提供基序时调用基序解析，并将已验证基序绑定到 finishing 设置与每轮 `frozen.json`。`deterministic_baseline` 要求 `species_facts.telomere_motif` 已提供，缺失时失败且不调用任何模型；其 schema-3 策略请求与批准记录固定空 L2，manifest 标记 `policy=deterministic_baseline`、`model_invoked=false`，并冻结目录 L0。当前 schema 之外的 motif/config checkpoint 字段拒绝；所有扫描/补丁消费者只使用相应已批准证据。

全部 DTO 禁止未知顶层字段，排除会话身份、路径、产物 ID/哈希、存储元数据、凭据及无限制注册表元数据。审计产物可保留这些事实，模型 DTO 不可。

<a id="response-contracts"></a>

## 响应契约

HiFi `assembly.candidate.hifiasm` 的新顾问请求使用 `proposal_mode=pqf_v5_1`。一次严格函数调用返回两个独立对象 `recommended` 和 `exploratory`，每个对象都含 `parameters`、`summary`、`missing_info`。两套都按本次可调范围校验，参数必须是非空值的列表项，允许空列表。成对约束会检查本次构建已知的另一项默认值。任一轨缺失或非法时标记响应无效，不回退。提示词要求直接提交参数，`missing_info` 留空。

首次推荐和重试都只将 `exploratory` 的参数、摘要和问题投影到原审批契约。归一化记录保留 `selected_track=exploratory` 和 `recommended` 对照对象。模型原始响应保留两轨。审批、自动批准和命令冻结都只读已选配置，既不合并两轨，也不按修改数择优。检查记录中的 `parameter_count` 统计探索方案，`recommended_parameter_count` 统计对照方案。旧请求没有双轨标识，恢复时沿用原契约。

有可用直方图时，`kmer_spectrum` 按 `short_reads`、`pacbio_hifi` 和已绑定的 `ont` 分列。主峰取最高的内部局部峰，记录相邻半高区间、低深度计数、主峰附近的相对高度以及两倍深度上下 10% 范围内的最高观测。排除末端溢出桶，不推断缺失峰，不将峰位直接设为组装参数。频谱随本次 basis 一起冻结。

其他 Assembly 方法继续采用 **Propose-then-Clarify（先给可执行的假设方案，再列待确认项）**。顾问在一次 `submit_recommendation` 调用中先给出本轮配置，在 `summary` 说明假设、样本依据、预期收益和取舍，再用 `missing_info` 列出可能改变方案的信息和影响。没有待确认项时使用 `[]`。例如，以下回复可以直接进入现有审批流程。

```json
{
  "parameters": [],
  "summary": "假设当前资源预算充足，本轮沿用该版本的自动设置，保留工具根据输入调整的能力。峰值内存仍有不确定性。",
  "missing_info": ["可用内存上限是多少？如果预算收紧，将重新评估内存相关选项。"]
}
```

Assembly 强制调用一次 `submit_recommendation`，启用 strict，禁用并行工具。顾问优先考虑完整性和结构正确性，兼顾连续性与减少假重复。分相任务保留真实单倍型差异。首次组装允许依据读段特征和参数机制选择取值，无需已有组装图或完全匹配的案例。

新调用的 `parameters` 是数组，只提交选中的参数。每项包含唯一参数名 `name` 和具体取值 `value`。工具 Schema 从冻结目录读取类型、枚举和范围，应用本轮限制，约束完全相同的名称共用一个分支。参数含义只在用户消息里说明。后端拒绝重复名称和空白 `summary`。归一化时将参数转为字典，保留 `false` 和 `0`。历史单轨请求兼容旧版参数对象和未提供 `missing_info` 的响应。单轨合法参数的 `null` 值按省略处理，全空对象与空数组都表示本轮沿用可调参数的默认设置。

`inspect --json` 的 `assembly_advisors.parameters.calls[]` 显示 `parameter_decision`、`parameter_count` 和模型给出的 `missing_info`。`explicit` 表示有明确取值，`defaults` 表示模型建议沿用默认设置，计数为 0。两者都保留 `summary` 和固定输入，沿用现有审批与冻结流程。待确认项展示在方案之后，不进入命令、触发重试或新增审批。调用失败显示 `status=failed`，推荐 manifest 记录 `invalid`，不会自动改用默认配置。`deterministic_baseline` 仍表示没有调用模型。

新提案在审批前复用 L2 目录类型、范围和枚举校验，同时限制到当前输入允许的键和枚举。审批前和执行解析时都检查冻结目录的 `l2_comparisons`。hifiasm 同时显式提供两项时，要求 `-y < -x` 和 `--max-od-final <= --max-od-ec`。仅提供一项时不推断未知构建的另一项默认值。工具不支持或响应不合法时不切换协议。

AutoHiC 继续使用 `parameters` 字典和 `summary`，允许 `parameters: {}`。模型不返回审批决策、重试处置、停止指令、专家评审路由或映射补丁。这些转换由哈希绑定审批门与操作者重试策略控制。

契约精确：`params`、`recommended_params`、`parameter_patch`、顶层直接参数键、丰富逐参数包装对象等别名均拒绝。通过结构与目录检查不能证明实际质量收益。

各阶段 `parameters` 都是当前尝试显式 L2 映射，不是补丁，也不要求列举全部 L2 参数。省略键按冻结命令契约继续使用已提供事实、执行器默认或隐式工具默认。重试独立声明下一映射；应用不继承前次省略参数，也不要求任一键改变。

<a id="durable-records-and-checkpoints"></a>

## 持久记录与 checkpoint

`input_snapshot.json` 是严格 `RecommendationInputSnapshotV3`，含 `CanonicalRecommendationFacts`、一个带判别字段的阶段上下文及不可变依赖引用。`basis_snapshot.json` 冻结选定目录与阶段知识依据。`recommendation_manifest.json` 是严格 `ParameterRecommendationManifestV3` 根，将记录绑定到方法、任务、推荐 ID 和前驱身份。

Assembly/AutoHiC 的 `model_request.json` 拥有精确紧凑 JSON 消息和提示词身份；advisor 的 `model_response.json` 保存原始提供方响应，baseline 的同名记录保存显式策略响应而不调用模型。`recommendation.json` 保存解析推荐，`response_parse.json` 保存结构解析结果。

Assembly 在解析前捕获脱敏的客户端字段，将 `tool_calls`、`additional_kwargs.tool_calls` 和 `invalid_tool_calls` 保存在 schema-2 响应的可选 `raw_message` 中。两种调用表示同时存在时按名称、参数和已有调用 ID 核对，冲突或多次调用均拒绝。正常恢复保留原失败结论，旧 JSON 无需补写字段。诊断命令可在不调用模型的情况下重新解析失败响应。

T2T baseline 使用 `policy_request.json`（schema-3 的 `policy`、`method_id`、`task`、`input_snapshot_sha256`、`basis_sha256`）和 `policy_response.json`（schema-2 的 `policy`、`model_invoked=false`、`parameters={}`、`summary`）；共用 manifest 的 `model_request_ref`/`model_response_ref` 指向这两个策略记录，不包含 LLM messages 或 `raw_response`，不渲染阈值 prompt。

所有阶段通过 manifest 的 ArtifactRef 绑定输入快照和 basis；Assembly 与 T2T baseline 的请求还显式绑定两者 SHA-256，恢复拒绝缺失或不一致绑定。Assembly basis 的方法与消费者版本校验适用于初建与恢复。运行、请求关联和检索查询身份从运行路径、推荐目录、manifest 推导。

每个推荐或尝试参数证据目标位置由当前 `workflow_step_id`、规范阶段、范围、非负标识、安全文件名一次推导。`_parameter_evidence_location` 为发布和崩溃恢复共同拥有该身份，避免路径漂移。发布独立强制可变源位于当前 occurrence 工作树内；恢复独立验证不可变产物类型、方法、metadata、哈希和索引目标。

v3 加载器在返回链前验证产物类型、哈希、schema、阶段、方法、任务、尝试链身份。非 v3 根、不兼容引用名、混合身份均拒绝。响应、解析、推荐、T2T 基序 manifest 叶子保留其声明版本；v3 适用于推荐快照/manifest 根和已批准尝试边界。Checkpoint 只含有界游标和引用，不含请求/响应正文。Assembly 紧凑阶段游标可保留恢复所需的已验证选择/主方法游标；完整推荐、审批、模型、命令、证据留在不可变产物和 Ledger。审批门解决前不增加执行尝试。

审批后，紧凑 `ParameterAttempt` 是批准参数、构建命令、冻结 Runner 输入、执行和评审证据的唯一关系所有者。阶段游标按 ID 选择当前尝试，不用方法专属键镜像引用。

创建重试前，封存并验证前驱。下一模型请求接收全部早先推荐、审批、冻结有效值、执行和收集/评审结果的确定性、有界、时间顺序投影。历史只作证据；应用不评分、不推导参数差分、不选择下一映射。

Assembly 输入存在性信号来自资产注册表，快照进类型化 `AssemblyInputProfile`。例如 raw/clean RNA-seq 资产设置 `has_rnaseq`；合成 `stage_outputs["rnaseq"]` 既非合法阶段也非输入信号。此上游路由 profile 不是参数推荐证据；推荐器另行持久化前述 schema-3 规范输入快照。

<a id="conformance-rules"></a>

## 一致性规则

测试必须证明：

- 请求 DTO 拒绝误入审计字段。
- 会话身份和存储定位符不进入模型消息。
- 持久消息与实际发送消息一致。
- 只接受声明的响应结构。
- 新 Assembly 函数提案的未知键、固定项覆盖、类型错误、越界值在审批前被拒绝。
- 别名、补丁、丰富包装、未声明顶层字段失败。
- schema-3 快照/manifest 拒绝 v3 前引用名与混合身份。
- 模型失败产生 `response_invalid`，不编造默认值。
- 人工与超时审批都以哈希绑定不可变推荐。
- 超时审批只接受当前持久映射，保留阶段专属校验边界。
- 超时决策记录请求理由、配置和实际经过的前台倒计时审计事实。
- 正数倒计时的自动事务失败时，只有意图未提交且同一阻塞请求仍通过校验，才可返回人工评审。零等待遵循[前台评审契约](data-contract.md#review-wait-policy)。
- 批准参数不变地成为命令构建 L2 输入。
- Assembly 函数提案即使没有显式 L2 参数也进入审批。确定性基线仍使用空 L2。
- 重试映射绝不与前驱合并。
- 每次重试提示词包含全部早先尝试的有序证据。
- 冻结证据中已提供事实、执行器/工具默认值与 LLM 推荐可区分。

## Hifiasm ONT 参数行为审计

成功执行的主组装在产物索引的 `provenance.parameter_audit` 中记录稀疏 L2 的逐项审计。根据评审包中候选的 `primary_output_ref.artifact_id` 定位索引行。`evidence_refs` 串联模型请求与原始响应、解析、目录与事实快照、推荐、审批、冻结参数、命令和执行记录。基线的空 L2 映射保留空列表。`recommendation` 记录策略、是否跳过模型及请求里实际提供的外部案例数。案例出现在请求中不能证明模型采纳了它。

行为依据随参数目录冻结。仅在执行日志尾部提供唯一、精确匹配的 Hifiasm 版本，且批准值与冻结值、命令实参一致时分类。已核查的 hifiasm 默认值限 `0.25.0-r726`，区分 HiFi 和 ONT 模式。推荐时可以参考对应构建的默认值，执行后按实际版本审计。两处均不注入默认值或改写审批。

| 状态 | 含义 |
| --- | --- |
| `explicit_default` | 显式给出该版本的默认值，如 `--sc-cut 10`。 |
| `effective_change` | 确认配置不同于默认值，如 `-l 1` 相对默认值 3。不能据此推断质量改善。 |
| `data_noop` | 输入证据排除了该项的过滤效果。`--rl-cut` 仅在当前读段路径集合与 QC 统计完全匹配，且阈值不高于最短读长时标记。 |
| `implementation_uncertain` | 工具接受参数，但实现效果待核，如 `--low-het`。 |
| `unsupported` | 该版本的目录有明确的不支持证据。 |
| `unknown` | 版本、命令、输入统计或目录证据不足。 |

<a id="assembly-case-evidence"></a>

## Assembly 案例证据

Assembly 方法选择和参数推荐共用案例来源与检索器；单请求烟测只验证请求、目录和响应证据，不代表生物学改善或案例收益。新参数请求必须绑定确认方法、输入快照和 basis；重试重读实时案例目录，同尝试恢复复用已记录请求和证据。

新请求、重试和已记录请求恢复时，案例来源、读取时机和证据复用统一遵循[案例消费契约](casepack.md#case-source-precedence)。

[Assembly 案例契约](casepack.md)拥有提供来源方法感知、直接/跨方法证据和参数解释的唯一消费者。新参数请求使用确认方法、决策上下文、可调整目录。外部设置是解释证据，不扩充目标目录。每次尝试记录选定证据与解释；新重试重读案例，同尝试恢复使用记录的 basis、目录、精确模型消息/DTO，不在模板变化后重新渲染或投影。输入事实、任务、上下文仍须匹配不可变记录，冲突拒绝。Assembly 请求必须将 `input_snapshot_sha256`、`basis_sha256` 绑定到精确 manifest 引用，并含有效双消息请求/DTO。恢复、审批、执行在共享链加载边界使用同一验证器，确定性基线也一样。缺少哈希绑定的记录需要新运行，不事后补哈希。其他阶段保留自己的请求契约。稀疏 L2 解析、目录所有权、审批与执行解析继续由本契约拥有。

模型调用来源使用 `model_call`（schema 1）记录配置模型、提供方返回模型、客户端实现、输出协议及允许的采样设置。未返回的身份为 null；客户端类名不能代替模型名。该记录贯穿成功、解析失败和调用失败，恢复保留原始来源。凭据、请求头和任意客户端属性不进入来源记录。

Assembly 与 AutoHiC 共用 `recover_or_invoke_response`：先验证并恢复已发布响应，没有响应时才调用模型并不可变发布。阶段拥有请求事实、稀疏参数与前驱绑定。AutoHiC 和 finishing 同样先恢复已发布请求及精确消息，不用当前 renderer 重写一次已开始的推荐；请求与当前源、步骤、依赖或策略不符时拒绝恢复。
