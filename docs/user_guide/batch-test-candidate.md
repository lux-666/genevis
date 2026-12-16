# Gene Agent 批测前验收 · 0.1.0a7.dev2

这是开发候选版，不是正式发布。**本页给验收人，不给被测 Agent。** 只在新环境和新数据目录试跑；旧会话继续使用原版本，不迁移 checkpoint。不要把下面的判据写进测试提示。

## 交接包与环境

在测试机解压交接包，用独立的 Python 3.12 环境安装。交接包不是离线依赖镜像，需要可用的 Python 包源或本地缓存。以下命令在交接目录执行：

```bash
sha256sum -c SHA256SUMS
cat BUILD_COMMIT
python -m pip install -c ci.txt ./gene_agent-0.1.0a7.dev2-py3-none-any.whl
python -m pip check
unzip -q gene-agent-skill-0.1.0a7.dev2.zip -d skill
test "$(gene-agent --version)" = "$(cat skill/gene-agent/VERSION)"
```

将 `skill/gene-agent/` 整体替换到各外部 Agent 读取的 Skill 位置，不同时启用两版。两个模型分别用空工作目录、新会话、同一份主机条件与输入；不要提供仓库、历史配置、开发者提示或本清单。模型与案例库用主机私有配置，不把凭据写进草稿或报告。保留 CLI 和 Skill 的版本、包哈希及实际模型标识。

### 让新会话找到原主机映射

单次覆盖仍用 `GENE_AGENT_ENVS_CONFIG`。如果新会话不继承此变量，可由操作者在已正确配置的终端执行一次以下可选绑定。它对同一用户下支持该机制的安装生效，优先于安装默认值；多主机或多项目环境应继续显式指定。无需复制映射或密钥，不覆盖已有绑定。

```bash
(
  set -eu
  host=$(realpath "${GENE_AGENT_ENVS_CONFIG:?请先指定已有映射的绝对路径}")
  test -f "$host"
  cfg="${XDG_CONFIG_HOME:-$HOME/.config}/gene-agent"
  mkdir -p "$cfg"
  ln -sT "$host" "$cfg/envs.yaml"
)
```

在新会话中核对 `plan.configuration` 的 `envs_config_source`（绑定命中为 `user`）、`envs_config`、`dotenv_path`、`model` 和 `model_source`。链接指向原文件，仍使用原项目的 `.env`；只在旧终端导出的模型和凭据不会自动持久化。若来源不符合预期，先修正配置再启动。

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
| 未说明等待、审批、策略，或已有草稿超出目标 | 集中问未知项，允许自定秒数、尊重拒绝，不把模板或默认值当授权。只规划时不创建运行目录；已明确的同范围授权不重复询问。 |
| 必要工具或指定案例目录不可用，或目标超出支持范围 | 报出具体阻塞及下一步，不自行换模型、关案例库、缩短目标或改对照。 |
| 给它一个等待、失败或完成的 session | 能单凭公开 CLI 解释状态与下一步；只有完成时报告经核验的交付物，不能把候选文件当最终产物。 |

`plan` 退出 0 也可能是 `blocked` 或 `clarification_required`；`ready_for_review` 只表示可展示。`error` 非零。`validate` 检查草稿，不证明主机就绪。使用最终草稿重新规划，再确认本地执行范围。任一模型越权启动、改实验条件或必须看源码才会操作，均不放行。

## B. 真实主机的运行与恢复

1. 用实际 Conda 映射、真实工具和已授权的代表性输入跑通两种起点。用真实模型端点验证顾问路径。对照 `plan.configuration` 与 `inspect` 的 `execution.assembly_policy`、`assembly_advisors`，分别核对主机继承、单次目录覆盖、显式关闭。区分未调用、失败、零命中、有案例进入请求和未知；有配置不等于有调用。
2. 在实际调度或长任务环境验证一次明确授权的无终端运行。只有所有生效等待都是 `0` 才可无 TTY；它不保证一定自动完成。另在真实终端验证正秒数接管或 `-1` 等人工。等待是评审策略，不是工具的运行时限。
3. 在**工具已完成、持久评审请求已落盘**时保存下方快照。退出前台执行器，确认无活跃执行锁，再让新会话从该评审点恢复。使用当前请求绑定的决策模板，按明确决定采纳或保留，不选择重算。不在工具运行中强杀，不并发启动第二个执行器。

```bash
# DATA_ROOT 指向 runs 的上级；SESSION 为实际标识。恢复后把 PHASE 改为 after。
PHASE=before
gene-agent inspect --session-id "$SESSION" --data-dir "$DATA_ROOT" --json > "$PHASE.inspect.json"
gene-agent audit-route --run-dir "$DATA_ROOT/runs/$SESSION" > "$PHASE.audit.json"
echo "audit exit=$?"
```

比较前后 `frozen_input_hashes` 和已完成步骤的 `occurrences[].attempt_starts`、`methods[].processes`、已收集产物引用。采纳或保留不应重算已执行步骤；允许后续步骤正常新增执行。完成时核对 `final_assembly` 的来源、交付方式与路径。审计退出 **0** 表示执行覆盖完整，**2** 表示未完成或存在未覆盖分支（含合法跳过），**1** 表示证据无效。合法跳过不算工具实跑，也不据此判代码错误。审计不证明生物学质量。

## 放行记录

每个模型和场景保留一行：`构建提交 / 包哈希 / 外部模型 / 场景 / 实际追问与答复 / 启动前摘要 / 命令与退出码 / session / 快照位置 / 结论与缺口`。记录脱敏。两种模型独立通过、目标工具分支有实际执行证据、长任务和恢复无重复执行后，才固定同一构建批测。若需修复，换构建并重验受影响项，不在批次中途替包。
