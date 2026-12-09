# 部署 aiwork 的机器设置目录

[目录范围与存放原则](https://github.com/SunJ1ayu/aiwork/issues/43#issuecomment-7265575265)；[通用部署原则](https://github.com/SunJ1ayu/aiwork/issues/43#issuecomment-7272182584)；[目录做法的业主决定](https://github.com/SunJ1ayu/aiwork/issues/254#issuecomment-7279963072)；[职责分工](../workflow/CLAUDE.md#执行方提问与续接)；[证据要求](../REVIEW-RULES.md#3-核实与五级证据)；[待办与关单](../REVIEW-RULES.md#待办与业主决定)。

## 写代码容量

跨机器配套关系：**同时开着几单**与**同时跑几单**分开设置，不要求相等；中台写代码组的同时运行上限与写代码机的接单容量要配套。经标签来源准入的任务，其可达同时运行数还受开放名额数限制，运行目标不能仅按后两处设置判断。实际目标值只留本机。

| 设置项 | 在哪里 | 谁改 | 定义入口 | 核对与验收入口 |
| --- | --- | --- | --- | --- |
| 同时开着几单：max_active | 派活宿主标签来源设置 | 本机操作员 | [capacity、plan、Backend.busy](../bin/_label_dispatch.py) | [来源启动与查看](mac-host.md#启动与查看)、[来源验收](mac-host.md#合并后本机验收) |
| 同时跑几单：parallel | 派活宿主中台写代码组 | 本机操作员 | [固定上游配置入口](linux-vm.md#4-autoloop只安装和连接不配置派活)、[上游协议入口](linux-vm.md#上游协议入口) | [写代码并行验收](mac-host.md#合并后本机验收) |
| 同时跑几单：worker.capacity | 写代码机接单设置 | 本机操作员 | [接单设置定义与生效入口](linux-vm.md#接单程序容量核对) | [接单程序容量核对](linux-vm.md#接单程序容量核对)、[写代码并行验收](mac-host.md#合并后本机验收) |

## 评审容量

跨机器配套关系：评审入口、中台评审组、评审机接单程序按本次部署目标配套；写代码组与评审组分别核对。

| 设置项 | 在哪里 | 谁改 | 定义入口 | 核对与验收入口 |
| --- | --- | --- | --- | --- |
| concurrency | 评审机派发 SETTINGS | 业主 | [评审派发入口](review-handoff.md) | [评审派发并行验收](linux-vm.md#评审派发并行验收) |
| parallel | 派活宿主中台评审组 | 业主 | [固定上游配置入口](linux-vm.md#4-autoloop只安装和连接不配置派活)、[上游协议入口](linux-vm.md#上游协议入口) | [评审派发并行验收](linux-vm.md#评审派发并行验收) |
| worker.capacity | 评审机接单设置 | 业主决定；[本机操作员](../workflow/CLAUDE.md#执行方提问与续接) | [接单设置定义与生效入口](linux-vm.md#接单程序容量核对) | [接单程序容量核对](linux-vm.md#接单程序容量核对)、[评审派发并行验收](linux-vm.md#评审派发并行验收) |

## 时限和轮数

跨机器配套关系：评审入口的里层总时限短于中台外层单轮时限，给排队及收尾留余量；看门人报警时限在外层实际时限上增加业主批准的余量。依据：[三层时限决定](https://github.com/SunJ1ayu/aiwork/issues/254#issuecomment-7267117303)。

| 设置项 | 在哪里 | 谁改 | 定义入口 | 核对与验收入口 |
| --- | --- | --- | --- | --- |
| 单腿时限、对话轮次、思考强度 | 写代码机与评审机运行设置 | 本机操作员 | [runtime 定义与查询](../README.md#本机设置) | [运行参数核对](linux-vm.md#运行参数与版本核对) |
| timeout_seconds | 评审机派发 SETTINGS | 业主 | [评审派发入口](review-handoff.md) | [评审派发并行验收](linux-vm.md#评审派发并行验收) |
| 中台单轮时限 | 派活宿主规则与执行方设置 | 本机操作员 | [固定上游配置入口](linux-vm.md#4-autoloop只安装和连接不配置派活) | [看门人部署核对](mac-host.md#看门人部署核对) |
| 看门人运行时长阈值 | 看门人本机实现与配置 | 本机操作员 | [三层时限配套关系](#时限和轮数) | [看门人部署核对](mac-host.md#看门人部署核对) |
| PR 修改轮数上限、已用轮数及业主例外 | 项目 main 策略与汇总记录 | 上限与例外由业主决定；轮数核对与记录由汇总办理 | [轮数与刹车](../REVIEW-RULES.md#三刹车防止无限审查) | [修改轮数显示与对账](../gate/README.md#修改轮数显示) |
| 接口与 Git 操作超时、重试 | 各程序入口及已支持的本机覆盖 | 本机操作员 | [评审入口](review-handoff.md)、[关卡请求](../gate/github.mjs)、[关卡流程](../gate/run.mjs) | [运行参数核对](linux-vm.md#运行参数与版本核对) |
| 测试套件时限 | 离线测试入口环境 | 执行方 | [总跑入口](../bin/rust-check-review-tooling) | [测试说明](../README.md#tests-run-for-tooling-changes) |
| 「暂不可用」登记「未知」恢复的复查窗口 | 代码默认值（暂未挪进本机设置） | 业主 | [RECHECK_SECONDS](../bin/_family_availability.py) | [家族暂不可用登记测试](../tests/test_family_availability.py) |

## 扫描与看门人

| 设置项 | 在哪里 | 谁改 | 定义入口 | 核对与验收入口 |
| --- | --- | --- | --- | --- |
| 私人词表 | 各机器本机设置目录，包括发布方路由指定的设置目录 | 按定义入口自行编辑；误报由本机操作员核对 | [隐私检查](../README.md#tests-run-for-tooling-changes) | [隐私检查](../README.md#tests-run-for-tooling-changes)、[受控推送真单验收](guarded-push.md#真单验收) |
| 写代码标签查询周期 | 派活宿主定时调度 | 本机操作员 | [来源启动与查看](mac-host.md#启动与查看) | [来源本机验收](mac-host.md#合并后本机验收) |
| 评审标签扫描周期 | 评审机扫描服务与定时调度 | 本机操作员 | [评审标签触发](review-handoff.md#评审标签触发) | [评审扫描部署核对](linux-vm.md#评审扫描部署核对) |
| 自动派评审扫描周期 | 评审机扫描服务与定时调度 | 本机操作员 | [自动触发](review-handoff.md#自动触发) | [评审扫描部署核对](linux-vm.md#评审扫描部署核对) |
| 看门人监控对象、心跳、查询过期与连续失败阈值 | 看门人本机实现与配置 | 本机操作员 | [监控来源决定](https://github.com/SunJ1ayu/aiwork/issues/254#issuecomment-7267117303) | [看门人部署核对](mac-host.md#看门人部署核对) |
| 评审标签定时器监控 | 看门人与评审机只读接线 | 本机操作员 | [部署缺口来源](https://github.com/SunJ1ayu/aiwork/issues/258#issuecomment-7271011618) | [看门人部署核对](mac-host.md#看门人部署核对)、[评审扫描部署核对](linux-vm.md#评审扫描部署核对) |
| 评审腿连续交不上卷的报警 | 看门人接线 | 本机操作员 | 缺，[待办 #200](https://github.com/SunJ1ayu/aiwork/issues/200) | 缺，[待办 #200](https://github.com/SunJ1ayu/aiwork/issues/200) |
| 发布机实例是否在运行 | 看门人在宿主上查询实例状态 | 本机操作员 | [看门人检查边界决定](https://github.com/SunJ1ayu/aiwork/issues/285#issuecomment-7551435277) | [看门人部署核对](mac-host.md#看门人部署核对) |

## 发布机

部署位置按 [业主部署决定](https://github.com/SunJ1ayu/aiwork/issues/285#issuecomment-7551111852)；本清单不代表已部署，部署与真单验收仍在 [#285](https://github.com/SunJ1ayu/aiwork/issues/285) 记录。

| 设置项 | 在哪里 | 谁改 | 定义入口 | 核对与验收入口 |
| --- | --- | --- | --- | --- |
| 发布方程序检出及依赖 | 独立发布机受保护部署 | 本机操作员 | [部署边界](guarded-push.md#部署边界与更新) | [部署更新](guarded-push.md#部署边界与更新)、[真单验收](guarded-push.md#真单验收) |
| 发布配置与路由：分支范围、检查设置、状态目录与发布方请求限制 | 发布机私有配置 | 本机操作员；身份与权限变化先由业主决定 | [设置定义](guarded-push.md#协议与本机设置) | [部署更新](guarded-push.md#部署边界与更新)、[真单验收](guarded-push.md#真单验收) |
| App 角色与钥匙 | 发布方路由指定的设置目录 | 业主决定；本机操作员执行 | [设置定义](guarded-push.md#协议与本机设置) | [身份核对与部署更新](guarded-push.md#部署边界与更新)、[真单验收](guarded-push.md#真单验收) |
| 受限 SSH 通道与执行方客户端设置：传输与客户端请求限制 | 发布机固定入口与执行方本机设置 | 业主批准身份／权限／钥匙变化后由本机操作员部署 | [设置定义](guarded-push.md#协议与本机设置)、[通道边界](guarded-push.md#部署边界与更新) | [部署更新](guarded-push.md#部署边界与更新)、[真单验收](guarded-push.md#真单验收) |

私人词表登记见 [扫描与看门人](#扫描与看门人)。

## 检出版本与固定提示

| 设置项 | 在哪里 | 谁改 | 定义入口 | 核对与验收入口 |
| --- | --- | --- | --- | --- |
| 宿主检出及来源启动路径 | 派活宿主 | 本机操作员 | [来源安装入口](mac-host.md#安装与本机设置) | [宿主替换程序](mac-host.md#合并后替换旧程序)、[宿主版本与固定提示核对](mac-host.md#宿主版本与固定提示核对) |
| 执行方与接单服务检出（含接单时各执行方的独立副本） | 写代码机各账号 | 本机操作员 | [角色部署](linux-vm.md#角色部署与评审派发) | [运行参数与版本核对](linux-vm.md#运行参数与版本核对) |
| 评审部署检出与扫描启动路径 | 评审机 | 本机操作员 | [评审入口升级](review-handoff.md#评审标签触发) | [运行参数与版本核对](linux-vm.md#运行参数与版本核对)、[评审扫描部署核对](linux-vm.md#评审扫描部署核对) |
| 每轮正式评审的运行检出 | 评审机每轮任务记录 | 正式入口自动生成；本机操作员核对 | [正式派发实现](../bin/review-auto-worker) | [运行参数与版本核对](linux-vm.md#运行参数与版本核对) |
| 工作流说明与 skills 部署副本 | 实际使用账号的目标根 | 本机操作员 | [同步映射与检查入口](../bin/sync-workflow-docs) | [运行参数与版本核对](linux-vm.md#运行参数与版本核对) |
| 中台固定提示与启动命令 | 派活宿主规则和执行方设置 | 本机操作员 | [固定上游配置入口](linux-vm.md#4-autoloop只安装和连接不配置派活) | [宿主版本与固定提示核对](mac-host.md#宿主版本与固定提示核对) |

## 其他同类设置的入口

| 设置项 | 在哪里 | 谁改 | 定义入口 | 核对与验收入口 |
| --- | --- | --- | --- | --- |
| 模型、供应商参数、程序路径 | 写代码机与评审机本机设置 | 评审机供应商设置由业主亲手填写；其余程序与参数由本机操作员部署 | [本机设置](../README.md#本机设置) | [运行参数与版本核对](linux-vm.md#运行参数与版本核对) |
| 执行方身份、角色与家族路由 | 项目策略、宿主路由与机器角色设置 | 项目策略由业主批准、钥匙由业主亲手部署；宿主路由与角色设置由本机操作员部署 | [执行方登记](../gate/README.md#执行方登记) | [角色部署与验收](linux-vm.md#角色部署与评审派发)、[本家构建身份核对](guarded-push.md#部署边界与更新) |
| 评审位置、普通账号与登录 | 写代码机与评审机角色配置 | 评审位置由本机操作员配置；评审账号与登录由业主亲手完成 | [评审位置](../README.md#评审位置) | [评审账号部署与真机验证](linux-vm.md#评审账号部署与真机验证) |
| 执行方和评审 App 的仓库范围：「只选指定仓库」、不含保险箱 | GitHub App 安装设置 | 业主（改安装范围、给 App 加仓库都由业主亲手改） | [App 仓库范围决定](https://github.com/SunJ1ayu/aiwork/issues/254#issuecomment-7310856857) | [给 App 加仓库时核对](https://github.com/SunJ1ayu/aiwork/issues/254#issuecomment-7310856857)、结论写法见[保险箱访问身份核对](https://github.com/SunJ1ayu/aiwork/issues/283#issuecomment-7310847401) |
| 数据根目录、保留期、持久锁与去重 | 各组件本机设置和数据入口 | 本机操作员 | [数据入口](../README.md#本机设置)、[评审记录](review-handoff.md) | [来源状态定位](mac-host.md#启动与查看)、[评审派发并行验收](linux-vm.md#评审派发并行验收) |
| 虚拟机资源、网络隔离与 AppArmor | 宿主与 guest | 虚拟机内存：业主决定；[本机操作员](../workflow/CLAUDE.md#执行方提问与续接)；网络隔离与 AppArmor：本机操作员 | [安装布局](linux-vm.md#安装布局与版本) | [安装隔离检查](linux-vm.md#1-mac准备-lima再创建全新的实例)、[AppArmor 安装检查](linux-vm.md#评审机-apparmor-安装检查) |
| 关卡策略、定时重算与抽查 | 项目仓库与 GitHub 运行环境 | 关卡策略由业主批准；定时重算由本机操作员部署；合并后抽查由汇总办理 | [关卡接入](../gate/README.md#新项目接入)、[定时重算](../gate/README.md#定时重算门铃漏响时的补救) | [首次部署验收](../gate/README.md#首次部署验收shadow检查名-aiwork-gate-shadow只报不拦)、[合并后抽查](../workflow/skills/patrol/SKILL.md#合并后抽查) |
| 无工具模型测评设置、套件与基线 | 执行环境仓库外配置 | 业主选模型并批准费用；本机操作员准备设置、套件与基线 | [测评类型入口](task-types.md#固定套件测评入口) | [测评接线与真单验收](task-types.md#合并后的接线与真单验收) |
| 受限角色派单的保险箱标识、安装核对命令、旧标签执行方绑定与项目类型文件 | 派活来源仓库外 JSON 设置 | 本机操作员部署既有入口；涉及权限或钥匙须业主决定 | [派单设置定义](../bin/_label_dispatch.py)、[安装核对入口](../bin/gh-app-token) | [受限角色派单验收](mac-host.md#受限角色派单验收) |
