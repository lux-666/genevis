<a id="parameter-recommendation"></a>

# 参数推荐

本操作者指南说明 Gene Agent 请求方法参数时会发生什么，以及如何评审结果。精确模型 DTO、JSON 响应结构、schema 版本、持久化图和重试不变量仅由[参数推荐契约](../architecture/reference/parameter-recommendation.md)维护。子系统说明见[参数推荐](../architecture/topics/parameter-recommendation.md)。

<a id="where-recommendations-appear"></a>

## 推荐出现的位置

Assembly、AutoHiC 在执行方法确定后可请求稀疏参数，先持久化再通过 `parameter_approval` 门禁展示。GapCloser、T2T、Base Polish 默认 advisor 使用 `finishing_recommendation`：先评估源，每轮执行后将源和全部候选证据反馈，提案可运行新配置、采纳已有候选、保留源或转人工判断。

模型提出参数，不批准参数、不另选方法、不路由工作流、不启动进程。模型响应格式错误或不可用时拒绝，不静默回退到目录默认值。

<a id="what-the-operator-reviews"></a>

## 操作者评审内容

门禁处检查：

- 所选阶段、方法与工作流 occurrence。
- 本次尝试的精确稀疏参数映射。
- 可选模型摘要和持久化生物学依据。
- 数值是否适合目标读段、物种、基因组目标、资源和重试上下文。
- 省略值应保持为已提供事实、执行器默认还是工具默认。

HiFi hifiasm 的参数顾问使用 PQF V5.1。每次返回两套独立配置，**审批和执行只使用 `exploratory`**。`recommended` 仅供对照。即使探索方案改动更少或为空，也不会继承对照参数。两套配置都要通过校验，任何一套无效都会停在响应错误状态。可在 `gene-agent inspect --json` 的 `assembly_advisors.parameters.calls[]` 中核对 `selected_track`、`parameter_count` 和 `recommended_parameter_count`。hifiasm ONT、Flye、NextDenovo 沿用单轨。

Assembly 通过一次强制函数调用提交探索候选和依据。Assembly 和 AutoHiC 的空参数提案都按原流程审批，省略的键不会自动继承前次尝试。

使用 `gene-agent` 技能时，Coding Agent 在生成运行配置时填写已知的作业资源。`assembly.threads` 控制执行线程数，`assembly.memory_gb` 是供顾问参考的内存预算（十进制 GB），不强制限制内存。可用 `assembly.output_goal` 表达单套主组装（`collapsed_primary`）或分相单倍型（`phased_haplotypes`）目标。该字段不改变已确认路线。已知的近交、接头处理及污染等信息可填入 `assembly.sample_evidence`，未知项留空。

要离线复查 Assembly 参数调用，请保留同目录的请求、响应、输入快照和依据快照。以下命令使用冻结目录重放解析，无需密钥，不执行组装。省略 `--offline` 会调用已配置的模型。

```bash
python -m app.diagnostics.parameter_recommendation_smoke --offline \
  --model-request /path/to/model_request.json --output-dir ./probe
```

Finishing 的 run 提案必须包含该阶段完整参数形状，accept 指定已完成 attempt_N，keep_source/human_review 不带参数。应用不会背着操作者修正异常值；命令构造仍可拒绝无法安全表达的值。

<a id="approve-or-reject"></a>

## 批准或拒绝

附着运行时遵循门禁提示。Assembly/AutoHiC 的冻结评审策略允许有资格的前台倒计时。Finishing 门仅人工确认，每个 run/accept/keep 动作均绑定请求，不自动执行；非法或越预算提案转人工选择。详细动作见[finishing 验收](run-and-recovery.md#base-polish-and-t2t-acceptance-points)。

GapCloser/Base Polish 的 `deterministic_baseline` 是操作者参数单轮路径。T2T 同名基线要求已提供端粒基序，不调用任何模型；使用目录 L0、空 L2 和 schema-3 策略请求与批准记录冻结后执行单轮，不建立交互式 `parameter_approval` 门。候选采纳仍使用 `t2t_review`；`manual_review` 可逐条选择补丁。默认 T2T advisor 进入 finishing。

进程中断后，按[运行与恢复](run-and-recovery.md)检查和恢复。后续 `review` 或 `resume` 是人工恢复，不重建过期前台计时器。

拒绝推荐不创建执行尝试。支持重试的阶段稍后重试时产生可独立评审的新推荐，其模型上下文可包含早先尝试的有界证据。

<a id="audit-evidence"></a>

## 审计证据

Assembly/AutoHiC 和 T2T baseline 的参数证据使用 schema-3 快照/manifest/批准尝试链；确定性 baseline 保存空 L2 策略证据和批准记录，并显式标记模型未调用。默认 finishing 使用阶段共同的 settings、request/response、assessment/history 引用和 T2T `frozen.json`，审批绑定到这些引用，不使用 schema-3 参数 manifest。两者复用 ArtifactRef 完整性、共享 intent/application 审批和执行生命周期；完整布局见[运行数据契约](../architecture/reference/data-contract.md#finishing-task-evidence)。

通过会话摘要或产物索引定位当前推荐；不要原地编辑已存推荐文件。哈希、身份、阶段/方法和前驱不匹配均拒绝。

精确文件名、schema 版本、接受的响应字段、来源优先级、T2T 基序解析规则和重试链不变量不在此重复；调试或修改时使用参考契约。

<a id="parameter-recommendation-smoke"></a>

## 参数推荐烟测

使用一次真实 Assembly `model_request.json` 及相邻 `input_snapshot.json` 运行单请求烟测，检查请求解析、目录校验和原始响应保存；该诊断不批准参数或启动组装：

```bash
python -m app.diagnostics.parameter_recommendation_smoke \
  --model-request /path/to/model_request.json \
  --output-dir /path/to/new-smoke
```

参数请求的完整证据边界见[推荐契约](../architecture/reference/parameter-recommendation.md#assembly-case-evidence)。

<a id="iterative-purge_dups-recommendations"></a>

## 迭代 purge_dups 推荐

在已有 RunConfig 中启用去冗余顾问（JSON 片段）：

```json
{
  "assembly_dedup": {
    "automatic_purge_approved": true,
    "threads": 8,
    "recommendation_mode": "advisor",
    "recommendation_output_method": "json_schema",
    "max_attempts": 3
  },
  "review_policy": {
    "stages": {
      "assembly_dedup": {"max_blocked_seconds": 300}
    }
  }
}
```

请求的 `assembly_dedup` occurrence 还需 `allow_local_execution: true`。按 [envs.yaml.example](../examples/envs.yaml.example) 在主机环境文件配置 `assembly_dedup.eval.quast`。顾问启用时就绪检查包括 QUAST 和 LLM 端点。现有配置保留单次运行的 `deterministic_baseline` 路径。

阶段先用 QUAST 评估原始草稿；每次获批 purge 尝试后，将原始草稿与全部完成候选一起评估，使用稳定 `source`、`attempt_N` 标签。LLM 接收完整 QUAST 表、实际执行脚本、历史配置和推荐，没有固定指标评分。缺失 BUSCO 或 k-mer 证据明确标为不可用，不阻止基于 QUAST 的推荐。

推荐可提出新尝试、采纳早先候选、保留原始草稿或请求人工判断。支持设置为 `read_depth` 与 `self_alignment` 策略、`asm5`/`asm10`/`asm20` 自比对预设、`end_only`（`get_seqs -e`）。自比对策略省略读段映射、`pbcstat`、`calcuts` 和 `purge_dups -2 -T/-c` 选项；这是一种替代配方，不代表总有更好生物学效果。

每项提案都通过既有评审系统打开 `dedup_recommendation`：

- `follow_recommendation` 应用精确持久提案；在满足冻结策略和 resolver 资格时，前台倒计时可自动执行提案的 `run`、`accept` 或 `keep_source` 动作。
- `accept_candidate` 显式选择已完成 `attempt_N`。
- `keep_prior_assembly` 交付原始草稿。
- `stop_human_review` 停止该 occurrence。

既有 `max_blocked_seconds` 控制确认：`-1` 无限等待，`0` 立即使用合格前台 resolver，正值等待指定秒数。超时可遵循已存推荐并执行其合格的 `run`、`accept` 或 `keep_source` 动作，不生成替代提案或覆盖无效提案。显式人工选择仍可覆盖建议；前台进程退出后，后台经过时间不会产生自动审批。

`max_attempts` 接受 1–10，计数 purge 执行，不计模型调用或 QUAST 评估。最终评估仍可推荐采纳哪个已完成候选。重复配置和超预算尝试被拒绝。无效模型输出将结果选择交给操作者。执行或收集失败停止 occurrence，不静默采纳未经评审结果。

每次尝试从同一原始组装开始，使用独立目录。允许空 `dups.bed`。保留 purged FASTA、输出的 haplotig FASTA（如有）、推荐、审批、QUAST 报告和执行证据。选择早先候选只改变最终交付，不改变这些产物。

<a id="operator-owned-inputs"></a>

## 操作者拥有的输入

物种身份仅属于 manifest `user_metadata.target_species`，使用 NCBI 拉丁学名。RunConfig 不重复 `shared_parameters.species_facts.scientific_name`；运行时将 manifest 身份投影到规范推荐事实。RunConfig 可独立提供其他事实，例如 `shared_parameters.species_facts.ploidy`；该值驱动 GenomeScope 和 Hifiasm `--n-hap`，学名仍来自 manifest。明确 Hi-C 设置、重试策略、T2T 读段声明留在各自 schema 拥有的输入中。

从 [`examples/`](../examples/) 中符合 schema 的文件开始，通过正常 `gene-agent run` 边界验证。推荐和示例值不能静默成为额外 RunConfig 校验规则。
