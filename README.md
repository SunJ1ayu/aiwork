# aiwork

aiwork 要能服务多个项目、多种任务，写代码只是其中一种；派活的环节按任务组合，由 agent 读项目规矩来拼，系统只硬挡代价大的错。业主在 Claude App 里拍板，其余交给 Agent。

评审与修复规则见 [REVIEW-RULES.md](https://github.com/SunJ1ayu/aiwork/blob/main/REVIEW-RULES.md)，项目已接受风险见项目 main 的
`.aiwork/accepted-risks.md`，正式评审与合并条件见项目关卡策略。
任务类型与环节见 [任务类型入口](docs/task-types.md)，操作步骤见 [workflow/CLAUDE.md](workflow/CLAUDE.md)；工具用法在 `workflow/skills/`。
`~/CLAUDE.md` 和 `~/.claude/skills/delegate` 是由 `bin/sync-workflow-docs` 管理的部署副本。

GitHub `main` 是 aiwork 的源码准本。改动流程见 [workflow/CLAUDE.md](workflow/CLAUDE.md#一个任务的走法)；本机资料的存放位置见[「本机设置」](#本机设置)。

## History

旧记录在 git 历史里。

## What lives elsewhere

- quicklook lives at `/root/quicklook`; its systemd unit and run-output path
  point there.
- The current wiki-ingest skill lives in the OpenClaw workspace at
  `/root/.openclaw/workspace/skills/wiki-ingest`; the older aiwork copy was
  removed.
- Local working files stay in the machine data directory outside this checkout.
  里面有哪些东西见 `bin/_aiwork_config.py` 的登记表。This repository is
  public: pushing private content is refused by the system check
  (`bin/gh-app-token` mints no write token until `bin/privacy-check` passes).

## Layout

- `bin/` review commands (below)
- 本机数据目录(不在这个仓库里):里面有哪些东西见 `bin/_aiwork_config.py` 的登记表
- `gate/` shared merge gate. A project connects by the steps in [gate/README.md](gate/README.md)
- `templates/` gate workflow templates (`aiwork-gate.yml`, `aiwork-review-ping.yml`) and local settings examples
- `tests/` regression oracles for this tooling itself
- `workflow/` canonical Claude instructions and workflow skills (deployed copies live outside Git)
- `kimi-review-home/config.toml` and `hooks/guard.mjs` are versioned seeds; reviewer runtime homes use disposable review workspaces

## Review commands

评审腿和执行方仅在 Linux 上运行；Mac 只作为虚拟机、OpenClaw 和 autoloop 中台的宿主。

每个通道都能写代码也能评审。写代码在自己的工作树里打开那家的命令行。
仓库里的这些命令服务 `review-pr`。同一个 PR 要换一家评审，由关卡判断。

- `bin/subdeepseek-agent` — DeepSeek，经 Claude Code headless 读仓库。模型来自 `~/.config/aiwork/models.env` 的 deepseek 行。
- `bin/subkimi` — Kimi，kimi-code CLI。review、explore 的 agent profile、读取前 hook 和跑完核对共用 `bin/_reader_tools.py`。`kimi-review-home/hooks/guard.mjs` 将事件交给共享策略；副本外路径、未知工具或未知参数在读取前拒绝。Kimi 不继承 ripgrep 配置，避免搜索时跟随副本外链接。 供应商调用前，`bin/_kimi_preflight.py` 用独立临时 HOME、本机假接口和无害文件检查当前 CLI 的完整工具参数结构、正常读取、guard 越界拒绝且不返回副本外内容，以及搜索遍历；不使用真实凭证或额度，不按 CLI 版本号放行。整个预检（含收尾）经过 `aiwork-timeout` 总时限，入口见 `bin/_kimi_preflight.py`。检查失败或证据不完整就拒派。清单以外的工具（含被 CLI 拒掉的尝试），或者输出里看不出用了哪些工具，只在这次本来会成功时记成 `readonly_tools`：不发评审，这个失败原因不重试。没有结论的那次仍是 `no_verdict`，会重试一次。任务复制进快照，由 Read 读取，正文不进命令行参数。模型来自 kimi 行。读取分页和截断结果的处理指令见 `bin/_reader_tools.py::kimi_profile`，历史失败记录的脱敏来源见 `tests/fixtures/kimi-outside-results.md`。
- `bin/submimo <review|explore>` — MiMo，经 `bin/subagent` 复用 Claude Code headless，连接小米的 Anthropic 兼容接口。模型读 `models.env` 的 mimo 行（API 原生 `mimo-…` 名称）；接口地址和密钥读 `mimo.env`。Linux 上两个模式只提供读取工具，配置和跑完核对共用 `bin/_reader_tools.py`。看不出实际工具或出现其他工具时记为 `readonly_tools`，不发评审、不因这个原因重试。超时使用 `MIMO_TIMEOUT`，轮次上限使用 `MIMO_MAX_TURNS`。
- `bin/subcursor <review|explore>` — Cursor CLI。模型来自 cursor 行，或用 `CURSOR_MODEL` 覆盖一次。家族跟着模型走，不跟着 Cursor 这个传输。用 `cursor-agent login` 登录。
- `bin/subcodex <review|explore>` — Codex CLI。模型来自 codex 行（`SUBCODEX_MODEL` 覆盖一次）。原生沙箱设置见 `bin/subcodex` 的 `CODEX_CFG`；外层另经 `ro-repo-exec`。副本可丢弃，`--ignore-user-config --ephemeral`，提示词走 stdin。派发前用 `codex debug prompt-input` 离线确认子 agent 工具已去掉；联网搜索关闭。
- `bin/review-pr PR [--repo owner/name] --auto` — 按项目 main 策略自动派评审；分档与配置定义见 [gate/README.md「评审分档与派发」](gate/README.md#评审分档与派发)。本次写代码的模型家族由程序按关卡从推送记录的认定决定（#245 第 2 条），只用于跳过该家族的派腿，不改变关卡的作者认定、合格 PASS 和原文结论。工具直接使用关卡给出的底线、排除家族和已交卷记录；同一 head 上已交完整评审（包括 BLOCK）的家族不重复派，「还差几家」按合格 PASS 算（BLOCK 等交卷不占目标位）。派/补派评审的入口见 [docs/review-handoff.md](docs/review-handoff.md)：一个入口，触发有自动触发和评审标签。调用单腿入口自动发布，失败按策略换下一家，不按失败原因分类；BLOCK 是已经交卷，但不算 PASS，不会抹掉反对。head 或 main 策略变化就停止。标准输出使用公开派发记录格式（见上述派发定义），完整关卡状态和单腿失败诊断留在本机记录，公开内容不写单腿失败原因或类别；目标不足但已到 PASS 底线时退出 0、交汇总，底线不足退出 2、交业主，均不会申请合并。记录和逐腿日志保存在本机数据目录 `logs/review-dispatch-<PR>-<随机名>/`；公开派发记录见 PR 普通评论（格式及更新时机见上述派发定义），汇总无须读取评审机本地日志；不将私人日志提交仓库。单腿入口仍用于按修改单补审或发布恢复。
- `bin/review-pr PR [--repo owner/name] --leg LEG` — 评审一个 PR 的 head 并发布一条 aiwork-review COMMENT。`--repo` 默认是这个检出的 origin；origin 不是 GitHub `owner/name` 时显式传入。需要联网、需要读取本机模型凭证；被 agent 派去跑时必须在沙箱外运行。跑之前的前提见 `workflow/CLAUDE.md`。
  失败时打印脱敏后的 stderr 末 40 行，诊断留在数据目录 `review-failures/<run-id>/`，不含仓库检出和凭证助手。保留规矩见 `bin/_aiwork_config.py` 的 `DATA_ENTRIES`。旧的 `logs/review-pr-failures/` 不再写入，按 `logs` 的保留规矩清理。
  发布失败的处理见 [workflow/CLAUDE.md「评审发布失败后重发」](workflow/CLAUDE.md#评审发布失败后重发)。
  任务统一附带当前 head 与 main 的「CI 结果」：Linux 工作流状态、离线红套件及相对 main 当前提交的红名单差异。Linux G1 直接引用关卡自己的检查；挑运行共用关卡选择器，工作流路径和事件读取项目 main 的策略。状态来自 GitHub 接口；套件名单来自 PR 可影响的日志，只能参考。查询失败或未完成会如实标明，继续派腿；本节最多 4 KiB，超长注明截断，关卡规则不变。
  review 机器人读 CI：公开仓库目前能读到；私有仓库须在 GitHub App 和本机 `apps/review.env` 的 `PERMISSIONS` 同时加入 `actions:read`（运行和日志）、`checks:read`（关卡 G1 检查）。配置示例见 `bin/gh-app-token`；取不到时如实注明并继续派腿。
  `--dry-run` 只把任务打印到标准输出，不调用模型、不发布评审、不清理过期数据；允许从开发工作树预览已合并的 PR。正式派腿仍须从干净且为最新 main 的共享检出运行。
  任务在 diff 之后再次要求结论。评审范围见 [REVIEW-RULES 第四节第 1 条](REVIEW-RULES.md#四多条评审腿多个修改方并行)。本次范围的 diff（含删除）放得下就内联。超过 `READER_INLINE_DIFF_BYTES`（200KB）时，任务只列每个文件的状态和行数，diff 在快照文件 `aiwork-review.diff`；增量复审也写该快照文件，内容是新改部分，供只读适配器读取。
  时限、轮次和思考强度见[「本机设置」](#本机设置)。只有缺结论或输出被截断时重试一次，并在终端和发布的评审里写明。每次失败的尝试都留下，包括重试成功的那次；其他失败不重新启动评审命令。

Kimi 和 Linux MiMo 的快照内有 `aiwork-git-context.txt`，含可用的 Git 历史和状态；它们没有命令工具，不能运行或声称运行测试。

所有评审命令：`<tool> review TASK LOG REPO`。输出是主 agent 要核对的证据。

派活可用性与花费的本机工具：

- `bin/family-availability [show | mark --family 家族 [--expected-recovery 时间] | clear --family 家族]` — 各家族「暂不可用」的固定字段登记（family、state=暂不可用、since、expected_recovery），存在本机数据目录 `family-availability/`（登记表见 `bin/_aiwork_config.py` 的 `DATA_ENTRIES`）。派活前 `review-pr --auto` 和标签派活先读登记，派发决定时暂不可用的家族不派、不进抽选，公开派发记录的 `unavailable`（收尾仍暂不可用的登记，可能含派出去后才登记的）和 `skipped_unavailable`（派发决定时因为暂不可用被从抽选或备用顺序里拿掉、本轮没派的登记）都只报固定字段（见 [gate/README.md「评审分档与派发」](gate/README.md#评审分档与派发)）；单腿收尾按结果自动登记或清除。预计恢复时间只从我们的诊断文字里挨着「表示恢复」的说法解析，带时区的按时区换算，日志时间戳、裸日期、「N 天前」不算，解析不出写「未知」（`--expected-recovery` 缺省即「未知」）；到预计恢复时间（「未知」时按复查窗口）自动失效，下次派活前读到的只是仍有效的登记。`mark`/`clear` 是机器上接额度信息的登记入口，谁来调用属机器设置，不写死在代码里。登记内容只留本机，不进仓库。
- `bin/task-cost [--session 会话记录] [--limit USD] [--cny-per-usd 汇率]` — 执行方跑单时看这一单对话到目前的花费、离任务单上限多远。只读 Claude Code 的会话记录；`CLAUDE_CODE_SESSION_ID` 或最新会话自动定位。「记账事件口径」和「消息合计」两个口径照实都列，不互相冒充；输出只写数字、口径和文件名，不写家目录、消息正文和任何私人内容。到上限怎么办业主没定过，工具只做到看得见。

## Tests (run for tooling changes)

推送前启用仓内隐私钩子（在仓库根目录执行，每台机器设置一次）：

```bash
git config core.hooksPath .githooks
install -d -m 700 ~/.config/aiwork
touch ~/.config/aiwork/private-terms
chmod 600 ~/.config/aiwork/private-terms
# 自己编辑 private-terms，一行一个私人词；不要提交词表。
bin/privacy-check origin/main..HEAD
bin/privacy-check --all
bin/privacy-check --unpublished  # 没推上去的提交；换写令牌前系统跑的就是这个
bin/privacy-check --files kimi-review-home/config.toml kimi-review-home/hooks/guard.mjs
bin/privacy-check HEAD  # 当前分支可达的全部历史，含根提交
```

`aiwork-config path private-terms` 定位本机词表；词表缺失或读不到时检查失败（不放行），空表只检查密钥形状。
范围检查每个提交新增的行、新增文件路径、提交说明、作者和提交者的名字与邮箱；
`--all` 检查当前已跟踪和未忽略的工作树文件（包括路径）；`--unpublished` 检查没推上去的提交
（本地分支和标签上有、任何远端都没有的），只看这些，不重扫已发布的旧历史。
钩子检查实际推送的提交，删除分支不检查。
新分支以本机已获取的远端 refs 排除已有历史；没有远端 refs 时检查全部历史。
隐私检查通过后，钩子运行 `bin/review-tier-hint.mjs`，读取远端 main 策略并复用 `gate/review-plan.mjs` 提示推送前后的评审档位；需要 Node.js 和远端读取连接。首次推送显示新档位，升档列出触发文件；无法判断时只报原因，不影响推送。
命中只报 `文件:行号` 和类型，路径本身命中时隐藏路径；路径用 `:0`，提交元数据用 `commit/<SHA>/<字段>:行号`。
返回码 `0` 为干净，`1` 为命中，`2` 为检查失败。密钥形状只有 `bin/_secret-shapes` 一份定义，供日志脱敏和检查共用。
带私人内容的推送由系统检查拒绝：`bin/gh-app-token` 换出能写仓库内容的令牌前跑 `bin/privacy-check --unpublished`，
命中、或本机词表缺失/读不到，都不换令牌（fail-closed），原因只报分类和 `文件:行`，不回显原文；
`--no-verify` 跳过钩子也躲不开换令牌这道。误报修改本机词表或在运行时拼接测试夹具。

```bash
bash bin/rust-check-review-tooling   # THE runner: every suite below, one summary line
bash bin/rust-check-review-tooling --coverage-only   # 检查套件登记与 CI 分组
bash bin/rust-check-review-tooling --group 1 --timings   # 只跑一组，另输出每套件秒数
```

The runner is list-driven (`SUITES`) and hard-reds when a `tests/test-*` file is
NOT in that list — a judging suite nobody runs rots silently. Each entry also
assigns its suite to one CI group; missing, invalid or duplicate assignments fail
before execution. CI runs those four groups in parallel, each retaining the
network guard; omitting `--group` still runs the entire list. Individual suites
still run standalone (`bash tests/test-subcodex.sh`); each one first reruns
itself with no egress inside a network namespace, and refuses to run (78)
if isolation cannot be verified. Details: `tests/_no-egress.sh` and
`tests/_no_egress.py`. This guard prevents accidental paid calls from tests
(the 2026-08-10 incident).

## MiMo / DeepSeek 的 Claude Code 外壳

两条腿共用 `bin/subagent` 的供应商表。
Claude Code 的版本不写死，在本机 `programs/claude`、`programs/node` 登记安装路径。

MiMo 不需要 mimocode，也不读取它的登录信息、项目配置或运行目录。
小米接口的配置方法见[官方 Claude Code 文档](https://mimo.mi.com/docs/zh-CN/tokenplan/integration/claudecode)。

## 本机设置

新建 Linux 虚拟机见 [Agent 安装说明](docs/linux-vm.md)。跨机器设置的责任人、配套关系与部署核对见 [机器设置清单](docs/machine-settings.md)。

仓库只保存工作流；本机设置统一放在 `~/.config/aiwork/`（目录权限 700）：

- `models.env`：Codex、Cursor、DeepSeek、Kimi、MiMo 的模型选择，以及 Kimi 的模型参数。字段与示例见 `templates/models.env.example`。
- `runtime.env`：可选的时限、轮次上限和思考强度。写法与查询见下方；示例为 `templates/runtime.env.example`。
- `deepseek.env`：DeepSeek 使用的 `DEEPSEEK_API_KEY`，保留文件权限 600。
- `mimo.env`：两行 `MIMO_BASE_URL=…`、`MIMO_API_KEY=…`，文件权限 600。地址使用小米控制台给出的 Anthropic 兼容 Base URL：按量付费和 Token Plan 的地址、凭证不同，不能混用；地址须为 HTTPS、以 `/anthropic` 结尾，不带用户名、密码、查询串或片段。MiMo 不从环境变量补地址或密钥。
- `models.env`、`runtime.env`、`deepseek.env`、`mimo.env` 按同一规矩逐行读：空行和以 `#` 开头的行跳过，其余每一行必须是可选的 `export` 加 `名字=值`；值要么是一整段不含空白、引号和 `#` 的文字，要么被一对相同的引号整个包住且引号里同样不含空白、引号和 `#`；不符合的行、同一个名字出现两次、空值，或文件不是 UTF-8，都报错并带上文件路径和行号。
- 标签派活设置：同时在办容量及其缺省、错误行为见 [标签来源的 `capacity`](bin/_label_dispatch.py)，配置入口与宿主操作见 [Mac 手册](docs/mac-host.md#安装与本机设置)。
- 执行方身份登记与部署范围见 [关卡的执行方登记](gate/README.md#执行方登记)；本机仍只保存下面的角色文件和钥匙。
- `apps/*.env`：GitHub App 各角色的 App ID、安装 ID、目标仓库和权限配置。评审及自动派发的读取权限见 [gh-app-token](bin/gh-app-token) 文件头；私有仓库读 PR 事件的要求也在那里，是否增权由业主决定。
  `KEY` 推荐只写文件名（如 `KEY=aiwork-sync.pem`）；相对路径在所选 `apps/` 下查找，绝对路径照原样使用。
- `apps/*.pem`：GitHub App 私钥，文件权限 600。

`programs/` 登记本机程序路径：每项是指向唯一安装位置的符号链接（不要复制可执行文件）。
`python3` 必须是 Python 3.11 以上；其余项为 `codex`、`cursor-agent`、`kimi`、`claude`、`node`。
例如确认安装位置后，执行 `ln -s /绝对安装路径/python3 ~/.config/aiwork/programs/python3`；
先用 `install -d -m 700 ~/.config/aiwork/programs` 建目录，其余项同样登记。
两台机器分别登记自己的安装位置，不能直接沿用另一台的链接目标。

入口在启动时校验 Python 和本次所需程序；依赖表见 `bin/_programs.sh`，
可用下述 `check-programs` 命令预检，不在文档中另抄一份依赖表。
不使用某条腿时可以不登记它；
直接入口、`review-pr` 和 `explore` 都先检查所选腿的平台支持，再读取该腿的设置；
`explore` 的一条腿被平台拒跑时，其他腿照常运行。设置缺项、断链、非文件、不能执行或 Python 版本不够时，
打印 `programs/项名` 与设置路径并退出，不查 PATH 补缺。`CODEX_BIN` 不再覆盖本机登记。
Python 自举和版本检查共用 `bin/_python`、`bin/_programs.sh`；
实际调用用登记路径，供应商的 `env node` / `env python3` shebang 也先看到登记目录。
`aiwork-config program 项名` 查询并校验单项，`aiwork-config check-programs 入口名` 预检入口依赖。
Kimi 自动生成的 hook 使用登记的 node 路径；自管 `KIMI_REVIEW_HOME` 的配置也要使用
`aiwork-config program node` 返回的绝对路径（路径含空格时按 shell 规则引用）。

换机器时把整个目录复制过去并保持权限。`bin/aiwork-config` 是统一读取入口；
`AIWORK_CONFIG_DIR` 可指定其他设置目录，测试只指向临时目录。
设置目录的默认位置和路径解释见 `bin/_programs.sh` 的 `aiwork_config_dir`；Python 读取也向它查询。
`AIWORK_APPS_DIR` 仍可单独覆盖 App 配置目录。
`models.env` 必须完整，包含每条腿的模型行；原有模型单次覆盖参数只是在完整设置的基础上换一次，不能代替文件或补缺行。
缺少 `models.env` 或所需腿的模型行时明确报错并停止，不调用模型。
Kimi 换模型时，在同一文件里一起修改模型名及其参数，按服务端 `/models` 的模型信息填写；
`bin/aiwork-config kimi-settings` 查询校验后的完整配置。能力、思考强度的允许值由读取器校验，错误信息列出；
上下文必须为 CLI 能精确表示的正整数，列表不含空项或重复项，默认强度必须在所声明的支持列表中。
缺项、未知的 Kimi 参数名或非法参数，`subkimi` 在启动 CLI（含原生预检）前退 78，不使用兜底值。
`KIMI_MODEL` 单次覆盖只改名称，参数仍读同一文件；调用方须保证它们对应。
自管 `KIMI_REVIEW_HOME` 仍由调用方维护配置，不渲染种子；本机参数校验照常执行。

`runtime.env` 的名字直接使用各腿已有的环境变量名；完整参数、单位和兜底值由
`bin/aiwork-config runtime --help` 从 `bin/_aiwork_config.py` 的 `RUNTIME_OPTIONS` 生成。
要改常用值，只改本机这个文件；单次运行可继续设同名环境变量。
优先级为非空环境变量 > 本机文件 > 代码兜底，空环境变量视为未设。
文件或某一项没写时使用兜底，不会自动创建或修改本机文件；已有机器无需补配置。
时限和轮次必须为十进制正整数（不带前导零）；思考强度的允许值由读取器校验，写错时错误信息列出。
整个文件会先校验，未知名字、无效值或不能读取都报错停止，即使该项被环境变量覆盖也不忽略文件错误。

查询生效值（`direct` 是直接调用各腿，`reader` 是 `review-pr` / `explore`；两种上下文的兜底值见生成的帮助）：

```bash
bin/aiwork-config runtime submimo timeout --context reader
bin/aiwork-config runtime subdeepseek-agent max_turns
bin/aiwork-config runtime subcodex effort
```

本机数据由 `bin/aiwork-config data-path [相对路径]` 统一定位，默认 `~/.local/share/aiwork/`；
`AIWORK_DATA_DIR` 可覆盖该入口（例如离线测试使用临时目录）。供应商隔离运行时会改写
`XDG_*`，因此 aiwork 数据入口不随供应商的 XDG 设置变化。查询路径本身不创建目录。
数据目录要先存在，aiwork 不会自动创建它。数据目录要放在外接盘里面的一个子目录，不要直接用盘的挂载点(盘没挂上时，挂载点往往还是一个空目录，检查会误判通过)。
数据目录的登记项和保留规矩见 `bin/_aiwork_config.py` 的 `DATA_ENTRIES`；产物单位和计龄说明见该文件中 `DATA_ENTRIES` 上方的注释及 `prune_data`。
`review-pr` 的正式单腿评审和 `explore` 在通过会让整次运行退出的检查之后、开始干活之前自动清理；`--auto` 通过调用单腿评审执行这项清理。清理某项失败时在 stderr 报出路径和原因，跳过后继续。也可手动运行 `bin/aiwork-config prune-data`，加 `--dry-run` 只列出候选路径、逻辑字节数和最后改动时间，不删除。输出的 `last_modified` 是文件系统提供的 Unix 秒数，使用数字而非日期字符串。

这些子目录都通过该数据入口定位，有哪些见登记表；已有的专用路径覆盖参数仍优先。源码、模板和共享组件相对实际工具位置查找，
`bin/` 应作为完整工具集部署；缺失共享组件时拒绝派发，不回落到其他机器的 checkout。

### 评审位置

本机 `review.env` 是可选的精确赋值文件，只接受一行 `location=local`、`location=external` 或 `location=unisolated`；不执行 shell。读取和角色规则的唯一定义见 [配置入口](bin/_aiwork_config.py) 的 `review_location`、`check_app_role`。用 `aiwork-config path review.env` 定位、`aiwork-config review-location` 查询。

`external` 用于只写代码的机器：只允许构建机器人；`local` 用于只做评审的机器：只允许评审机器人。隔离模式发现其他角色配置就拒绝。未配置时沿用 `unisolated`，供尚未迁移或选择每单由主人批准的安装使用；它不提供钥匙隔离，也不修改项目关卡批准要求。程序不能阻止同机 root 修改设置，安全边界来自独立虚拟机和真实凭证分离。

`local` 的正式评审还须配置 `review-user.env`（`user=普通账号名`、`settings=该账号 home 外的绝对设置目录`），由发布账号 root 独立持有。程序安装、登记和模型设置归 root，腿只能读取；模型登录仍归普通账号并可续期。每次调用使用新 home 和私有工作区，只接入登记的登录状态；不继承发布账号环境。缺部署或权限预检失败就拒跑，不回退到发布账号。部署、范围及尚未验收的部分见 [虚拟机手册](docs/linux-vm.md#评审账号部署与真机验证)。正式发布程序从最新 main 运行的要求不变。

派评审的入口、触发和去重见 [docs/review-handoff.md](docs/review-handoff.md)；执行方不交接评审请求、无远程登录评审机的功能。安装及仍待完成的账号部署、真机验收见 [虚拟机手册](docs/linux-vm.md#角色部署与评审派发)。

## 评审运行目录

`review-pr` 的每腿归档保存在本机数据目录 `logs/<run_id>/`，包括成功发布的记录。
产物格式、解析诊断及读取约束见 [清单契约](bin/_review_findings.py)，保留期见 [数据目录登记](bin/_aiwork_config.py)。

`kimi-review-home/config.toml` 和 `hooks/guard.mjs` 是版本控制中的种子；`subkimi` 在运行期 home 渲染模型和 guard 命令占位符。
每次渲染配置和 guard，另写 CLI 的只读 agent profile；credentials 链接到 Kimi CLI 自己的凭证目录。缺少 `kimi-code.json` 时拒跑并提示先用 kimi 登录。
`submimo` 和 `subdeepseek-agent` 每次创建临时 `CLAUDE_CONFIG_DIR`，禁用会话持久化，随评审副本一起删除；凭证只经子进程环境传入，不写 Claude Code 设置。Linux MiMo 也禁用项目设置、MCP 和技能。
`KIMI_REVIEW_HOME` 指定的目录由调用方管理：不渲染种子、不删除，仍经过 `review_home_guard`；Kimi 仍重写只读 agent profile；自管 home 的 guard 也须支持当前的原生预检证明。

### 加新评审腿的规矩

- 运行目录在 `review_workspace_prepare` 之后调用 `_review-workspace.sh` 的 `review_workspace_home <名字>` 创建（权限 700），由现有 workspace 清理一起删除。
- 登录凭证使用 CLI 自己的位置；API 外壳从本机设置读取，只在子进程环境传入。
- CLI 自己的会话记录能关就关。
- 每家 CLI 都必须在 `tests/test_review_homes.py` 里有明确的运行状态检查，没有就测试失败。
- 数据目录里不放凭证或凭证链接，只留工作产物。

`tests/test_review_homes.py` 从 `bin/sub*` 自动发现评审腿，用 CLI 桩检查正常、失败和超时后的清理；新腿缺桩或跑不通会失败。

普通缓存 `__pycache__`、`.pytest_cache`、`.mutation-state` 保持现状。

## 项目记录与角色部署

通用角色职责及指令边界见 [工作说明](workflow/CLAUDE.md#执行方提问与续接)，记录方式见 [记录规矩](REVIEW-RULES.md#待办与业主决定)。本项目目标在本说明，路线图在 [#43](https://github.com/SunJ1ayu/aiwork/issues/43)，待办与决定在对应 GitHub issue，经过在原 PR 和评论。

本项目的[保险箱](REVIEW-RULES.md#待办与业主决定)：用、由业主指定。

本项目汇总由云端巡检会话承担，可信账号由项目策略登记；OpenClaw 担任看门人，本机操作员为业主亲手交单的本机助手。实际工具、账号接线和机器设置留在本机，部署入口见 [机器设置目录](docs/machine-settings.md)。依据见 [角色决定](https://github.com/SunJ1ayu/aiwork/issues/43#issuecomment-7272182584)。

跑 Agent 的机器不登录业主的 GitHub；执行方采用同一份工作规矩和权限，各自在普通账号下运行，只读得到自家构建私钥，不通过设置绕过工具自带检查。该边界的依据见 [业主执行方账号决定](https://github.com/SunJ1ayu/aiwork/issues/171#issuecomment-6999202756)；安装手册尚缺的部署步骤在 [#171](https://github.com/SunJ1ayu/aiwork/issues/171) 跟进。

评审发布前的 P1 起因核对规则见 [REVIEW-RULES 第二节](REVIEW-RULES.md)，汇总处理见 [summary skill](workflow/skills/summary/SKILL.md)。
