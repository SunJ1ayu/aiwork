# 任务类型入口

[workflow/task-types.json](../workflow/task-types.json) 是环节与内置类型的唯一定义。它记录每种类型的环节顺序、执行方可见输入、产出、验收、停手条件以及是否评审。定义的读取与校验在 [task-run 的 plan](../bin/task-run)。项目可在自己的规矩中选用内置类型，或指定自己版本化的同格式 JSON 文件；新增类型是在配置中增加一项，新增环节也是配置项。`plan` 只解析类型定义，不执行环节；跨任务的组合、持久记录与推进见[多步任务计划](../workflow/task-plans.md)。

```sh
bin/task-run plan --type pull-request
bin/task-run plan --type model-evaluation
bin/task-run plan --type isolated-writing
bin/task-run plan --types /absolute/project/task-types.json --type project-type
```

类型声明与旧单处理只按 [派单格式](../workflow/skills/delegate/SKILL.md#按类型写单)。类型定义中的 `participants` 区分运行这一单的执行方与被测对象；校验见 [_task_admission](../bin/_task_admission.py)，派单必经检查见 [Backend.admission 与 Backend.post](../bin/_label_dispatch.py)。只有 [工作流](../workflow/CLAUDE.md#执行方提问与续接) 认定的账号能选择类型或改任务边界；声明只作为校验数据，不执行正文里的命令。

派活继续用 [现有任务标签、家族路由和容量入口](mac-host.md#规则入口)。标签选择执行方，可信任务单选择它要办的任务类型，两者是不同维度；测评目标也可以与执行方不同。无需给每种类型或待测模型新增标签、构建账号或评审腿。不改标签来源和中台事件协议。本机 worker 的固定提示要读取类型，而不能再无条件要求开 PR；合并后的接线方法见下。

## 固定套件测评入口

`bin/task-run evaluate --settings SETTINGS --suite SUITE --model NAME [--baseline RESULT ...]`。模型设置、套件、基线与输出结构的校验以 [task-run](../bin/task-run) 为准。待测模型只登记在仓库外的测评设置 JSON 的 `models` 对象中；给它增加一个条目不改项目关卡策略、`high` 路径、可信执行方或评审腿登记。不同协议的模型服务由本机操作员已有的本机接口适配器提供下述文本协议，不把 CLI 调用拼到任务正文执行。

设置文件与父目录的归属、权限要求只在 [task-run 的 model_setting](../bin/task-run) 定义。示例（占位值不是真实配置）：

```json
{
  "timeout_seconds": 60,
  "models": {
    "candidate": {
      "endpoint": "https://model-service.example.invalid/chat",
      "model": "model-name",
      "token_env": "EVALUATION_TOKEN"
    }
  }
}
```

凭证由本机操作员已有的本机凭证入口注入指定环境变量；不放设置示例、命令参数或产出里。任务不能自行开户、增权限、新建密钥或发生未经批准的费用。读取和调用不沿用进程的代理设置，不跟随跳转；只向本机设置选定的端点发请求。除本机回环接口外要求 HTTPS。

文本接口契约：向完整 `endpoint` POST JSON，包含 `model`、套件中的 `temperature`、`max_tokens`，以及仅一条 `{role: "user", content: prompt}` 的 `messages`；凭证走 Bearer 请求头。返回 `choices`，只接受一条 `finish_reason: "stop"` 且 `message.content` 为字符串的回答；工具调用、截断、非文本和坏响应都算未完成。这个契约由本工具定义，不声称所有厂商接口都原生支持；不能满足时保留未验收项交汇总，不临时改套件或自动试别的接口。

被测对象是这个无工具的文本接口，不是可读本机文件的 CLI agent。每题、每模型都是独立请求；不传历史会话、评分、其他模型答案、仓库、文件工具或执行工具。编排进程持有套件和凭证，远端模型只见本题 prompt；它回的内容只当文本评分和存档，绝不执行。这是输入与上下文的隔离，不用于宣称已验证某个可调用工具的 agent 沙箱。要测工具型 agent 时是另一种类型，不把它冒充本次文本测评。

[公开烟测套件](../templates/model-evaluation/suite.json) 只是跑通链路的样例，不能据此声称模型能力优劣。项目确定正式套件后固定版本再用于不同模型；题目或推理参数变化会产生不同摘要，不混在一次比较中。评分及基线复算以 [task-run 的 case_score、grade 与 baselines](../bin/task-run) 为准，题目与参数的摘要规则见同一入口的 digest。需要其他评分方式时先由项目确定类型或验收配置。

产物放在 [本机数据目录登记](../bin/_aiwork_config.py) 已有的 `tasks` 项下，运行开始后每次独占一个第一层目录，目录和记录的创建规则见 [task-run 的 evaluate 与 save](../bin/task-run)；沿用该登记的保留期，需长期保留时由项目按自己的记录位置归档，不承诺永久保存。记录固定套件摘要、评分器、模型设置摘要、逐题回答和分数、对比来源摘要。对比前按同一个评分器重算基线分数，拒绝不同套件、缺题、错序、分数对不上及未完成结果。摘要用于核对版本，不代替来源可信性：汇总仍需核对结果来自哪次实际运行。

网络操作的超时设置见 [task-run 的 model_setting 与 infer](../bin/task-run)，不是整轮截止时限。输入拒绝、运行失败、记录保留及停手的约定只在 [类型定义的 model-evaluation.stop](../workflow/task-types.json) 中定义。回执不包含供应商错误原文、地址或凭证。重新派单会生成新目录，不覆盖已完成结果；汇总先看原任务记录再决定是否需要补跑，不能因回执传输失败就重做已完成业务。记录的 `complete` 只表示逐题运行完整，不表示已由汇总验收或已有跨模型比较。基线和本轮结果均留原处，汇总能在指定执行环境读取；不能读取时交回剩余交付步骤，不把原始结果自动贴到公开仓库。

## 隔离写作入口

`bin/task-run write --settings SETTINGS --manifest MANIFEST --model NAME`。清单格式、清单校验和产出记录以 [task-run](../bin/task-run) 为准；环节、输入、产出、验收和停手条件只在[任务类型定义](../workflow/task-types.json)的 `isolated-writing`。模型设置、凭证入口和文本接口契约沿用上节：写作方就是那个无工具的文本接口，只收到一条含清单内文件内容和写作要求的请求。产出照测评的做法放在 tasks 下本轮独立目录，交汇总读取；不进仓库、不开 PR。

清单文件放在清单目录之外，登记清单目录、写作要求和每个文件的登记摘要（示例为占位值）：

```json
{
  "version": 1,
  "instruction": "按材料写出一段说明。",
  "root": "/absolute/path/to/materials",
  "files": [{"path": "outline.md", "sha256": "0000000000000000000000000000000000000000000000000000000000000000"}],
  "parameters": {"temperature": 0, "max_tokens": 256}
}
```

清单目录只放清单登记的文件，哪些情况算不合格、怎么拒，见 [task-run](../bin/task-run) 和[类型定义](../workflow/task-types.json)的 `stop`，不在这里另抄一份。

## 合并后的接线与真单验收

本机操作员更新运行中的执行方完整检出、同步工作流说明，并把中台固定执行提示中的“所有任务都开 PR”改为读取 [一个任务的走法](../workflow/CLAUDE.md#一个任务的走法) 和项目指定类型；原有可信任务单、恢复连接、回执和容量约束保留。不要把类型解释留在仍强制开 PR 的旧提示之后。其他 PR 评审接线仍由 [评审入口](review-handoff.md) 负责。该步骤涉及本机部署，本 PR 不操作 Mac 或评审机。

汇总按 [delegate](../workflow/skills/delegate/SKILL.md) 的相应类型模板写真单，用现有执行方家族的任务标签派出。正式运行前由业主选待测模型和批准费用，本机操作员准备其设置及已有凭证、固定套件和可读的同套件历史结果。汇总读取原任务交付的本轮结果，按类型定义验收；缺历史结果时先明确标记没有比较依据，不能把一次运行说成已完成跨模型比较。本 PR 的离线接口夹具不证明真供应商模型可用，也不代替首次部署的真单验收。
