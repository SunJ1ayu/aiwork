---
name: summary
description: 一轮评审跑完以后，汇总各家结论、核实、定级，决定下一步。
---

# summary — 一轮评审的汇总

评审与修复规则见 [REVIEW-RULES.md](https://github.com/SunJ1ayu/aiwork/blob/main/REVIEW-RULES.md)，项目已接受风险见项目 main 的
`.aiwork/accepted-risks.md`，放行条件见项目关卡策略。这里只定义 PR 评审的汇总；其他任务的汇总载体、验收和停的条件见 [任务类型入口](https://github.com/SunJ1ayu/aiwork/blob/main/docs/task-types.md)。

汇总是流程里固定的一步，不是谁的习惯：谁来做汇总见 `workflow/CLAUDE.md`「执行方提问与续接」的唯一定义（谁来做），做法都按这份。

## 什么时候做

什么时候汇总，见 REVIEW-RULES 开头「一轮」的定义。腿怎么审，见 REVIEW-RULES 第四节「多条评审腿审同一个 PR」第 1 条；跨轮次、跨各家的判断都在汇总这一步做。

## 读什么

- 当前 head 上各家的评审，以及 `review-pr --auto` 的本轮派发记录（位置见 README 的工具用法）；公开派发记录的内容定义见 `gate/README.md`「评审分档与派发」；公开来源不能确认的腿结果及原因照实标为未证实，不从报错文字推断；派发记录的 `unavailable`、`skipped_unavailable` 固定字段（family、state=暂不可用、since、expected_recovery）是「暂不可用」的唯一公开来源：`skipped_unavailable` 里的家族本轮因暂不可用被从抽选或备用顺序里拿掉、没派、不算没交卷（只含派发决定时因为暂不可用被拿掉的家族，执行方、已交卷、不在候选里的都不进）；`unavailable` 是收尾时的登记快照，可能含派出去后才登记暂不可用的家族，那些按 `attempts` 算已派；派没派只看 `attempts`，派出去了没交卷的腿照旧记没交卷；
- PR 说明，内容要求见 REVIEW-RULES 第一节「PR 说明」；
- 这个 PR 前几次汇总（发在 PR 上）；
- 业主写下的有效决定，查阅和记录方式见 REVIEW-RULES 第二节第 1 条「待办与业主决定」。结论取决于业主没写下来的意图时，见 REVIEW-RULES 第三节第 1 条。

## 怎么做

1. 去重：同一处问题合成一条，注明哪几家提的。
2. 核实：按 [REVIEW-RULES 第二节第 3 条「核实与五级证据」](https://github.com/SunJ1ayu/aiwork/blob/main/REVIEW-RULES.md#3-核实与五级证据)执行，逐条对照本 skill「汇总核对清单」。
3. 定级：见 REVIEW-RULES 第二节第 1 条。
4. 决定下一步：按 REVIEW-RULES 第三节第 5 条的优先顺序。选「合并」之前，先看关卡在当前 head 上的结论。
   - 增量复审无 P1 时，先在当前 head 发布本 skill 定义的「合并 / 无 P1」记录，正文明确「增量复审已无 P1，等待兜底后合并」；这条记录表达汇总下一步，不能授权合并。关卡按 REVIEW-RULES 第四节第 1 条等待兜底，并由唯一入口自动续派；不另外登录机器或直接派腿。兜底结束后再核实结果、决定下一步。记录读不清时关卡保守派兜底，不把未知说成已通过。
   - 兜底结果与增量复审结果分开核对，家数及允许拦截的范围只按 REVIEW-RULES 第四节第 1 条。兜底拦后的修改单、计轮和再次拦截的停手按 REVIEW-RULES 第三节第 1 条；交业主的两个选项按当时情况拟定。其余新发现照 P2 记待办，不派新一轮。
   - 普通 PR（不碰判卷面、不走 high、没有汇总降级、作者已知）：只差目标家数时，由汇总在 PR 上贴项目策略 `review_label` 登记的评审标签补派（标签触发见 `docs/review-handoff.md`「评审标签触发」；派发仍由评审机的 `review-pr --auto` 按合格 PASS 空位派）。同一 head 上贴一次只派一轮；要再派就在同一 head 上重新贴标签。补派期间不写只表示「已补派」的汇总记录（`next_step` 仍只有三档），补派的腿出结果后按新一轮汇总再写记录。同一 head 上所有候选家族都已试过（有结论或明确失败），合格 PASS 仍少于目标家数，就是凑不够，选交业主并写明缺几家。派发记录 `skipped_unavailable` 里报出的暂不可用家族既不算试过也不算没交卷：按固定字段单列「暂不可用、预计何时恢复」，不写原因、账号和报错原文；派出去后才登记进 `unavailable` 快照的家族算已派（派没派只看 `attempts`），按各自腿的结果记，不重复单列。暂不可用或别的缺项让这一轮到不了底线或目标家数时，选交业主写明缺什么；需要业主拍板或做事时按项目规矩提醒业主（写什么、怎么攒见 `workflow/CLAUDE.md`「谁来做」）。
   - 判卷面、high、汇总降级或作者未知的 PR：除了业主批准还缺别的（比如额度不够、凑不齐最低家数），就选交业主，写明缺什么；条件齐了也要业主在当前 head 上批准并贴合并标签。
   派修改单的规则和格式见 `delegate` skill。P2 放不放进这张单，见 REVIEW-RULES 第三节第 4 条。
5. 发到 PR 上：使用项目策略 `modification_rounds.summary_account` 登记的账号，向这次核实的完整 head 提交一条 COMMENT 评审，正文按本 skill「汇总的格式」。发出后不编辑；纠错先交业主，不用改写或再发一条相互冲突的记录覆盖。业主批准后续派修改单时，也向该完整 head 新发一条「照单修」记录并附完整修改单；同一 head 的「交业主」后接「照单修」或补审后接「合并」是正常推进，不改写此前记录。关卡复用评审和改写记录读取它；汇总不批准、不贴合并标签、不推代码。普通 PR 在当前 head 上只有够数合格 PASS、业主批准，没有任何汇总账号记录时，关卡才直接合并；汇总账号在当前 head（含已核实的干净同步沿用来源）上写过任何记录（包括「合并 / 无 P1」、同一 head 多条、读不清）时，这一单改由业主批准并贴合并标签：汇总记录只能挡、不能授权。汇总只通过评审记录表态，PR 普通评论不作为直接合并的判断依据。未启用该策略的项目保持原来的非 `reviewer_bot` 账号 COMMENT 做法，关卡不显示轮数。
6. 下一步写「合并」或「交业主」的那次汇总，当场把这个 PR 历次汇总里还没记的 P2 都按 REVIEW-RULES 第二节第 1 条「待办与业主决定」记入项目待办。

## 发布前改级的核实与误报统计

逐条核实评审中「未指明本单起因、已按 P2 发布」一节，发布前判据见 [REVIEW-RULES 第二节](../../../REVIEW-RULES.md)。核实确属本单问题的，在本次汇总重新定为 P1 并按既有修改单流程处理；腿指的位置与问题明显无关的，按不成立处理，并在本次汇总评审的正文中记录误报。其余按核实后的级别处理。

误报统计唯一载体是汇总评审正文中的 `aiwork-false-positive` 围栏：JSON 对象含 `head_sha` 和 `findings` 数组，每项写 `review_id`（来源评审编号）、`finding_index`（原清单 findings 数组的零起始下标）、`family` 和 `evidence`（核实依据）。误报围栏放在 `aiwork-summary` 记录围栏之前。后续统计按仓库、来源评审编号与发现编号去重，从登记汇总账号未改写的评审记录读取；该围栏仅用于统计，不授权关卡放行。不修改 `aiwork-summary` 的字段。核实和重新定级照常写在同次汇总正文；直接合并与业主批准按既有流程。

## 汇总核对清单

每轮核对 [REVIEW-RULES 第一节「运行边界与部署验收」](https://github.com/SunJ1ayu/aiwork/blob/main/REVIEW-RULES.md#运行边界与部署验收)，记录适用项的核对结果。

每个 PR 各记一份：从本 PR 此前评审、汇总里已核实的坑整理，留在 PR 的汇总记录里；第一次没有历史时可以为空。本轮新核实的坑补入，后续汇总逐条对照实际改动和运行结果。任务单怎么写，见 `delegate` skill。

## 汇总的格式

- 标题：独立审核 · head <短提交号> · 第 N 次汇总
- 这一次做对了什么；核实记录见 REVIEW-RULES 第二节第 3 条；各家结果（谁 PASS、谁 BLOCK、谁 NEEDS_MORE_INFO 及缺什么、谁失败及原因）；因暂不可用跳过没派的家族按派发记录 `skipped_unavailable` 的固定字段单列（family、暂不可用、登记时间、预计何时恢复），与派出去了没交卷的腿分开写；`unavailable` 快照里派出去后才登记的家族按已派的腿写、不重复单列；不写原因、账号和报错原文；
- 汇总核对清单及核对结果，见本 skill「汇总核对清单」；
- 每条 P1：要写的项见 REVIEW-RULES 第二节第 2 条，再补哪家提的；派修改单的规则和格式见 `delegate` skill；
- P2、P3；
- 刹车：按 REVIEW-RULES 第三节第 2 条判断 PR 类别并核对同根源争议的两支停手条件，记录判断依据；触发文档类刹车时不派修改单，选择题的写法按该条指向的交业主写法，下一步行按该条填写。按第三节第 1 条的读数口径核对并记录轮数与停信号；逐条列出修改单、例外决定出处及当前关卡读数，对照人工张数和关卡显示。例外只按该决定的适用范围记录，不当作全项目上限变更；历史记录的处理见本 skill「怎么做」第 5 条和下方机器记录的计数约定；
- 「评审的处理」表：来源 | 处理；
- 结论行在前：写法见 REVIEW-RULES 第二节第 2 条。
- 下一步行在后：填 REVIEW-RULES 第三节第 5 条里的一档。

启用 `modification_rounds` 的项目在同一条评审正文中放恰好一个下列定义 `title` 命名的记录围栏，块内是符合定义的 JSON 元数据；这是机器记录格式的唯一定义。评审的 `commit_id` 必须与 `head_sha` 一致，正文下一步和是否有 P1 必须与元数据一致。

真正的记录围栏在正文顶层，起止行都顶格写三个反引号，起始行的围栏名紧跟反引号；行尾可有空格或制表符，换行可用 LF 或 CRLF。缩进 1–3 格、围栏名前留空白或用其他围栏写的同名顶层记录都是错格式，显示读不清。证据和修改单里引用、举例的旧记录用 Markdown 块引用（每行加 `> `），或包在另一个代码围栏里（反引号围栏须比内层长，也可用波浪号）；引用内部的同名围栏不算记录，单独出现也不把未知变读不清。四格缩进的代码同样不是顶层记录；两个未被引用的记录仍然读不清。以下是引用示例，测试直接读取这些示例与关卡对照：

`````markdown
> ```aiwork-summary
> {"head_sha":"0000000000000000000000000000000000000000","next_step":"合并","has_p1":false}
> ```
`````

`````markdown
````markdown
```aiwork-summary
{"head_sha":"0000000000000000000000000000000000000000","next_step":"合并","has_p1":false}
```
````
`````

`````markdown
~~~markdown
```aiwork-summary
{"head_sha":"0000000000000000000000000000000000000000","next_step":"合并","has_p1":false}
```
~~~
`````

完整修改单是记录围栏结束后的全部 Markdown，直接写标题、换行、列表和代码块，不放进 JSON 字符串，也不另抄一份；机器读取这段原文。`next_step` 为「照单修」时，这段正文必须非空。没有修改单时围栏后留空；核实证据、结论、表格等都放在记录围栏前。

「照单修」的完整修改单内必须另放恰好一个顶层 `aiwork-summary-p1` 围栏，起止格式与上方记录围栏相同；里面只列本次汇总核实后的**全部 P1**，不得放各腿报告或 P2/P3。去重后每条 P1 在此出现一次，`id` 是本次汇总内唯一的问题编号，`location` 写仓库相对文件和行号，`problem` 写触发、实际与预期表现以及可核对的复现。原始报告的来源与核实证据留在汇总正文。机器从关卡选定的同一条未改写「照单修」记录的修改单中取该清单；旧记录没有清单或格式不符时退回全审，不从自由文字猜补。此附属清单不改变 `aiwork-summary` 元数据或计数；兜底条件见 REVIEW-RULES 第四节第 1 条；因为它属于完整修改单，现有同类记录冲突核对也覆盖它。

```aiwork-summary-p1-schema
{
  "title": "aiwork-summary-p1",
  "type": "object",
  "additionalProperties": false,
  "required": ["p1"],
  "properties": {
    "p1": {
      "type": "array", "minItems": 1,
      "items": {
        "type": "object", "additionalProperties": false,
        "required": ["id", "location", "problem"],
        "properties": {
          "id": {"type": "string", "pattern": "\\S"},
          "location": {"type": "string", "pattern": "\\S"},
          "problem": {"type": "string", "pattern": "\\S"}
        }
      }
    }
  }
}
```

同一清单内 `id` 不得重复。该围栏只是复审核对输入，不能直接授权合并；评审范围见 REVIEW-RULES 第四节第 1 条。

```aiwork-summary-schema
{
  "title": "aiwork-summary",
  "type": "object",
  "additionalProperties": false,
  "required": ["head_sha", "next_step", "has_p1"],
  "properties": {
    "head_sha": {"type": "string", "pattern": "^[0-9a-f]{40}$"},
    "next_step": {"type": "string", "enum": ["交业主", "照单修", "合并"]},
    "has_p1": {"type": "boolean"}
  },
  "allOf": [
    {
      "if": {"properties": {"next_step": {"const": "照单修"}}},
      "then": {"properties": {"has_p1": {"const": true}}}
    },
    {
      "if": {"properties": {"next_step": {"const": "合并"}}},
      "then": {"properties": {"has_p1": {"const": false}}}
    }
  ]
}
```

关卡只认登记账号发出且未改写的记录，按不同 `head_sha` 的「照单修」计数，业主破例派单同样写这条记录并计数；同一 head 按 `next_step` 分类，各类重复记录只保留首次出现，同类字段或修改单原文不同则读不清。不同类记录按发出时间推进，不互相覆盖，也不因推进丢掉已派修改单的计数。合入 main、失败腿重派和小改本身不加轮。同一记录以最早的提交时间、再按最小评审编号确定首次出现，迟到的重复记录不更新它的时刻；去重后最新汇总按提交时间、再按评审编号确定，与接口返回次序无关；停的定义见 REVIEW-RULES 第三节第 1 条。没新记录的旧 PR 显示未知；带记录围栏的评审被改写、格式错误、head 不一致或记录冲突显示读不清；无记录围栏的评审不参与计数。轮数显示本身不授权放行；兜底等待条件见 REVIEW-RULES 第四节第 1 条；当前 head 上汇总账号的任何记录（包括合法的「合并 / 无 P1」、读不清的、同一 head 多条）都会让普通 PR 不再直接合并，见 `gate/README.md`「普通 PR 直接合并」。

### 汇总降级

评审腿判 BLOCK、汇总按 REVIEW-RULES 第二节第 1 条核实后认为只算 P2 时，汇总账号在当前 head（或关卡核实过的干净同步沿用来源提交）上另发一条 COMMENT 评审，正文放恰好一个 `aiwork-downgrade` 记录围栏，写明核实过程（跑过什么、为什么不算 P1）和被降级的评审编号；降级结论也写在这条评审正文里。这是降级记录格式的唯一定义。评审的 `commit_id` 必须与记录里的 `head_sha` 一致，且这个提交是当前 head 或已核实的干净同步沿用来源；发出后不编辑。别人写的、没被沿用的旧 head 上的、改写过的、格式不合的记录，关卡都不认。干净同步沿用来源上的降级记录跟来源上的评审一样继续算数，不因同步失效；但记录只能降它自己那条提交上的 BLOCK，不能降别的提交的 BLOCK。

```aiwork-downgrade
{"head_sha":"0000000000000000000000000000000000000000","reviews":[12,15],"evidence":"跑了复现脚本……"}
```

```aiwork-downgrade-schema
{
  "title": "aiwork-downgrade",
  "type": "object",
  "additionalProperties": false,
  "required": ["head_sha", "reviews", "evidence"],
  "properties": {
    "head_sha": {"type": "string", "pattern": "^[0-9a-f]{40}$"},
    "reviews": {"type": "array", "minItems": 1, "uniqueItems": true, "items": {"type": "integer", "minimum": 1, "maximum": 9007199254740991}},
    "evidence": {"type": "string", "minLength": 1, "pattern": "\\S"}
  }
}
```

降级把列出的同一提交上的 BLOCK 从 G5 移走，不等于批准：仍要业主在当前 head 上批准，且批准要晚于最后一条 BLOCK（含被降级的）；这一单也不能由关卡直接合并，仍要合并标签。降级后哪些评审按家族计入 G3 / G6、还差什么才放行，见 `gate/README.md`「汇总降级」。记录只加不减，要撤回由业主决定。降级不改变 P1/P2 的判定标准；降级记录和汇总记录分开写，不能互相替代。

## 标签派活占位

判断派活占位与释放时，使用 [标签来源规则入口](https://github.com/SunJ1ayu/aiwork/blob/main/docs/mac-host.md#规则入口)，不在汇总另定结束条件。

破例派单记录示例（将 head 替换为本轮完整提交，修改单写在围栏后）：

````aiwork-exception-example
```aiwork-summary
{"head_sha":"0000000000000000000000000000000000000000","next_step":"照单修","has_p1":true}
```
## 修改单

```aiwork-summary-p1
{"p1":[{"id":"P1-1","location":"src/example.py:12","problem":"调用示例入口时得到错误结果；应返回规定值。复现与核实见本次汇总。"}]}
```

按业主本次例外决定修复已核实的问题，列出决定出处与完整修改要求。
````
