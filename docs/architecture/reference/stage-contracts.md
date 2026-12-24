<a id="stage-contract-reference"></a>

# 阶段契约参考

> **状态：** 已实现的阶段限于下文声明的输入和路线。Assembly 内部质量迭代暂缓。
>
> **阅读场景：** 精确生物学阶段输入、输出、方法或评审触发。
>
> **来源：** [运行时编排](../topics/runtime-orchestration.md)。
>
> **下游：** 资源校验、方法规划、执行、评审。
>
> **相关契约：** [资源交接](resource-handoff.md)、[描述符](descriptors.md)、[执行生命周期](execution-lifecycle.md)。
>
> **代码依据：** `app/workflow.py`、`app/graph/builder.py`、`app/stages/`、`descriptors/registry.yaml`。

本文定义各阶段当前生物学输入、输出、可执行方法和评审触发。跨阶段文件传输由[资源交接](resource-handoff.md)拥有；注册方法身份由 `descriptors/registry.yaml` 拥有。

<a id="shared-stage-shape"></a>

## 共享阶段形态

可执行阶段在适用时遵循：

```text
enter -> validate_inputs -> plan_methods -> method_subgraph
      -> collect_outputs -> review_outputs -> commit_stage
```

- 校验只读取紧凑状态和已验证引用。
- 固定阶段只接收注册表默认方法名单；Assembly 可省略 `selected_method_names` 来延迟绑定，省略不等于空名单。
- 规划解析适用性和参数，不改固定名单；延迟 Assembly 先据上游 QC/Survey 推荐并确认，再绑定一个已验证 `primary_method`。
- 方法执行使用共享 freeze/run/collect 生命周期。
- 收集发布产物和紧凑证据引用。
- 评审可打开人工门禁。
- 提交在适用时发布中央逻辑资源投影，并返回 occurrence 交接；不能隐式推进冻结工作流。

只有 occurrence 结算时，阶段才返回绑定当前冻结 occurrence 的明确 `workflow_step_outcome`。`completed` 表示契约已交付；`skipped` 仅限下方定义的阶段专属无交付路径；`failed` 表示未交付。子图停止未必是结算：`blocked_human` 是仍激活 occurrence 上的可恢复暂停，不返回 occurrence 结果。方法处置、尝试结果、私有游标或路由标记不能隐含 occurrence 结果。父控制器和终态恢复共用结算边界，验证明确交接、证明有效名单精确覆盖、记录不可变交付、写唯一 occurrence 终态。延迟 Assembly 使用已验证阶段方法绑定作为有效名单，并要求其方法处置。

冻结序列决定到达哪些阶段，不证明生物学输入存在；每个到达阶段在规划或执行前自行解析和验证逻辑资源。

Assembly Review 是可选且可重复的评估阶段，与阶段内的评审门禁相互独立。组装生产/精修阶段不建立强制 Review 边界。显式 `assembly_review` 带精确 `review_target`：`resource_type: "assembly"` 及最近前置交接生产者 `producer_step_id`；冻结不补入缺失 Review。因此 `assembly -> hic_scaffolding -> assembly_review` 评审 Hi-C 交付；`t2t` 可以直接结束或进入 Base Polish，无需 Review。

未指定终点时，`recommended_workflow_for_manifest` 按材料推荐默认主线：原始长读段使用 QC、Survey、Assembly、Dedup 和 Review；clean 长读段从 Assembly 开始并接 Dedup、Review；只有已有组装（可另带读段）时推荐 Review。原始长读段优先于已有组装，已有组装优先于 clean 长读段。仅有 Hi-C 或其他材料不自动推荐组装消费链；缺少组装不能由 Hi-C reads 补足。附带 Hi-C 或 HiFi 不会自动追加挂载或精修。

以上优先级只用于默认推荐。[只读 CLI](../topics/tui-and-planning.md#readonly-plan)遇到多个可行起点时要求澄清。指定终点后不能追加默认后续阶段。TUI 的明确入口模式只影响[材料采集](../topics/tui-midstage-entry.md#accepted-entry-modes)。

完整基因组目标使用 `recommended_workflow_template("t2t")`，包含端粒处理后的校正和评估。内部 `stages_through("t2t")` 在端粒处理阶段结束。公开 `plan --through t2t` 超出当前[支持范围](../topics/tui-and-planning.md#readonly-plan)，返回 `blocked` 和 `unsupported_route`。完整模板如下。

```text
read_qc -> genome_survey -> assembly -> assembly_dedup -> assembly_review
        -> hic_scaffolding -> gapcloser -> t2t -> base_polish
        -> assembly_review -> done
```

该模板定义预期生物学交接顺序，不强制整份列表，也不证明所需材料已经具备。显式目标沿用材料采集、无 Hi-C 的明确降级确认及冻结前依赖检查，不因材料不足静默缩短。首个 Review 评估 Dedup 后保留的组装；最终 Review 绑定 Base Polish，用相同 QUAST/BUSCO 配置评估源和抛光候选，可保留任一个。`done` 是隐式父图终态，不是可请求阶段。推荐变更不修改操作者指定或已经冻结的 occurrence 顺序。

未注册未来工具不是候选。新增时须在同一变更提供描述符、可执行适配器、路由、运行配置契约和测试。

## 1. Inventory

目的：注册 manifest 资产，不转换内容。

输入：

- manifest 文件及目录声明。
- 可选样本、平台、组装层级、基因组大小元数据。

接受行为：

- 接收已通过[运行数据](data-contract.md#49-declared-input-content-is-logically-non-empty)常规文件和逻辑/解压非空校验的冻结 manifest。
- 校验并记录提供资产。
- 发布资产注册表。
- 资产存在时初始化 `long_reads`、`short_reads`、`hic_reads`、`assembly`。
- 将 `assembly_fasta_registered` 注册为中央 `assembly`。

已有组装不改写或约束冻结 occurrence 序列。`assembly_review` 是通常推荐的首个分析 occurrence，不是公共运行入口限制。

长 DNA/RNA 分类歧义打开评审门。Inventory 不执行 QC、Survey 或组装工具。

## 2. Read QC

目的：检查长读段和已声明的 paired short-DNA/Hi-C 读段，并按获批方法
发布可恢复、可消费的清洁读段资源。Read QC 不要求长读段存在：short-only
输入可以独立执行 `fastp`；缺少某一读段族只跳过该族，不伪造输入。

逻辑输入/输出：

- 可消费 `long_reads`、`short_reads` 和 `hic_reads`；至少一个已声明且可用的
  读段族必须通过输入校验。
- 获批长读段过滤后更新 `long_reads`。
- 选中 `read_qc.short_reads.fastp` 时，按冻结的
  `manifest_entry_ordinal/pair_index/mate` 处理每个 R1/R2 lane，并更新
  `resource_refs["short_reads"]`。
- 选中 `read_qc.hic_reads.fastp` 时采用同一 paired-member 契约，并更新
  `resource_refs["hic_reads"]`。默认 `preserve_hic_junction=true`，因此命令
  禁用 adapter trimming；不得静默破坏 Hi-C junction。

注册方法：

- `read_qc.long_read_stats.seqkit_stats`。
- `read_qc.length_filter.skip`。
- `read_qc.length_filter.seqkit_seq`。
- `read_qc.short_reads.fastp`。
- `read_qc.hic_reads.fastp`。

SeqKit 统计始终描述选定长读段资源。只有冻结阶段请求已有正 `min_len` 和明确批准标志时才过滤；平台独立阈值可在同一请求中按成员解析。不存在阶段局部 Read QC 评审门或已实现的过量读段损失自动阈值；阈值缺失或未批准选择注册 skip。FOFN 是内部产物，下游消费规范路径列表。输入缺失/不可用或执行失败终止阶段，不打开 Read QC 评审门。

`read_qc.reuse` 在 RunConfig 中绑定源会话与已完成的 QC occurrence。新会话首个请求阶段验证来源 checkpoint、Ledger 和读段注册表，重新登记 QC 产物并生成绑定新会话的 read-set manifest。该 occurrence 以 completed 交付，Ledger 中记录 `read_qc_reused`，方法清单为空。

接受的 Read QC 事实包闭合且可重算：

- 执行前将有序读段成员冻结为依赖；注册成员保留资产 ID 与注册表引用，运行内成员保留完整 `ArtifactRef`。
- 原始读段和过滤后读段各扫描一次来生成各自的整组统计，并发布直接从读段流计算的不可变汇总。需要定位异常文件时，可以用同一 SeqKit 环境执行 `seqkit stats -a -T file1.fastq.gz file2.fastq.gz`。
- 汇总记录读段数、总碱基、最小和最大长度、算术平均长度、全集 N50、SeqKit 长度四分位数，以及短于 1 kb 和 5 kb 的读段数占比。FASTQ 区分 Q20/Q30/Q40 碱基百分比、SeqKit 平均质量和逐条读段平均 Phred 的四分位数。后者按 Phred+33 解码，每条均值取到 0.1，再用最近秩法取 P25、P50 和 P75。FASTA 无质量指标。空 FASTQ 的规范值为 `Q20=0.0`、`Q30=0.0`、`AvgQual=0.0`。无读段或旧汇总缺少的分布字段保持未知。
- 汇总直接依赖冻结读段，不能声称来源是逐文件统计。仅含汇总指标的摘要依赖汇总；嵌入逐文件诊断则列两个引用。
- 过滤资源发布不可变 read-set manifest，将每个派生成员绑定源资产/引用及批准参数。
- fastp 对每个 lane 发布清洁 R1/R2、JSON/HTML 报告和 read-set manifest；资源
  metadata 保留有序 `paired_members`。每个成员同时保存 clean `ArtifactRef`、
  `source_asset_id`、平台、lane/pair/mate 身份。下游必须消费 clean 路径，不能
  用 source asset ID 回查并替换成原始路径；`selection_anchor` 若指向原始成员，
  只用于选择对应 lane，实际执行路径仍是 clean 后代。

批准过滤后零保留仍可完成方法并发布零值汇总，但 occurrence 以 `no_reads_retained` 失败，不以空文件替换 `long_reads`。这不同于冻结前即拒绝的声明空输入。

## 3. Genome Survey

目的：估计基因组大小和 k-mer 指标。

逻辑输入：

- 完整 k-mer Survey 至少需要一个可用 `short_reads` 或 `long_reads`。
- 优先短读段；族内 clean/raw 优先级归规范资源解析器。
- 无可用读段时，明确操作者大小可支持 `skipped_no_usable_reads` 证据路径；两者皆无则失败。

输入完整性由声明决定。仅长读段且未声明短读段是合法、有意的 Survey 输入；阶段不猜用户漏文件。两族均声明时优先短读段。`genome_size_estimate` 仍是操作者先验，优先级由[共享事实](shared-facts.md#estimated_genome_size)拥有。

注册方法：

- `genome_survey.kmer_count.jellyfish`。
- `genome_survey.model.genomescope`。

发布不可变 Survey 证据和紧凑标量观测，不创建跨阶段路径资源。缺少可解析的长度且没有明确先验时，Survey 以 `GENOME_SIZE_UNAVAILABLE` 失败。未启用专家估算且测量需复核时保留证据，允许后续选择不依赖大小的方法。Checkpoint 的 `survey_input_family`、`resolved_assets` 只暴露 short/long 逻辑族。各读段保留注册表冻结 `compression`。Jellyfish 直接消费 `none`/`unknown`，`gzip` 通过 `gzip -cd` 流式读取，无需操作者先解压。其他声明编解码在拥有明确执行契约前拒绝 manifest。GenomeScope 1.0 仅拟合二倍体。沿用冻结的 `shared_parameters.species_facts.ploidy`，未指定时按二倍体处理。已知非二倍体有显式大小时沿用该值并跳过两项测量，无显式大小时在提交前提示补充 `input_manifest.genome_size_estimate`。直接调用阶段仍有 `genomescope_requires_diploid_input` 保护。Survey 分开记录工具测量、采信条件和实际采用值，不能仅根据平台承诺高置信。Jellyfish 发布类型化 k-mer `ArtifactRef`，GenomeScope 直接消费，无路径字符串转换。

Survey 按实际选中的源资产 ID 回查 Inventory，包括 QC 后的读集。不同生物学来源分别声明 manifest asset，在 `metadata.sample_role` 标明 `target`、`maternal`、`paternal`、`offspring`（或 `F1`）、`mixed` 或 `unknown`，在 `metadata.individual_id` 标明个体。技术分片与同个体多批次共享个体标识。`sample_id` 只辅助发现冲突。未知信息显式告警，禁止从文件名猜测角色。保留统计成员和来源，混合、亲本参与目标 Survey、个体冲突或多个独立声明无法证明同一来源时，测量仅供复核。已登记的 Trio 专用父母读段仍由资源层排除。

GenomeScope 的单值和相等端点保留点值，双列区间单独记录，百分数归一化为比例。完整杂合度范围 0–1 表示未知。Model Fit 两列分别记录 all 和 full 得分。原始 Survey 只在重复长度和单套长度都有点值时派生重复比例。模型请求携带结构化范围、拟合分数、校验状态和原因，并注明实际参与 Survey 的读段类型、规范化样本角色、k 值与拟合所用倍性。拟合所用倍性是模型输入，不能当作样本的独立测量。原始 summary、成员 ID 和路径保留在 Survey 侧。

GenomeScope 1.0 使用位置参数。平均读长取所选读段总碱基数除以总条数，四舍五入到整数。优先复用路径完全匹配的 Read QC 统计，缺失时在 Jellyfish 作业中用 SeqKit 统计同一批输入。短读长按单条 read 计算，不能把双端长度相加。原始直方图保持不变。模型输入转为空格分隔、剔除深度 0，并在末尾补一个空桶，避免 [上游脚本](https://github.com/schatzlab/genomescope/blob/b72debd8505f208813187c7e6664a3bad55f7b9f/genomescope.R) 删除真实末行。

查看 `genome_survey_result.json` 的 `metadata.read_counts` 和 `metadata.count_audit` 可核对读量、Jellyfish Total、直方图加权总数和模型有效计数。Jellyfish 的直方图上限为 1,000,000。差额折合的 bp 只表示可能的影响量，不直接补进基因组长度。以下阈值用于工程筛查，触发后保留原始测量并标记 `review_required`，显式先验仍然优先。

- 理论窗口数约为 `bases - reads × (k - 1)`。实际计数偏差超过 5% 时检查短于 k 的读段、含 N 的序列与输入是否一致。
- 直方图加权总数超过数据库总数，或少计至少 1% 时复核。较小的正差额只记录告警。
- 主峰一半深度附近存在有相邻频点和峰谷支持的次峰，且峰高达到主峰的 5% 时，检查模型的 `kcov` 与 `2 × kcov` 能否在 10% 容差内分别匹配两峰。未取得拟合深度或峰位冲突时复核。

[Jellyfish 和 GenomeScope 环境映射](../../examples/envs.yaml.example)分别声明 `jellyfish`、`gzip`、`seqkit` 和 `Rscript`、`genomescope.R`。二倍体请求授权本地执行时通过原有方法图运行。未授权时，显式大小可生成 `provided_only`，无读段但有大小时使用 `stage_skipped` 路线。

### 提供给 Assembly 参数推荐的长读段证据

主模型完成后，只有在下一个 Survey 之前有获准本地执行的 Assembly、`assembly.parameter_advisor` 为 `advisor`（默认），并且存在适用的 HiFi 或 ONT 读段时，才进入 `next_long_read_profile` 节点。单独运行 Survey、仅启用方法顾问或采用固定参数时跳过。此分支沿用原有 Survey 的本地执行授权和倍性限制，无需新增运行配置。

已经测量过同一批单平台长读段时直接复用。其余情况按平台各自调用既有 Jellyfish 和 GenomeScope 方法图，使用独立目录与尝试 ID。指定组装路线时只处理该路线需要的读段。自动路线未确定时，HiFi 和 ONT 都可能参与，各最多增加一次计数和拟合。显式的 HiFi、超长 ONT 子集按注册身份解析到当前 QC 产物。补充拟合失败记录为不可用，输入完整性或执行证据异常仍会阻止继续。补充结果与主 Survey 一起供专家估算组装大小。启用专家复核时，可用的补充拟合按平台作为对照，并标注是否与主分析读段重叠。跨平台对照无需个体编号一致，缺少个体编号也可使用。各平台分别拟合，不合并计数。

`genome_survey_result.json` 的 `metadata.long_read_profiles` 记录各平台成员和模型摘要。Assembly 确认组装路线后，按平台和全体成员 ID 核对 `primary`、`ultralong` 两种角色。只有精确匹配的摘要进入参数请求 `assembly_context.long_read_profiles`，不发送文件路径、成员 ID 或原始直方图。主 Survey 通过 `facts.genome.survey_assessment` 传入。两处都可提供基因组大小、重复序列长度、唯一序列长度、杂合度、错误率等观测区间，以及 k、模型拟合度、模型 k-mer 深度和识别出的双峰。单点测量以相同上下界表示。需复核的区间带有状态和警告，供比较各方案。补充拟合失败时仅保留诊断。k-mer 深度不能直接用作读段覆盖度或执行参数。重试沿用首次推荐快照。

### Survey Expert Review

在运行配置的 `genome_survey` 中设置 `"expert_review": true` 即可启用。默认关闭。完整 Survey 在 GenomeScope 完成后、发布采用值前请求一次既有模型。使用 `assembly.parameter_advisor = deterministic_baseline` 的运行跳过复核。只运行 Survey 时也可以启用，预检会检查已配置的模型服务。复核不提供搜索、网页访问或执行工具。模型服务是否在本机由原有模型配置决定。

复核只读结构化的物种信息、样本角色、测量、拟合参数及标准误、计数审计（`count_audit` 与读量来源）、k-mer 峰、可用的长读段平台对照（`long_read_comparisons`）和可选本地记录。未提供物种或独立测量时仍可复核。可在 `genome_survey.size_evidence` 填入本地整理的独立测量列表。每条包含 `scientific_name`、`source`（文献出处）、`method`（`flow_cytometry` 或 `densitometry`）、`lower_bp`、`upper_bp`。端点为正整数，按单倍体等效 bp 填写，点测量填相同端点。仅匹配 `shared_parameters.species_facts.scientific_name` 的记录进入候选。程序校验格式和物种，不核验文献真伪。不要把组装长度当作细胞术测量。

直方图只提取内部局部极大值，最多六个，避开两端和邻近重复峰。把分箱的 k-mer 总出现次数除以峰深，得到该峰代表单拷贝全深度时的粗略尺度。错误、截尾、混样、峰归属都会影响这个比值。它只用于提出假设。专家根据各平台拟合、峰位及已提供的独立测量，给出唯一的正整数 `genome_size_bp` 和中文依据 `reason`。例如二倍体按一套染色体的 bp 数传递大小，倍性 2 单独传递。未解析拟合图，不能据此断定某个峰被归入错误。

Survey 结果发布前可能发生中断。仅凭最终结果无法判断模型是否已经返回，因此按步骤单独保存 `survey_expert_review.json`，记录请求、模型调用信息及原始响应。恢复沿用[公共响应回放](recommendation-policy.md#persisted-advisor-response-envelope)，校验通过后直接复用。查看 `genome_survey_result.json` 的 `metadata.expert_review` 获取数值和理由。显式提供的基因组大小始终优先。否则有效专家结果写入 `genome_size_prior`，来源为 `survey`，采用原因为 `expert_estimate`。原始测量、拟合状态和警告分别留在 `measured_estimates`、`metadata.expert_review.fit_validation` 和 `notes`。调用失败或响应不合法且没有显式大小时，阶段报告 `survey_expert_size_unavailable`。

## 4. Assembly

目的：从长读段构建可审计组装候选。

输入/输出：

- 要求 `long_reads`。
- 需要时消费明确或 Survey 派生的基因组大小。
- 可将已注册 Hi-C/RNA-seq 存在性用于参数推荐上下文。
- 发布 `assembly`。

Assembly 可以作为用户请求的终点。查看该步交付时，从[已验证的交付记录](data-contract.md#13-ledger-v2)定位 `draft_assembly.candidate` 中状态为 `executed` 的候选及其 `primary_output`。直接组装的主 FASTA 类型为 `assembly.draft_assembly`。按 `native_outputs[].native_role` 区分实际保留的原生文件。查看序列和按需计算长度统计不依赖 Assembly Review、QUAST、BUSCO 或近缘物种数据。按 FASTA 记录计算的值须注明筛选和分母，不能冒充工具实测结果。

注册方法：

- `assembly.candidate.flye`。
- `assembly.candidate.hifiasm`。
- `assembly.candidate.hifiasm_ont`。
- `assembly.candidate.nextdenovo`。

兼容性按所选读段类型和上游证据验证。推荐载荷显式标记上游证据状态；生产者未完成的字段为 null，不得当观测。路线/方法决策属于阶段，遵循冻结[推荐策略](recommendation-policy.md)。顾问模式从输入兼容的冻结候选中推荐，分别持久化请求、响应、解析推荐，并经路线门禁确认绑定 `assembly_selection`，人工或自动遵循[等待模式矩阵](data-contract.md#review-wait-policy)。确定性基线跳过模型；路线/平台证据不足以确定兼容默认方法时拒绝。响应发布后崩溃按请求哈希回放，不再调用模型。

每个 Assembly occurrence 只执行一个确认方法。`assembly.hifiasm_inputs` 显式绑定联合材料：HiFi 为主体，`ultralong_ont_reads_ref` 经 `--ul` 加入超长 ONT；普通 ONT 不自动视为超长，ONT-only 使用独立 `hifiasm_ont` 方法的 `--ont`。`assembly.hifiasm_inputs.hic_reads_ref` 绑定完整 Hi-C 读对进入 `--h1/--h2`；Trio 的两个父母角色先分别流式归一化全部文件，再经 `yak count` 生成 `-1/-2` 的 k-mer 数据库。Trio 不要求父母文件数相同，父母资产与子代资源隔离。联合角色约束方法候选为 Hifiasm，不能选其他方法后静默忽略支持材料。

Assembly 分相模式选择 Trio 或 Hi-C 之一；Trio 后可另设 Hi-C scaffolding occurrence。两种分相均要求 hap1/hap2 完整输出，并分别发布 FASTA 和原生 GFA。当前单值 `assembly` 主资源使用 hap1，hap2 保留在同一候选包的独立原生产物中；不连接两个单倍型为伪 primary。QUAST/BUSCO 下游默认评估该主资源，不能把结果解释为两个单倍型均已评估。`tests/test_hifiasm_joint_delivery.py` 验证多文件父母、压缩输入、UL 联合命令、分相交付及缺失输出失败；真实样本质量仍需独立验收。

Assembly、AutoHiC 参数推荐在方法选择后，顾问在冻结尝试前通过 parameter_approval。两者及 T2T 的显式确定性参数基线生成空 L2，以不可变策略决策批准单轮，不打开人工参数门。T2T 基线要求提供基序，不调用模型；默认 advisor 使用 finishing 完整参数提案与结果反馈，进入 finishing_recommendation。动态 Assembly 从冻结依赖快照解析并通过阶段预检，不读取实时环境。精确事实位置见[运行数据](data-contract.md#101-assembly-method-recommendation)。每次推荐为尝试局部稀疏映射，重试不继承省略值，也不能用模型输出绕过审批。`assembly.threads` 是方法无关 RunConfig 执行资源，冻结到所选方法 L0。Hifiasm/Hifiasm-ONT 的已提供 `species_facts.ploidy` 作为 L1 绑定 `--n-hap`；缺失时保留目录二倍体默认 `2`。

NextDenovo 的 NextGraph `-a` 是输出格式，L0 固定为 `1`（FASTA），不能由 LLM 调整。实际读取的 `run.cfg`、`input.fofn` 在冻结时发布为不可变输入产物，与读段一起纳入共享执行前完整性校验。适配器使用 `task=all、input_type=raw`；官方 v2.5.2 对 HiFi 也执行自纠错，不能把 HiFi 模式解释为跳过纠错；其他版本的实际行为仍需验收。因 v2.5.2 内部命令直接展开原生路径，冻结前要求输入读段、FOFN 和 workdir 路径仅含 ASCII 字母、数字、`_ . / + -`，拒绝空白及 shell 元字符；外层脚本引用不能消除工具内部限制。

缺必需参数、读段不兼容、执行失败、缺预期输出均为明确失败，不是规划成功。未授权本地执行不是成功 Assembly 规划：除非另有明确定义复用路径能交付已物化且契约有效候选，否则无交付失败，所选方法 `skipped`。仅 planned candidate 包不能支撑 `stage_completed`。

<a id="assembly-attempt-budget"></a>

### Assembly 内部质量迭代与预算（暂缓）

两个拟议字段由每个 Assembly 步骤独立冻结。当前公开 RunConfig 尚未接受这两个字段。参数顾问的[确定性基线](recommendation-policy.md#parameter-advisor)仍限初始单轮。以下迭代规则适用于参数顾问模式。

| 字段 | 默认值 | 计数范围 |
|---|---|---|
| `assembly.max_attempts` | 1 | 成功生成的有效组装候选数，含首轮。每次成功交付一个候选包计一次，包中的多个文件或单倍型合计一次。 |
| `assembly.max_execution_retries` | 1 | 组装执行失败后允许追加的启动次数，整个步骤共享，获得新候选后不重置。 |

每次新的质量尝试最多启动一次组装，失败后再启动须消耗失败重试额度。组装器启动总数最多为两项之和。例如上限分别为 3 和 1 时，首轮失败、重试成功后还有两个候选名额，失败重试额度已用完。仅预检、模型调用、审批、QUAST 和已完成执行的回放均不占组装额度。复用 `ParameterAttempt`、冻结执行记录和 Ledger 核算。现有 `attempt_started` 写在 Runner 调用前，单凭该事件无法证明进程已经启动。启动状态不明时先核实执行证据，避免恢复后重复运行。

- **单轮。** 首个有效候选直接交付。保持现有失败恢复，不增加内部 QUAST 依赖、质量模型调用或采纳门。
- **多轮。** 仅在候选上限大于 1 时启用。沿用确认的组装器、输入和资源，在本机或当前计算节点顺序执行。只调整该方法的参数，允许提前结束。更换组装器须由用户决定，Coding Agent 取得授权后才能另开会话，可[复用已完成的 QC](../../user_guide/run-and-recovery.md#从已完成的-qc-开新组装会话)。
- **评估。** 启动前检查 QUAST，执行前复检。每个成功候选评估一次主 FASTA，支持无参考模式，可结合已有 QC、Survey 和物种先验。内部循环无需 BUSCO、NCBI 快照或独立 Review。QUAST 升级本身不阻止继续，记录可获得的版本信息并校验报告。外部 Review 的评估对象、参考、参数、工具版本与报告要求均匹配且证据可验证时，可复用结果。条件不满足时按该阶段正常评估。
- **交付。** 各次组装和评估隔离目录与输出前缀。保留历史有效候选、评估报告及失败日志。下游只消费最终采纳的候选，失败与缺测分别记录。[模型分工、审批与恢复](../topics/review-and-resume.md#assembly-quality-retry)

## 5. Assembly Dedup

目的：保留原始组装候选，同时创建保守去冗余证据。

输入/输出：

- 要求 `assembly`；`read_depth` 策略还要求 `long_reads`。
- 以保留的候选关系更新 `assembly`。

注册方法：

- `assembly_dedup.purge_dups`。
- `assembly_dedup.eval.quast`（仅启用顾问循环时选中）。

RunConfig 同时冻结本地执行和 `assembly_dedup.automatic_purge_approved` 后，阶段按所选策略物化证据：默认 read_depth 包含深度、cutoff、自比对、重复区、purged 序列；self_alignment 省略覆盖度估计。保留原候选供 Review 比较或保留。没有明确 purge 授权则原样透传。物化输入缺失显式表示，不合成成功 purge。

由 Inventory 注册的已有组装，其候选 primary 成员是 FASTA 资产。read_depth 绑定当前运行已注册的完整长读段集合为比对证据，缺读段失败；平台为 unknown 或无法映射 minimap2 preset 时，在冻结尝试前返回结构化失败，purge 方法为 not_started。self_alignment 不消费读段，不要求映射 preset。不能把 FASTA 资产 ID 当读段 ID，也不能把本次比对读段推断为原始组装来源。Assembly 产生的候选仍按 primary 读段 ID 和平台严格匹配。

`recommendation_mode: deterministic_baseline` 保留单次路径；`coverage_mode: self_alignment` 选择无覆盖估计替代路线。默认仍是 `read_depth` 与自动 `calcuts`。

`recommendation_mode: advisor` 先对源候选运行 QUAST，再打开持久 `dedup_recommendation`。每个获批提案可从同一原始组装执行新配置；下一提案前 QUAST 比较源和全部完成候选。模型输入是完整 QUAST 表、实际命令、历史设置和推荐，没有硬编码质量分数。合格前台 resolver 可在倒计时后自动 follow 提案的 `run`、`accept` 或 `keep_source`；操作者也可显式选择候选或保留源。可选参考基因组对所有候选使用同一注册参考。

Dedup 顾问请求包含执行器解析的长读段可用性、成员平台和可执行 coverage_mode 列表。缺读段、来源成员不匹配或平台无法映射时，read_depth 不可推荐执行；self_alignment 不消费读段。提案解析、审批应用和执行冻结均重验同一能力约束，不延迟到获批后才发现策略不可执行。

`max_attempts` 限制 purge 执行次数。每次使用唯一工作/产物目录及候选身份。重复配置和不存在候选选择校验失败。最终提案可选任一完成尝试或保留源。确认复用既有前台 `review_policy` 倒计时，只能自动遵循精确保存提案。非零等待下，无效推荐或明确 `human_review` 没有合格自动决策。零等待按[明确推进策略](../topics/review-and-resume.md)采用最新可用候选，或执行有效推荐，或沿用阶段输入；不因缺少质量证据暂停。

中断后恢复请求/响应产物而不再调用模型。审批绑定请求、来源、历史、提案、occurrence；命令冻结重验绑定和参数相等性。方法处置在循环选定交付或失败时结算，不在中间成功尝试后结算。执行/收集失败停止 occurrence，保留完成候选作证据。各方法按自身执行证据及对应收集结果分别结算：本方法已开始但执行或收集失败为 `failed`，从未执行为 `not_started`；另一方法失败不能覆盖已有成功事实，旧 QUAST 报告也不能掩盖新一轮 QUAST 失败。

`self_alignment` 生成 `purge_dups self.paf.gz`，省略覆盖相关 `-2 -T/-c`；`end_only` 控制 `get_seqs -e`。空重复 BED 合法，输出 haplotig FASTA 保留。该策略是可选替代，不是普遍质量保证。

基线结果表：

| 输入候选 | 本地执行 | 自动 purge 批准 | Occurrence 结果 | 阶段交付 | `purge_dups` 处置 | 组装交付 |
|---|---|---|---|---|---|---|
| 已物化 | 已授权 | 是，成功 | `completed` | `executed` | `completed` | `materialized`，新 purged 候选 |
| 已物化 | 已授权 | 否 | `completed` | `pass_through` | `skipped`，`automatic_purge_not_approved` | `reused`，原候选 |
| 已物化 | 未授权 | 任意 | `completed` | `pass_through` | `skipped`，`local_execution_not_enabled` | `reused`，原候选 |
| 缺失/未物化 | 任意 | 任意 | `failed` | 无 | `not_started`，`no_materialized_assembly` | 无 |
| 已物化 | 已授权 | 是，执行/收集失败 | `failed` | 无 | `failed`，附原因 | 无 |

透传有意不使用 `stage_skipped`：方法虽未运行，Dedup occurrence 仍交付已验证组装关系。缺输入也不是失败 purge 尝试，因为没有开始。Checkpoint `purge_dups_status` 只是 occurrence 绑定方法处置的投影。

## 6. Assembly Review

仅当运行计划包含 Assembly Review 时，由该步骤评估候选并提供采纳依据。查看候选自身的评估结果直接读取评审包。近缘比较另有结构化统计、可用指标的基础静态图和 Notebook，按需读取。下述物种与数据库要求适用于执行这一阶段。

**分析数据与口径**

按 [产物索引](data-contract.md#8-artifact-index) 中的步骤 ID 和类型定位 `assembly_review.review_packet`。候选实测值见 `candidates[].metrics`，采纳关系按[交付归因](#质量警告与交付归因)核实。`raw_refs.related_species_statistics_pack_ref` 指向同一步发布的 `assembly_review.related_species_statistics_pack`。外部客户端按引用读取实际文件，Notebook 也使用相对自身的已发布文件名。无统计包时不构造引用。恢复已发布的比较报告时，先核对统计包、Notebook 和配图都属于当前步骤。复用同一组产物不得重复追加索引或登记事件。

统计包 v2 的 `metric_definitions` 给出记录字段、单位和对应的候选指标路径。每条记录代表一份参考组装。`analysis_cohort.records` 用于统计，`display_cohort` 仅供展示。`computed_summary.metric_counts` 按指标区分有效、缺失和因口径不符而排除的记录。百分位采用低于目标的条数加上相等条数的一半，除以有效条数后转成百分数。没有唯一目标、对应测量或可比记录时，相应百分位为 null。比较只供描述，不决定采纳。

Contig N50 只使用 `contig_n50_bp`，Scaffold N50 单独统计。仅当目标来源能确定为直接组装的 contig 产物时才用 QUAST N50 定位。NCBI 快照的 Annotation BUSCO 比例在统计包中换算为百分数，与目标 BUSCO 的百分数同单位。目标百分位只纳入与实测 lineage 名称及版本后缀相同的记录。未取得目标 lineage 时，仅有一个已知 lineage 可单独汇总参考值，不能给出目标排名。NCBI 注释与本次运行的评估对象和方法可能不同。历史 v1 统计包保留原字节，不能套用 v2 的 N50 和 BUSCO 口径。

目的：评估组装候选并采纳下游使用的组装。

输入/输出：

- 要求 `assembly`。
- 评审或获批校正后更新 `assembly`。

Assembly Review 是可复用独立子图。Inventory 通过与上游产物相同的中央 `assembly` `ResourceRef` 注册已有组装。到达 Review 时，阶段验证组装和当前操作所需候选/证据，不得以裸 `fasta_path` 绕过资源契约。此契约适用于任何拥有中央交接的 occurrence 之后，包括 Assembly、Dedup、Hi-C、GapCloser、T2T、Base Polish 或先前 Review，不论字节是否改变。加载候选前验证生产者规范完成终态和唯一不可变 `resource_delivered`，再要求中央引用的候选、主输出、路径、源阶段/步骤与交付和冻结 `review_target` 一致。可变标签或单独阶段名不足。重复 occurrence 从同一不可变阶段种子的新副本开始，不采用 occurrence 专属方法配置，并以步骤产物、尝试、评审记录和 Ledger 事实区分。

注册方法：

- `assembly_review.eval.quast`。
- `assembly_review.eval.busco`。

QUAST/BUSCO 经有序共享生命周期收集。QUAST 默认无参考；manifest 可注册恰好一个 `reference_genome_fasta`，Inventory 暴露为 `reference_genome`；每次 QUAST 将其通过 `-r` 使用前绑定资产身份、大小和校验和。该运行参考 FASTA 独立于主机 NCBI 快照，与会话输入一起冻结。

BUSCO/NCBI 仅从冻结依赖 manifest 的主机数据库注册表解析。Review 要求 manifest `user_metadata.target_species` 为 NCBI 拉丁学名（如 `Solea ovata`），这是唯一运行所属物种入口；俗名、LLM 推导名、其他 metadata 键、`Genus sp.` 等未定名不参与解析。缺失/格式错误在输入准备时带 manifest 字段路径失败；无法解析的名称在配置 NCBI 快照就绪检查失败。

主机注册表拥有唯一 `databases.ncbi.reference_dir`。每个直属子目录是一份同前缀 `*.ncbi.json`、`*.ncbi.lineage`、`*.ncbi.lineage2`、`*.ncbi.tsv` 快照。就绪检查遍历全部安装子目录，以精确、同属、同科、同目后备搜索目标。完整 lineage 提供匹配词，lineage2 提供等级分类提示。选择最佳可用层级，同级优先 primary 记录更多者，再按快照目录名。全部子目录都无有用证据才失败。

BUSCO 先对选定验证快照应用确定性分类规则：精确目标 taxid 的完整 `*.ncbi.lineage`，或无精确目标时全部同属行的共同完整分类，包含 `Viridiplantae`/`Embryophyta` 时，必须选择已安装 `embryophyta_odb10`。lineage2 仅提供等级提示。不得从快照目录名、近缘物种 `Annotation BUSCO Lineage` 或主机默认推断分类；植物目标缺固定 lineage 时在冻结前阻塞。

固定植物规则不适用时，从所选快照的近缘物种 `Annotation BUSCO Lineage` 映射，与主机注册表取交集，冻结前要求恰好一个兼容已安装 lineage。该注释缺失时，将精确目标或全部同属行共同的完整 taxonomy 分类名与已安装 lineage 的类群名（去掉 `_odb` 版本后缀）匹配，只有唯一匹配才选用；同目录名、仅 lineage2、多个可用类群或版本均不能替代完整分类证据。已有注释冲突不走此后备。固定植物规则优先于更窄植物注释。快照创建/安装负责参考数据生成验证；用户无需检查行或选择 lineage。RunConfig 的 BUSCO 设置只包含执行模式和线程数，不接受 lineage 选择、数据库路径、版本或来源；主机 `default_lineage` 不作为无法解析物种的后备。Review 可接受候选、采纳另行完成的 polish/purge 动作或停止；决策绑定当前请求和类型化候选引用。

NCBI 比较证据和统计验证解析精确相同的快照字节。依赖冻结记录每个已装子快照四文件联合身份。目标解析和稳定来源失败分类共享；首个有用层级证据选择与全层统计队列构建保持各自阶段契约。

目标物种由 manifest 拥有。Inventory 将冻结拉丁学名投影为 Assembly 方法/参数共享事实，拒绝冲突 RunConfig 副本。缺失、格式错误、无法解析、BUSCO 映射歧义或主机缺 lineage，均在执行前阻止 Review；系统不编造目标、不用 LLM 解析俗名、不回退无关全局 lineage。

BUSCO 重复、大小膨胀、异常深度、证据缺失/不一致等信号保留在评估报告中。非零等待仍按既有 LLM resolver 资格决定是否自动建议；零等待按[等待模式矩阵](data-contract.md#review-wait-policy)采用当前有效交付，不以这些质量信号终止流程。工具执行失败或报告格式损坏仍报错。

Review 的 Assembly 参数质量诊断要求冻结评审目标由 Assembly 直接交付，且具备该次运行的参数尝试及可用评估指标。Dedup、Hi-C 和其他阶段产物仍走正常评审。诊断按字段名确定 BUSCO 单位：`busco_complete_percent`、`busco_duplicate_percent` 为百分数，`busco_complete_ratio`、`busco_duplicate_ratio` 为比例。原生 `complete_percent`、`duplicated_percent` 投影到显式百分数字段。较早的无后缀 `busco_complete`、`busco_duplicate` 也按原生百分数解释，不按数值大小猜单位；同时存在时依次采用显式百分数、显式比例、无后缀字段。诊断仅写当前 Review，不改写原始指标、Assembly 尝试或候选序列。

### 质量警告与交付归因

`quality_observations` 只记录成功执行后的质量观察。执行失败沿用原有 `signals.failed` 和执行证据，不生成空的质量记录。`calcuts` 的阈值复查提示、BUSCO 内部终止密码子警告可以同时具有 `execution_status = success` 和 `quality_status = warning`。保留候选、尝试、原文及运行内来源路径。BUSCO 显式计数优先，已知分子且原文省略分母时使用完整标记数。无法提取的计数留空。`no_known_warning` 只表示在已检查的文本中未匹配已知提示，`unknown` 表示证据不足。两类观察都不更改现有审批、失败和重试规则。

评审包使用已有的 `candidates[]`，每行的 `primary_output_ref` 与该候选的指标、信号状态和来源一起保存。按 `artifact_id` 关联产物索引，候选名称可能跨步骤重复。工具警告保留在生产阶段的产物来源中，`inspect --trace` 按 `workflow_step_id` 将其投影到 `reports/session_summary.json` 的 `stages[].quality_observations` 和 Markdown 对应步骤。重复阶段的观察各自归属，顶层不重复存储。评审包展示本次评估的信号告警。旧会话缺失证据时标为未知。

最终交付取自 `inspect --json` 的 `final_assembly`。按 `primary_output_ref` 和索引里的 `dependency_refs` 回查来源，缺少唯一来源时停止推断。阶段是否完成、候选是否被评审、结果是否采纳分别依据执行记录、评审包和交付记录。常规去重沿用原有 FASTA 校验。跨运行分析遵循[同机 Coding Agent 分工](../topics/system-map.md#local-cli-agents)。

## 7. Hi-C Scaffolding

目的：生成并评审染色体级 AutoHiC 组装。

输入/输出：

- 进入时要求 `assembly`、`hic_reads`。
- 采纳决策后重新发布中央 `assembly`；采用 AutoHiC scaffold 或人工 FASTA 时登记新候选，沿用输入时保留原字节和候选关系。

注册方法：

- `hic_scaffolding.candidate.autohic`。

只有到达冻结 occurrence 才运行。缺组装时仍以明确失败终止；已解析出输入组装后，缺配对 Hi-C/配置、参数准备失败、执行或收集失败均可进入人工结果门，不改写为自动跳过或 AutoHiC 成功。AutoHiC 拥有 Juicer/3D-DNA 与模型辅助校正流水线。L2 可调整限制性内切酶、编辑轮次、校正开关、错误阈值。顾问模式每个结构有效稀疏推荐都需参数审批；显式确定性基线按[策略契约](recommendation-policy.md)批准初始尝试。只有不可变参数审批/采纳门将当前 occurrence 暂停为 `blocked_human`。操作者可采纳工具结果、保留旧组装、提交自己的 FASTA，成功结果还可请求新参数尝试；执行失败自动重试仍遵循原策略和预算。

采纳 scaffolding 时验证当前候选与主产物，在替换中央资源前于当前 occurrence 发布派生 executed candidate；不可变采纳决策标明该候选。保留旧组装保留字节和关系，但在当前 Hi-C occurrence 下重新发布中央引用。

`use_manual_assembly` 将提交的 FASTA 和可选 `.hic` 先保存为不可变产物，再通过同一 review intent/application 协议登记人工候选；提交即采用并进入计划下一阶段。只验证 FASTA 基本可用性，不要求 AGP/`.assembly` 或片段映射，不检查染色体结构或 `.hic` 配套关系。输入及 AutoHiC 产物/失败证据保留，AutoHiC 方法失败或未执行的事实不变。零等待失败请求没有可自动采纳产品，保留人工等待，不静默沿用源。

冻结就绪验证输入、本地工具、模型、声明输出位置，不预检尚未生成文件。进程成功且首次新发布前，收集要求所有冻结 `expected_outputs`（FASTA、`.hic`、`.assembly`、HTML）为文件，或已有匹配尝试的索引发布可恢复。缺任一且无恢复记录，则以 `failure_kind: collect` 结束工具尝试，不产生可采纳的 AutoHiC 候选、评审包或产品发布；父阶段仍可打开人工结果门。发布非事务：后续存储失败可留下早先已索引孤儿；孤儿不具有 `attempt_succeeded`、`artifact_registered` 语义，不自动重试或回滚。

只读路线报告分别展示 `workflow_status` 和工具执行覆盖 `status`。已完成会话且 Hi-C 物化交付的候选方法为 `hic_scaffolding.manual_assembly` 时，`workflow_status` 为 `completed_with_manual_hic`，`manual_hic_adoptions` 列出对应交付；沿用较早的人工候选不记为本次新提交。AutoHiC 失败/未执行仍保留在覆盖缺口，报告退出码继续按工具执行覆盖判定，不因人工接管而冒充工具成功。

## Finishing 顾问共同契约

GapCloser、T2T、Base Polish 的新 RunConfig 默认 `recommendation_mode: advisor`，初始预检冻结对应 `<stage>.eval.quast` 与生物方法；无本地执行授权仍不得运行。每阶段对源及全部已完成候选做同设置 QUAST，将原生校验/端部支持/前后比对报告纳入结构化请求。run/accept/keep_source/human_review 均经 `finishing_recommendation` 持久门禁，人工或自动遵循[等待模式矩阵](data-contract.md#review-wait-policy)；已完成候选按 attempt_N 精确选择，非法响应、跨阶段参数、重复配置、越预算与不可用候选禁止执行。解析和阶段语义错误写入不可变请求的 `recommendation_error`；零等待遇错退出，不将未执行阶段伪装成保留源成功。预算已耗尽时零等待直接生成明确保留/采用的策略记录，不请求新参数。max_attempts（默认 3）存入不可变设置引用，checkpoint 中的副本不能扩预算。

每次尝试从同一已验证源组装开始；attempts/NNN 隔离工作及产物，设置/请求/响应/assessment 都落盘。批准决定、源、推荐、历史与工作流 occurrence 在生成脚本前复核，执行依赖包含批准/推荐引用。恢复复用已发布响应和共享 Runner 证据。结算只在整个循环终止时聚合一次方法处置，防止多轮 disposition 冲突。采纳早先候选时交付其主输出与比较证据。

Dedup 与 finishing 的 QUAST 收集共用结构校验：Assembly 标题、精确有序的冻结候选列、至少一行指标、完整且等宽的表格。报告不合格属于预期收集失败，记录 QUAST 尝试失败并停止阶段；不能归责给已成功并收集的生物方法，也不能把旧报告作为本轮成功证据。

T2T 顾问要求 auto_patch，结果经持久门禁采用；零等待采用有效候选，无候选沿用输入。RunConfig 校验拒绝 advisor 与 manual_review/propose_only 的组合；这两种补丁模式仅用于 deterministic_baseline。源请求含端部 motif-copy 测量；反馈含扫描、过滤前每条 PAF 两端的 MAPQ/重叠/距离/尾部基序测量及全部拒绝原因。独立 alignment_observations.tsv 绑定冻结尝试、执行与 PAF，不改变补丁候选表语义；统计遍历全部行，最多 100 行示例，拒绝计数按比对端而非唯一读段计算。候选优先按 JSON supporting_read_ids 去重计数，兼容旧 supporting_reads 展示字段；投影为 supporting_read_count。数值汇总覆盖所有行，包括小数指标，质量状态与原因进入顾问反馈。最终报告重用所选轮次的冻结输入。Base Polish 暴露 Racon window/error/scoring 的有界参数，每候选只跑一轮。顾问必须将同批校正读段一致性视为样本内证据，不据此宣称独立 QV 或默认无限校正。

`deterministic_baseline` 对 GapCloser/Base Polish 使用操作者配置单轮；对 T2T 使用冻结目录 L0、空 L2 的 schema-3 策略批准单轮，不调用阈值或基序模型，也不建立交互式 `parameter_approval` 门。默认 finishing 有自己的[任务证据契约](data-contract.md#finishing-task-evidence)，不沿用 schema-3 参数 manifest。新 RunConfig 明确选择 advisor 或 deterministic_baseline；T2T advisor 只能进入 finishing，baseline 执行只能加载 `source=policy` 的 schema-3 已批准链。真实工具与真实样本验收是独立门禁。

## 8. GapCloser

目的：用明确分类的长读段通过 TGS-GapCloser 填内部 N 缺口。`gapcloser.route=hifi_no_error_correction` 选择 PacBio HiFi，并使用无错误校正路线 `--ne --tgstype pb --minmap_arg '-x asm20'`；`gapcloser.route=ont_racon` 选择 ONT，使用 `--tgstype ont` 的路线并以 Racon 做错误校正。未知平台、未声明平台和 route 与读段不匹配都拒绝，不重新分类；长度过滤后的含噪读段不推断为已校正读段。省略 route 时保持旧的完整当前纯 HiFi 约束。

注册方法 `gapcloser.tgs_gapcloser` 通过现有解析器消费当前已验证候选与 route 选定的平台集合。验证 plain/gzip FASTA/FASTQ 并规范化为运行内 FASTA，索引输入记录保留源身份。原组装和读段不覆盖。`ont_racon` 的方法环境在条件预检中额外要求 Racon；HiFi 无纠错路线不因该条件额外要求 Racon。每 occurrence 独立工具目录，因为上游工具使用固定 checkpoint 标签。

默认 advisor 根据源缺口、QUAST 和历次填补/校验报告推荐完整参数；显式 deterministic_baseline 使用 RunConfig 操作者设置，单轮无 LLM。执行用共享 freeze/run/collect。原生 1.2.1 两项产品 `.scaff_seqs`、`.gap_fill_detail` 必需；上游 README 后缀不同，适配器遵循[已核验上游源码](https://github.com/BGI-Qingdao/TGS-GapCloser/tree/e1a7e01c6259e6651a8007e4e4c3b887bef38b19)。收集校验 scaffold 身份、片段坐标、复制源序列与 N 段，发布输入/输出缺口数和长度报告。这证明结构一致，不证明共识准确或生物学改善。无内部缺口 scaffold 必须不变；未填 N 段消费相同源 N，不能丢弃源前后缀。插入序列和重叠闭合（含无 F 段的相邻 S 段）必须在保留锚点间恰好桥接一个内部源缺口。只可修剪该缺口侧翼，并报告移除碱基。

Advisor 使用 finishing_recommendation 门批准新 run、选择已完成候选或保留源。单轮基线使用 gapcloser_adoption 门，提供 accept_candidate、keep_prior_assembly、stop_human_review。零等待采用有效结果；非零等待的结果采用仍由人工决定。只有验证后的采纳替换中央资源；保留则 reused 交付。缺本地授权拒绝。组装无内部缺口时复用当前候选，不运行工具，方法记 skipped。执行后填零缺口是合法报告结果，不代表改善。真实工具验收与 fixture 集成分开报告。

接受的位置/交接设计：

- 完整推荐在 `hic_scaffolding` 后、`t2t` 前放 `gapcloser`。
- 已实现阶段要求当前中央 `assembly`。
- 成功采纳发布 occurrence 所属候选，替换供 T2T 或后续 Review 消费的中央交接。

后续 Review 绑定此 GapCloser 交付；后续 Base Polish 消费采纳或保留的组装。

## 9. T2T Finishing

六项数值阈值由 `app/schemas/t2t.py::T2TThresholds` 唯一定义，finishing 顾问提案与冻结执行输入共用严格校验：`min_motif_copies`、`terminal_window_bp`、`min_overlap_bp`、`min_supporting_reads` 至少为 1，`max_target_terminal_distance_bp` 至少为 0，`min_mapq` 范围为 0–255。Baseline 目录只拥有默认值、补丁模式及执行应用绑定，不提供 L2 调整入口；目录默认值在冻结执行前也必须通过同一阈值校验。

目的：检查端部端粒证据，保守延长受支持的组装末端，不覆盖输入 FASTA。

输入/输出：

- 要求当前采纳 `assembly` 和 `long_reads`。
- 消费完整有序、保留平台的长读段集合，包括 ONT、PacBio HiFi、CLR、CycloneSEQ。
- 评审后重新发布中央引用，只有选定物化补丁才改变字节/候选关系。

T2T 消费到达该冻结 occurrence 时的中央组装，不直接消费 `hic_reads`。`t2t.assembly_fasta_ref` 仅是当前中央组装相等断言，不能绕过早先采纳。

注册方法：

- `t2t.alignment.minimap2`。

阈值推荐或扫描前，finishing advisor 从规范物种事实解析并验证端粒基序；已提供 `species_facts.telomere_motif` 直接验证并经证据链记录，否则该 advisor 才可从提供学名调用基序解析。缺身份、模型未解析、当前 schema 之外的 motif/config checkpoint 字段均拒绝，不能成为基序证据，也不假定常见重复。Advisor 将验证后的基序与来源绑定到 finishing 设置及每轮 `frozen.json`，以 `finishing_recommendation` 持久批准完整阈值，人工或自动动作遵循等待模式矩阵。Deterministic baseline 仅接受已提供基序，绑定 schema-3 策略证据，策略批准空 L2，解析目录 L0 后扫描或运行 minimap2；未提供基序明确失败。读段在一个冻结尝试内按平台预设分组，生成一份合并不可变 PAF。支持数量使用批准阈值，候选构建还受版本化聚类规则和计算预算约束；这些规则不是结果采纳门禁。记录来源归属、尝试/执行绑定的候选与验证产物。

`auto_patch` 先创建验证候选；advisor 经 finishing_recommendation 比较/选择，单轮基线经 t2t_review 采纳（零等待自动，非零等待人工）。采纳前不改变共享 assembly。反链尾部转为目标正向；非零接合距离先修剪目标再延长。歧义、嵌合、重叠或冲突证据不静默物化，源 FASTA 永不覆盖。

采纳改变组装时，T2T 验证当前候选与精确补丁主产物，发布绑定不可变采纳决策的派生 executed candidate 后替换资源，保留前驱候选和主输出谱系。保留旧组装则字节/关系不变，在当前 T2T occurrence 下重新发布引用。

当前执行实现由 `algorithms.py`、`reconstruction.py` 与 `script.py` 分工承担。Manifest 的角色及平台声明决定输入集合与预设，不按样本名称或文件名推断。全部符合角色的输入进入按平台分组的 `alignment_reads.*.fa`；信号筛选表仅作为观测，不再决定是否执行。没有信号不等于没有输入。

`script.py` 将实现源码快照嵌入冻结脚本，一次共享 Runner 尝试包含输入映射、POA 候选构建和完整候选的回贴统计。Collector 只校验、发布和收集产物，不启动额外工具；恢复不从当前仓库重新导入执行实现。脚本仍依赖原解释器路径及外部工具环境，不能据此承诺跨主机直接重放。运行元数据记录实现 profile、计算上限、聚类规则及工具/库版本。

产物包含原始 PAF、`reconstruction.json`、`reconstructed_assembly.fa`、`representative_baseline.fa`、`consensus_extensions.fa`、`readback.paf` 和 `readback_validation.tsv`。无候选时两个对照文件允许为空，验证表必须保留表头；最终交接沿用输入。Collector 在成功结算前检查结构、候选/计划集合及完整输出 SHA-256 绑定。异常、缺失或损坏不能转为“成功保留输入”。

当前 POA 只处理排名第一的兼容分组：每端最多检查 256 条去重输入，单组构建最多使用 64 个独立来源、每条尾部不超过 50,000 字符，累计图长与下一条输入长度的乘积不超过 25,000,000。超限及无法共同锚定会保留拒绝原因，不自动放宽规则或改用另一分组。代表输入对照不是独立的第二种方法；多方法切换尚未实现。

验证统计属于同源输入一致性，质量提示不作为零等待的否决理由。零等待采用通过基本有效性校验的完整候选；没有新候选沿用输入。人工采用也绑定完整候选集合，不能直接采用子集并复用原完整候选的验证结果；物化文件必须与已验证输出哈希一致。部分采用需要重新执行验证，目前未提供该分支。

顾问提案可附带按目标诊断和方法适用性。诊断记录 `target_id`、产物引用、不确定性和下一步动作；方法记录注册方法、是否适用、原因和不可用原因。已有尝试后再次 `run` 必须填写 `expected_new_evidence`，只改参数且不说明新增证据会被拒绝。方法适用性目前只进入诊断和请求证据；执行器仍固定为 `t2t.alignment.minimap2`，任何 `switch_method` 或 `next_cluster` 动作都会被拒绝，不会伪造方法切换。质量状态不改变零等待的采用或沿用动作。`reconstruction.json` 使用独立格式版本 `t2t.reconstruction.v1`，不兼容版本在收集时失败。

当前游标使用 `alignment_reads_fasta_refs`；旧版 `telomeric_reads_fasta_refs` checkpoint 没有迁移器，升级前应结束旧运行，新实现从新会话开始。历史不可变产物不重写。

## 10. Base Polish

使用一轮 minimap2/Racon 校正当前已验证组装的替换和小 indel。`base_polish.read_platform` 选择 `pacbio_hifi` 或 `ont` 子集，分别使用 `map-hifi` 或 `map-ont`；字段省略时保持旧的完整当前纯 HiFi 约束。固定方法 `base_polish.racon`，规范化以唯一 ID 保留每条读段。Racon 使用 `--include-unpolished --no-trimming`，scaffold ID 必须不变。Advisor 推荐 window/error/scoring 配置，每个候选从相同源开始执行一轮；deterministic_baseline 使用操作者参数单轮。两者都不声称必能改善高质量组装。

采纳前，同一选定平台读段以相同 minimap2 `map-hifi` 或 `map-ont`（均带 `-c --eqx --secondary=no`）设置映射源和候选。两个 PAF、候选 FASTA、工具版本、源绑定比较报告必需。报告比对读段数、映射碱基、碱基一致性、目标覆盖、scaffold/缺口/长度变化，并明确独立 QV 缺失。PAF match/block 计数须与 eqx CIGAR 一致，计入 minimap2 从这些统计排除的歧义碱基 `nn`。它是样本内比对一致性，不是无偏错误估计；一致性或 N50 更高都不自动批准。缺失/畸形产物在门禁前收集失败。

Advisor 使用 finishing_recommendation，单轮基线使用 base_polish_adoption；两者支持人工采纳、保留源、停止，advisor 还可批准新配置或选择早先候选；零等待则采用最新有效候选，无新结果沿用输入，并且不再调用结果顾问。采纳才改变资源；保留源发布 reused 交付。两个替代项与比较都是不可变产物。交接保留另一个候选，使后续 Review 即使在保留源之后，也用该 occurrence 相同 QUAST 设置/BUSCO lineage 评估两者；最终 Review 可选任一个。缺评估信号显式保留，不是质量通过。QUAST 参考相关错误、BUSCO 完整/单拷贝/重复/片段/缺失计数补充连续性；没有独立参考/读段真值则共识 QV 未测。

前后 PAF 的逐条校验仅消费序列长度索引。临时磁盘索引在读入序列时同时保存长度；scaffold 长度表在比对校验前读取一次，读段长度通过磁盘视图查询。成员、长度、坐标和 CIGAR 检查不加载整条序列；实际序列仍用于 scaffold/缺口汇总和修改比较。该索引仅是调用期间的临时数据，不替代冻结证据。

接受的位置/交接设计：

- 完整推荐在 `t2t` 后放 `base_polish`。
- 要求当前中央 `assembly` 及选定方法所需抛光证据。
- 成功采纳发布 occurrence 所属抛光组装作为中央交接。
- 后续最终 `assembly_review` 绑定精确 Base Polish 生产步骤。

服务器验收路线显式授权全部请求 occurrence。验收区分真实进程证据、声明方法 skip、验证阶段交付、质量评估、人工决策。只有 FASTA 或完成会话不足以证明全路线执行。收集证据必须标明完整索引输出；早先成功尝试不能抹除方法最终失败/skip。

同一只读诊断按输入运行的冻结 RunConfig 审计精确 occurrence 序列，不另设范围参数。contig、Hi-C、finishing 等操作范围由对应 RunConfig 决定；切片不报告为完整路线覆盖。独立切片经 Inventory 注册源 FASTA，验证首个工具消费该候选主输出。终态 Review 要求每个候选均有 QUAST/BUSCO 执行与收集指标。Base Polish 执行后进入 Review 时要求同设置不可变源/所选抛光对；advisor 未执行便保留源时，仅评估源并标记 not_executed_source_retained，不算 Racon 执行覆盖。无 Review 时明确无最终 QUAST/BUSCO 质量评估。合法 skip 仍使工具执行覆盖不完整。

单阶段 Hi-C 范围可比较执行后采纳门的只读审计与分离恢复后完成审计，绑定同一会话、冻结输入和请求，要求 attempt-start 事件、执行证据、收集输出哈希不变。它是执行回放检查，不是生物学验收，也不防御操作者故意伪造基线。参数重试是新执行，不能通过不重跑断言。

序列语法由 `app/stages/sequences.py` 统一：FASTA 与多行 FASTQ 均校验非空标识、非空 IUPAC DNA 和完整质量长度；gzip 按内容标识识别，非 IUPAC 字符拒绝。T2T 负链定向使用完整 IUPAC complement，端部支持与 PAF 算法独立于图节点。Finishing 观测逐 scaffold 扫描，完整统计不受 100 条示例上限影响。GapCloser/Polish 成对校验使用调用范围临时 SQLite 序列索引，保留重复身份、完整覆盖与坐标检查；索引不是运行持久证据。Polish PAF 区间排序在临时索引完成，来源与结果仍发布为原有不可变证据。

Finishing 游标按 phase 校验必需引用：建议必须有评估，阻塞必须有推荐，执行必须有决策和参数，完成必须有采纳候选与决策。尝试终态、方法处置、阶段结算仍各自独立。
