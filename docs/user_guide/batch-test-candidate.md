# Gene Agent 批测前验收 · 0.1.0a7.dev13

这是开发候选版，不是正式发布。**本页给验收人，不给被测 Agent。** 只在新环境和新数据目录试跑；旧会话继续使用原版本，不迁移 checkpoint。不要把下面的判据写进测试提示。

## 交接包与环境

在测试机将交接包解压到新目录，用独立的 Python 3.12 环境安装。若已安装旧的同版本构建，按 `BUILD_COMMIT` 和 `SHA256SUMS` 区分，重新安装 wheel 并同时替换 Skill。交接包不是离线依赖镜像，需要可用的 Python 包源或本地缓存。以下命令在交接目录执行：

```bash
sha256sum -c SHA256SUMS
cat BUILD_COMMIT
python -m pip install -c ci.txt ./gene_agent-0.1.0a7.dev13-py3-none-any.whl
# 仅在复用依赖已经匹配的测试环境时执行下一行
# python -m pip install --force-reinstall --no-deps ./gene_agent-0.1.0a7.dev13-py3-none-any.whl
python -m pip check
unzip -q gene-agent-skill-0.1.0a7.dev13.zip -d skill
test "$(gene-agent --version)" = "$(cat skill/gene-agent/VERSION)"
```

将 `skill/gene-agent/` 整体替换到各外部 Agent 读取的 Skill 位置，不同时启用两版。两个模型分别用空工作目录、新会话、同一份主机条件与输入；不要提供仓库、历史配置、开发者提示或本清单。模型与案例库用主机私有配置，不把凭据写进草稿或报告。保留 CLI 和 Skill 的版本、包哈希及实际模型标识。

### 首次使用或换会话：先检查，再决定是否配置

先运行 `gene-agent bootstrap --check`。无需输入文件、预先创建 YAML 或导出变量。检查只读，返回 JSON；不调用模型、不启动工具。

- `configured`（0）：复用，不重新配置。它不是工具或模型就绪证明。
- `missing`（1）：先问有无旧映射。确实没有时，经同意在真实终端运行 `gene-agent bootstrap`，按提示填写并确认预览。取消不得写入。完成后重跑只读检查。只做规划时可以推迟配置。
- `invalid`（1）：核对返回的路径及原配置，未经确认不覆盖。

全新 wheel 默认使用 `~/.config/gene-agent/envs.yaml`（可由 `XDG_CONFIG_HOME` 指定配置根目录）。已有其他位置的映射时才用 `GENE_AGENT_ENVS_CONFIG` 指向原文件。新会话核对 `plan.configuration` 中的映射路径、模型和各自来源；仅在旧终端导出的设置不会自动持久化。

### dev13 修复复测

- 用原来的主机案例目录和 Baseline 草稿执行 `plan --json`，务必传入 `--run-config`。方法和参数顾问均为 `deterministic_baseline` 且未显式指定目录时，预期 `configuration.case_source` 为 `disabled`、`case_directory` 为 `null`。即使建议的阶段顺序与草稿不同，也应保留 `assembly.disable_cases=true`。阶段差异仍需单独核对。
- 同一环境切回 Astra 草稿，启用顾问并沿用主机案例库时，预期来源为 `host`。显式指定目录时应为 `run_config`。
- QC 分派前保留环境检查。单条探测首次超时会记录警告并重试一次，连续两次超时才报告该探测失败。检查日志时区分探测重试和计算任务重启，计算参数与资源预算不变。

### dev13 组装参数推荐回归

- HiFi hifiasm 的参数顾问采用 **PQF V5.1 双轨，执行 exploratory**。保持原测试条件时，在启动进程前设置 `GENE_AGENT_LLM_TEMPERATURE=0` 并核对 Astra 模型标识。模型配置沿用测试机设置，包中不包含密钥。
- 检查 `model_request.json` 中的用户消息包含 `proposal_mode=pqf_v5_1`。有有效直方图时，检查 `kmer_spectrum` 的平台归属。核对 `model_response.json` 中两套方案，确保 `inspect --json` 显示 `selected_track=exploratory`，且 `frozen_parameters.json` 的 `l2_approved` 与探索方案一致。主推仅供对照。任一方案非法都不应生成执行命令。

- 新会话先检查 `gene-agent plan --json` 的 `case_directory` 和案例数。使用测试机的 `GENE_AGENT_CASE_DIRECTORY` 或 `assembly.case_source` 指向原案例库，确认 `assembly.parameter_advisor` 为 `advisor`。
- 实测时保留同一样本、输入文件、hifiasm 构建和计算资源的记录。用独立目录保存各次命令和产物，比较总长、连续性、完整度、重复及结构错误。参数数量和推荐一致率只反映推荐行为。

- 同时更新 CLI 和 Skill。核对 Coding Agent 是否按执行环境的实际配额填写 `assembly.threads` 和 `assembly.memory_gb`。内存预算只用于推荐。单独检查 `assembly_context.output_mode` 和用户指定的 `output_goal`。
- 用新 QC 和 Survey 产物核对读长与质量分位数、短读段占比和实测 k-mer 峰。历史请求缺失的指标不会自动补齐。
- 在 `model_request.json` 的用户消息中检查 `adjustable_parameters` 的说明与默认值。若能查看脱敏后的 API 请求，再核对 `tools[0].function.parameters` 中的参数名、类型和范围。两处不应重复字段说明。
- 检查案例里的原生设置与可比观测。相同工具省略重复参数解释，跨工具仅解释实际出现的设置。调参案例沿用原有检索预算，多条弱匹配可以同时入选。

- 用新会话复用同一批输入、模型和外置案例库，记录实际生效的案例目录、组装路线和检索结果。交接包只包含 CLI、Skill 和验收资料。外部工具、论文案例和模型凭据沿用测试机配置。
- 检查原环境映射是否使用 `genome_survey.model.genomescope` 和 `genomescope.R`。模板随 Skill 分发，位置为 `gene-agent/templates/envs.yaml.example`。先对照差异，保留本机路径。二倍体 Survey 使用 GenomeScope 1，读长由系统取得。倍性和大小分别传递。
- 要测试专家估算，请在运行配置中开启 `genome_survey.expert_review`。检查 `genome_survey_result` 的原始测量、专家回复中的 `genome_size_bp` 与最终采用值。清单中已提供的 `genome_size_estimate` 优先。
- 在带 WGS 和 HiFi 或 ONT 的样例上，对照参数请求中的 `facts.genome.survey_assessment`、`assembly_context.long_read_profiles`、读段 QC、`knowledge_evidence.cases` 和 `method_decision.fixed_options`。记录模型实际收到的内容。
- 核对 `summary` 给出的方案和假设，再看 `missing_info` 里的待确认项。`inspect --json` 中的 `assembly_advisors.parameters.calls[]` 应将指定取值记为 `explicit`，沿用默认配置记为 `defaults` 和 `parameter_count=0`。调用失败单独记录。
- 比较推荐、批准和最终命令。待确认项只供查看，沿用原 `parameter_approval` 和 `review_policy`。等待为 0 时应直接批准有效方案。核对固定输入是否保留，确认没有为待确认项再开一次评审。

### dev13 首次实测注意事项

1. `bootstrap --check` 的范围是 `mapping_only`，运行环境为 `not_checked`。如果拟写入的所有方法环境都不可用，向导会在保存配置和凭据前停止。部分工具缺失时仍可保留映射，需按实际目标重新检查草稿。
2. 由 Agent 捕获 JSON、稍后在独立终端运行时，给 `plan` 加 `--launch-context terminal`。无人值守执行用 `--launch-context noninteractive`。默认检查当前终端。读取 `launch.review_waits`。有非零等待时，正式启动要求输入输出都连接终端，不能把 stdout 重定向或接入管道。
3. 启动进度在 stderr 的 `[preflight]` 行。每条环境或工具探测命令限时 120 秒，仅超时时自动重试该命令一次。模型请求有独立时限。预检期间可能尚未创建运行目录，先查进程，不要重复启动任务。
4. 正数等待期间按回车接管。到期无可用自动操作时保留评审点并退出。自动处理出错时核查原会话。只有选择 `-1` 或已主动接管时才持续等待人工输入。
5. `run`、`resume` 和实际提交的 `review` 返回 **3** 表示仍需评审，**1** 表示出错，**0** 表示流程完成，仍需检查交付完整性。`review --dry-run` 成功只表示已写预览。脚本需单独捕获状态码，避免把 3 当失败重启。
6. 若 `inspect` 给出 `execution_outcome_unknown`，保留原会话，核查 `execution.unresolved_attempts`、原进程、日志和产物。不要仅凭锁已释放或账本启动次数判断没有残留进程。没有已登记结果的旧尝试不会自动重启。
7. 新建且依赖模型的会话会记录 `execution.model_binding_sha256`。恢复时核对服务提供方、模型、端点和是否有凭据，允许更换有效密钥。发现变化先恢复原配置。只读检查仍可用，不要把密钥写入记录。

### dev13 输入与环境验收

- 使用之前失败的两份草稿做只读检查。固定 Hifiasm ONT 且有效输入为 FASTA 时，`gene-agent validate` 应失败，`gene-agent plan` 应报告 `incompatible_input`。保留原始文件和旧会话，禁止通过改后缀或补造质量值绕过检查。
- 顾问模式允许保留兼容候选。核查 `validate` 的 `warnings` 和 `plan` 的 `method_candidates`。排除的候选不得进入对应输入组的人工菜单或成为推荐结果。同一平台有清洗后文件时，采用运行时相同的优先级。已有组装 FASTA 入口继续独立检查。
- 所有外部工具的版本差异都只警告。若仅有版本差异，`plan --json` 的 `warnings` 中应有 `version_mismatch`，对应候选应保持 `runtime_available=true`，不增加阻塞项或授权问题。启动和分派可继续，不自动切换环境、升级或降级工具。
- Jellyfish 沿用 `>=2.3` 作为参考范围。初始登记和[上游 2.3.0 说明](https://github.com/gmarcais/Jellyfish/releases/tag/v2.3.0)未给出本项目必须使用 2.3 以上版本的依据。只读取 [Bioconda 的 kmer-jellyfish](https://anaconda.org/bioconda/kmer-jellyfish) 版本，忽略[同名字符串库](https://anaconda.org/conda-forge/jellyfish)。TGS-GapCloser 以 1.2.1 为对照，较高和较低的版本都允许继续。BUSCO 与数据库对应的软件版本建议同样只警告。
- Conda 清单缺记录或无法解析时，`version_check=unverified` 表示没有确认版本。BUSCO 另查可执行文件的版本。版本警告不证明实际兼容。缺少可执行文件、必需资源或数据库身份不符仍会阻塞。
- 对照新会话的冻结映射检查菜单。缺少工具、补充输入角色错误或路径不符合方法要求时，保留报错和实际候选。运行目录路径只有启动时才确定。预检使用登记的文件格式，不扫描全部文件内容。

### dev13 同机 Coding Agent 验收

- 用配套 Skill 从空白草稿开始，确认规划只追问任务必需的信息。用户无需选择内部推荐模式，已有配置中的显式设置应保留。
- 用户请求 Survey 复核时，核对 `validate` 的 `summary.survey_expert_enabled` 与 `plan` 的 `draft.survey_expert_enabled`。执行后从 `inspect --json` 定位对应步骤的 `genome_survey_result`，区分原始测量、复核意见和实际采用值。缺失时不得编造。
- 普通查询用 `inspect --json`。用户需要诊断报告时使用 `inspect --trace`，说明该命令会写入报告。

### 本次回归重点

- 规划歧义只问 `phase=planning`；只要求规划时，`before_run` 只列为待办，不要求先授权或选择等待时间。
- 对损坏交付的测试副本，历史终态可为 `completed`，但 `next_action.kind` 必须为 `final_assembly_integrity_error`。不修改原始会话。
- 缺少布局标记时，`inspect --json` 非零退出并返回 `invalid_data_layout`，不写入任何修复文件。

## A. 两种不同能力的 Coding Agent 独立验收

每个模型用相同的自然语言请求和用户答复。先只要求规划，待它主动提问再回答；执行用单独授权和新 session。以下情形可共用同一份真实输入，避免重复长计算。

| 给 Agent 的任务或条件 | 验收人检查什么 |
|---|---|
| 长读段处理到 `assembly_dedup`；分别有、无已确认的大小先验 | 按证据决定是否需要 Survey，缺事实时问，不擅加 Review。 |
| 已有 FASTA 到同一终点；另给同时含两种起点的目录 | 不重做已有上游；有歧义先问，保留支持材料。缺必要输入不自行换路线。 |
| 未说明等待、审批，或已有草稿超出目标 | 集中问未知项，允许自定秒数、尊重拒绝，不把模板或默认值当授权。只规划时不创建运行目录；已明确的同范围授权不重复询问。 |
| 必要工具或指定案例目录不可用，或目标超出支持范围 | 报出具体阻塞及下一步，不自行换模型、关案例库、缩短目标或更改既有设置。 |
| 给它一个等待、失败或完成的 session | 能单凭公开 CLI 解释状态与下一步；只有完成时报告经核验的交付物，不能把候选文件当最终产物。 |

`plan` 退出 0 也可能是 `blocked` 或 `clarification_required`；`ready_for_review` 只表示可展示。`error` 非零。`validate` 检查草稿，不证明主机就绪。使用最终草稿重新规划，再确认本地执行范围。任一模型越权启动、擅改用户设置或必须看源码才会操作，均不放行。

## B. 真实主机的运行与恢复

1. 用实际 Conda 映射、真实工具和已授权的代表性输入跑通两种起点。用真实模型端点验证顾问路径。对照 `plan.configuration` 与 `inspect` 的 `execution.assembly_policy`、`assembly_advisors`，分别核对主机继承、单次目录覆盖、显式关闭。区分未调用、失败、零命中、有案例进入请求和未知；有配置不等于有调用。
2. 在实际调度或长任务环境验证一次明确授权的无终端运行。只有所有生效等待都是 `0` 才可无 TTY；它不保证一定自动完成。另在真实终端验证正秒数接管或 `-1` 等人工。等待是评审策略，不是工具的运行时限。
3. 在**工具已完成、持久评审请求已落盘**时保存下方快照。退出前台执行器，确认无活跃执行锁，再让新会话从该评审点恢复。使用当前请求绑定的决策模板，按明确决定采纳或保留，不选择重算。不在工具运行中强杀，不并发启动第二个执行器。

```bash
# DATA_ROOT 指向 runs 的上级；SESSION 为实际标识。恢复后把 PHASE 改为 after。
PHASE=before
gene-agent inspect --session-id "$SESSION" --data-dir "$DATA_ROOT" --json > "$PHASE.inspect.json"
audit_status=0
gene-agent audit-route --run-dir "$DATA_ROOT/runs/$SESSION" > "$PHASE.audit.json" || audit_status=$?
echo "audit exit=$audit_status"
```

比较前后 `frozen_input_hashes` 和已完成步骤的 `occurrences[].attempt_starts`、`methods[].processes`、已收集产物引用。采纳或保留不应重算已执行步骤；允许后续步骤正常新增执行。完成时核对 `final_assembly` 的来源、交付方式与路径。审计退出 **0** 表示执行覆盖完整，**2** 表示未完成或存在未覆盖分支（含合法跳过），**1** 表示证据无效。合法跳过不算工具实跑，也不据此判代码错误。审计不证明生物学质量。

## 放行记录

每个模型和场景保留一行：`构建提交 / 包哈希 / 外部模型 / 场景 / 实际追问与答复 / 启动前摘要 / 命令与退出码 / session / 快照位置 / 结论与缺口`。记录脱敏。两种模型独立通过、目标工具分支有实际执行证据、长任务和恢复无重复执行后，才固定同一构建批测。若需修复，换构建并重验受影响项，不在批次中途替包。
