import { authorOf } from "../gate/decide.mjs";
// 项目接入关卡只有一种方式：.aiwork/policy.json，加上与 templates/ 相同的两份 workflow。
// 跑法:node --test tests/test_aiwork_gate_workflow.mjs
import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { existsSync, readFileSync, statSync, mkdtempSync, mkdirSync, copyFileSync, writeFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { pathToFileURL } from "node:url";
import { globToRegExp, matchAny } from "../gate/decide.mjs";
import { validatePolicy } from "../gate/run.mjs";

const ROOT = new URL("../", import.meta.url);
const read = (path) => readFileSync(new URL(path, ROOT), "utf8");
const exists = (path) => existsSync(new URL(path, ROOT));
const policy = () => JSON.parse(read(".aiwork/policy.json"));

// 从 CI 总跑入口、tests/_* 和已保护的 bin 文件追踪框架依赖；
// 普通套件不作为入口，传给框架执行的被测命令也不展开。
// tests/ 里其余文件只能是总跑登记的套件、套件用 node --test 点名要跑的判据、fixtures/、mutation-*.sh。
function tracked(prefix) {
  return execFileSync("git", ["ls-files", "-z", "--", prefix], { cwd: new URL(".", ROOT) })
    .toString("utf8")
    .split("\0")
    .filter(Boolean);
}

function ciRunners() {
  const runners = [...new Set([...read(".github/workflows/ci.yml").matchAll(/\b(bin\/[A-Za-z0-9_.-]+)/g)].map((m) => m[1]))].filter(exists);
  assert.deepEqual(runners, ["bin/rust-check-review-tooling"]);
  return runners;
}

function ciSuites() {
  const runners = ciRunners();
  const suites = [...read(runners[0]).matchAll(/\$ROOT\/(tests\/[^"|\s]+)/g)].map((m) => m[1]);
  assert.ok(suites.length >= 2 && suites.every(exists), "总跑清单里要有真实套件");
  return suites;
}

function suiteExamFiles(suites) {
  const files = tracked("tests");
  const owned = new Set();
  for (const suite of suites) {
    for (const line of read(suite).split("\n")) {
      if (/^\s*#/.test(line) || !line.includes("node --test")) continue;
      for (const match of line.matchAll(/tests\/[A-Za-z0-9_.*?-]+/g)) {
        const re = globToRegExp(match[0]);
        for (const file of files) if (re.test(file)) owned.add(file);
      }
    }
  }
  return owned;
}

function judgingFramework() {
  const suites = new Set(ciSuites());
  const exam = suiteExamFiles([...suites]);
  const framework = [];
  const violations = [];
  for (const file of tracked("tests")) {
    if (suites.has(file) || exam.has(file) || file.startsWith("tests/fixtures/")) continue;
    if (/^tests\/mutation-[^/]+\.sh$/.test(file)) continue;
    if (/^tests\/_[^/]+$/.test(file)) {
      framework.push(file);
      continue;
    }
    violations.push(file);
  }
  assert.deepEqual(violations, [], `tests/ 里这些文件既不是套件也不是 tests/_* 框架:${violations.join("、")}`);
  for (const path of [
    "tests/_no-egress.sh",
    "tests/_no_egress.py",
    "tests/_test_settings.py",
  ]) {
    assert.ok(framework.includes(path), `量具:框架里有 ${path}`);
  }
  assert.ok(exam.has("tests/test_aiwork_gate.mjs"), "量具:总跑套件点名的判据文件不算框架");
  return framework.sort();
}

function frameworkRoots(current = policy()) {
  return [...new Set([
    ...judgingFramework(), ...ciRunners(),
    ...tracked("bin").filter((path) => matchAny(current.judging_surface, path)),
  ])].sort();
}

function sameDirectoryCalls(file, code) {
  const found = [];
  // Shell/Python shared launchers spell exec as """exec". A command or
  // source operand is an edge, also after a selected interpreter and flags;
  // an array, diagnostic or fixture string is not.
  const calls = /^\s*(?:(?:"""exec"|exec|source|\.)\s+)?(?:"\$\{[^}]+\}"\s+(?:-[A-Za-z]+\s+)*)?(["'])(\$\([^\n]+?\)|\$(?:\{(?:BIN|BIN_DIR)\}|(?:BIN|BIN_DIR)))\/([A-Za-z0-9_.-]+)\1(?=\s|$)/gm;
  for (const match of code.matchAll(calls)) {
    const directory = match[2];
    if (directory.startsWith("$(") &&
        (!/\bdirname\b/.test(directory) || !/\$0|\$\{?BASH_SOURCE/.test(directory) ||
         [...directory.matchAll(/\bdirname\b/g)].length !== 1)) continue;
    const prefix = file.slice(0, file.lastIndexOf("/") + 1);
    found.push(prefix + match[3]);
    // The shared Python launcher executes its next same-directory argument.
    if (match[3] === "_python") {
      const rest = code.slice(match.index + match[0].length).split("\n", 1)[0];
      const operand = /^\s+(["'])(\$(?:\{(?:BIN|BIN_DIR)\}|(?:BIN|BIN_DIR)))\/([A-Za-z0-9_.-]+)\1(?=\s|$)/.exec(rest);
      if (operand) found.push(prefix + operand[3]);
    }
  }
  return found;
}

function sameDirectoryImports(file, code) {
  const prefix = file.slice(0, file.lastIndexOf('/') + 1);
  const found = [];
  const statements = /^\s*(?:from[ \t]+(\.?[A-Za-z_]\w*)[ \t]+import\b|import[ \t]+([^\n;]+))/gm;
  for (const match of code.matchAll(statements)) {
    const modules = match[1] ? [match[1]] : match[2].split(',')
      .map(part => /^\s*([A-Za-z_]\w*)/.exec(part)?.[1]).filter(Boolean);
    found.push(...modules.map(module => prefix + module.replace(/^\./, '') + '.py'));
  }
  return found;
}

function binCalledByFramework(framework, readSource = read,
    isFile = path => exists(path) && statSync(new URL(path, ROOT)).isFile()) {
  const found = new Set();
  const visited = new Set(framework);
  const pending = [...framework];
  for (const file of pending) {
    const code = readSource(file).replace(/#.*$/gm, "");
    const references = [
      ...[...code.matchAll(/\bbin\/[A-Za-z0-9_.-]+/g)].map((match) => match[0]),
      ...sameDirectoryCalls(file, code),
      ...sameDirectoryImports(file, code),
    ];
    for (const path of references) {
      if (!isFile(path)) continue;
      if (path.startsWith("bin/")) found.add(path);
      if (!visited.has(path)) {
        visited.add(path);
        pending.push(path);
      }
    }
  }
  return [...found].sort();
}

// high 同样不手列:bin 里真正碰私钥、令牌、git push、gh release 的文件。
const PUBLICATION_RE = /['"]op['"]\s*:\s*['"](?:push|collaboration-token)['"]|\bself\.git\(['"]push['"]/;
const HIGH_RE = new RegExp([
  /PRIVATE KEY/.source,
  /\breview_token\b/.source,
  /openssl [^\n]*\s-sign\b/.source,
  /\bapp[-_]key\b/.source,
  /\/access_tokens\b/.source,
  /\bGH_TOKEN\s*=/.source,
  /\bprocess\.env\.GH_TOKEN\b/.source,
  /\bGIT_ASKPASS\s*=/.source,
  /\bload_shapes\b/.source,
  /\bgit push\b/.source,
  /\bgh release\b/.source,
  PUBLICATION_RE.source,
].join("|"));

function highFiles() {
  const found = tracked("bin").filter((path) => !path.endsWith(".pyc") && HIGH_RE.test(read(path)));
  // Publication wrappers inherit protection from the sensitive operation they
  // execute/import; names and the number of wrappers are not a second registry.
  const publication = new Set(found.filter(path => PUBLICATION_RE.test(read(path))));
  let changed = true;
  while (changed) {
    changed = false;
    for (const path of tracked('bin').filter(path => !path.endsWith('.pyc'))) {
      if (publication.has(path)) continue;
      const code = read(path);
      if ([...sameDirectoryCalls(path, code), ...sameDirectoryImports(path, code)]
          .some(dependency => publication.has(dependency))) {
        publication.add(path);
        changed = true;
      }
    }
  }
  for (const path of publication) if (!found.includes(path)) found.push(path);
  for (const path of ["bin/gh-app-token", "bin/_secret-shapes", "bin/_secret_shapes.py", "bin/privacy-check", "bin/review-pr", "bin/aiwork-config", "bin/_aiwork_config.py",
      "bin/aiwork-push-broker", "bin/_guarded_push_client.py", "bin/_push-askpass",
      "bin/aiwork-push-client", "bin/git-remote-aiwork"]) {
    assert.ok(found.includes(path), `量具:扫得到 ${path}`);
  }
  for (const path of ["bin/submimo", "bin/subkimi", "bin/_review_result.py", "bin/rust-check-review-tooling"]) {
    assert.ok(!found.includes(path), `对照:${path} 只在字面上碰到这些词,不算`);
  }
  assert.equal(HIGH_RE.test("git push origin HEAD"), true);
  assert.equal(HIGH_RE.test("gh release create v1"), true);
  assert.equal(HIGH_RE.test("GIT_ASKPASS=helper"), true);
  assert.equal(HIGH_RE.test("GIT_ASKPASS"), false);
  assert.equal(HIGH_RE.test("模型发布当天"), false);
  return found;
}

test("本仓库的两份 workflow 与模板逐字相同", () => {
  assert.equal(read(".github/workflows/aiwork-gate.yml"), read("templates/aiwork-gate.yml"));
  assert.equal(read(".github/workflows/aiwork-review-ping.yml"), read("templates/aiwork-review-ping.yml"));
});

test("文档：只有被白名单挡下的普通 PR 才要业主批准，合并路径由检查摘要区分", () => {
  const readme = read("gate/README.md");
  assert.doesNotMatch(readme, /其余 PR 仍要业主在当前 head 上批准并贴合并标签/);
  assert.match(readme, /被白名单挡下（当前 head 或已核实的干净同步沿用来源上有不允许的记录）的普通 PR 要业主在当前 head 上批准并贴合并标签/);
  assert.match(readme, /只到底线、没有不允许记录的普通 PR 仍按合并标签合并，不额外要求业主批准/);
  const rules = read("REVIEW-RULES.md");
  assert.doesNotMatch(rules, /否则业主批准并贴合并标签/);
  assert.match(rules, /被白名单挡下的要业主批准并贴合并标签/);
  assert.match(read("workflow/skills/patrol/SKILL.md"), /「实际合并路径」写明按目标家数直接合并/);
});

test("文档：汇总记录只能挡不能授权，任何汇总记录都不让普通 PR 直接合并", () => {
  const readme = read("gate/README.md");
  assert.doesNotMatch(readme, /「允许的记录」只有三种/);
  assert.doesNotMatch(readme, /唯一一条格式合法、发出后未改写、写「合并」且 `has_p1: false` 的汇总记录/);
  assert.match(readme, /「允许的记录」只有两种/);
  assert.match(readme, /汇总账号的记录只能挡、不能授权/);
  assert.match(readme, /写过任何记录，普通 PR 都不直接合并，合法的「合并 \/ 无 P1」记录也一样/);

  const skill = read("workflow/skills/summary/SKILL.md");
  assert.doesNotMatch(skill, /汇总唯一合法「合并」且无 P1 的记录外没有别的记录/);
  assert.match(skill, /汇总记录只能挡、不能授权/);
  assert.match(skill, /汇总账号在当前 head（含已核实的干净同步沿用来源）上写过任何记录/);

  const workflow = read("workflow/CLAUDE.md");
  assert.match(workflow, /当前 head 上没有汇总记录时由关卡直接合并/);
});

test("文档：干净同步沿用来源上的汇总降级跟原评审一样继续算数，只降同一提交的 BLOCK", () => {
  const readme = read("gate/README.md");
  assert.doesNotMatch(readme, /旧 head 上（包括同步沿用的来源提交）的/);
  assert.doesNotMatch(readme, /列出的编号都是当前 head 上评审机器人的 BLOCK/);
  assert.match(readme, /干净同步沿用来源上的降级记录跟来源上的评审一样继续算数，不因同步失效/);
  assert.match(readme, /每条记录只能降它自己那条提交上的 BLOCK，不能降别的提交（包括当前 head）的 BLOCK/);

  const skill = read("workflow/skills/summary/SKILL.md");
  assert.doesNotMatch(skill, /别人写的、旧 head 上的、改写过的、格式不合的记录，关卡都不认/);
  assert.match(skill, /干净同步沿用来源上的降级记录跟来源上的评审一样继续算数，不因同步失效/);
  assert.match(skill, /记录只能降它自己那条提交上的 BLOCK，不能降别的提交的 BLOCK/);
});

test("文档：本家构建身份的核对方法只写在受控推送一处，部署清单只写指向", () => {
  // #352 把核对命令从部署清单里删掉后没有任何文档接住（#356）；
  // 命令从仓库里推出来：全部受跟踪的 Markdown 里只许出现在一处。
  const commands = ["check-app-role build --resolve", "gh-app-token build --repo SunJ1ayu/aiwork --grant"];
  for (const command of commands) {
    const homes = tracked(".").filter((file) => file.endsWith(".md"))
      .flatMap((file) => read(file).split(command).length - 1 ? [file] : []);
    assert.deepEqual(homes, ["docs/guarded-push.md"], `${command} 只能在受控推送写明一处`);
  }
  const method = read("docs/guarded-push.md").split("\n## 部署边界与更新\n")[1].split(/\n## /)[0];
  for (const command of commands) assert.match(method, new RegExp(command.replace(/[/.]/g, "\\$&")));
  assert.match(method, /发布环境/);
  assert.match(method, /本机操作员/);
  assert.match(method, /不读别的家族的钥匙/);
  // #361：两个变量对两条命令都要生效。只给第一条带时，第二条解析成通用 build，
  // 残留的 build.env 能让 --grant 假通过；这句警告不能只留在历史版本里。
  assert.match(method, /两个变量对两条命令都生效/);
  assert.match(method, /不带派活家族只会解析成通用 `build`，只放着通用 `build\.env` 也能通过，这种通过不算核对过本家身份/);
  const checklist = read("gate/README.md").split("\n").find((line) => /^4\. /.test(line) && line.includes("本家构建身份"));
  assert.ok(checklist, "部署清单第 4 步要核对本家构建身份");
  assert.match(checklist, /docs\/guarded-push\.md#部署边界与更新/);
  assert.doesNotMatch(checklist, /check-app-role|--grant/);
});

test("aiwork-gate workflow：先检出调用方 main 的策略，再检出 aiwork main 的关卡，不检出 PR", () => {
  const text = read("templates/aiwork-gate.yml");
  assert.match(text, /^name: aiwork-gate$/m);
  assert.match(text, /types: \[opened, synchronize, reopened, ready_for_review, converted_to_draft, closed, labeled, edited\]/);
  assert.match(text, /workflows: \[ci, aiwork-review-ping\]/);
  assert.match(text, /types: \[requested, in_progress, completed\]/);
  assert.doesNotMatch(text, /^ {2}pull_request:/m);
  assert.deepEqual(text.match(/^permissions:\n((?: {2}[^\n]+\n)+)/m)?.[1].trim().split("\n").map((line) => line.trim()).sort(), [
    "actions: read", "contents: read", "issues: read", "pull-requests: read",
  ], "workflow 凭证只保留读取事实和检出所需的权限");
  assert.match(text, /group: aiwork-gate/);
  assert.match(text, /cancel-in-progress: false/);
  assert.match(text, /environment: aiwork-gate/);
  assert.equal(text.match(/persist-credentials: false/g)?.length, 2);
  assert.match(text, /ref: \$\{\{ github\.event\.repository\.default_branch \}\}/);
  assert.match(text, /path: caller/);
  assert.match(text, /repository: SunJ1ayu\/aiwork/);
  assert.match(text, /ref: main/);
  assert.match(text, /path: aiwork/);
  assert.match(text, /node-version: "22"/);
  assert.match(text, /working-directory: aiwork/);
  assert.match(text, /AIWORK_POLICY_PATH: \$\{\{ github\.workspace \}\}\/caller\/\.aiwork\/policy\.json/);
  assert.match(text, /^ {8}run: node gate\/main\.mjs$/m);
  assert.doesNotMatch(text, /github\.event\.pull_request\.head/);
  assert.doesNotMatch(text, /github\.sha/);
  const run = text.split(/^  [A-Za-z][\w-]*:/m).flatMap(job => job.split(/^ {8}run: /m).slice(1)).join("\n");
  assert.doesNotMatch(run, /\$\{\{/);
});

test("aiwork-review-ping：无权限，只敲门，不把事件内容拼进 shell", () => {
  const text = read("templates/aiwork-review-ping.yml");
  assert.match(text, /^name: aiwork-review-ping$/m);
  assert.match(text, /types: \[submitted, edited, dismissed\]/);
  assert.match(text, /^permissions: \{\}$/m);
  assert.match(text, /^ {6}- run: echo "有新评审,触发 aiwork-gate 重算"$/m);
  const run = text.split(/^ {6}- run: /m).slice(1).join("\n");
  assert.doesNotMatch(run, /\$\{\{/);
});

test("关卡代码更新有定时门铃，间隔与文档一致，定时事件不被过滤", () => {
  const text = read("templates/aiwork-gate.yml");
  const cron = text.match(/^  schedule:\n    - cron: ['"]([^'"]+)['"]$/m)?.[1];
  assert.ok(cron, "不能只靠调用方事件等待关卡代码更新");
  const [minutes, ...rest] = cron.split(/\s+/);
  assert.deepEqual(rest, ["*", "*", "*", "*"], "每天每小时都要重算");
  const ticks = minutes.split(",").map(Number);
  assert.ok(ticks.length > 1 && ticks.every((n, i) => Number.isInteger(n) && n > 0 && n < 60 && (!i || n > ticks[i - 1])),
    "避开整点，分钟必须有序且不重复");
  const maxGap = Math.max(...ticks.map((n, i) => (ticks[(i + 1) % ticks.length] + (i === ticks.length - 1 ? 60 : 0)) - n));
  assert.ok(maxGap <= 15, "关卡代码变化后的计划等待不得超过 15 分钟");
  const row = read("gate/README.md").split("\n").find((line) => line.startsWith("| 关卡代码"));
  assert.ok(row, "门铃表要包含关卡代码本身");
  assert.equal(Number(row.match(/计划间隔 (\d+) 分钟/)?.[1]), maxGap, "文档不能另维护一个间隔");
  const readme = read("gate/README.md");
  const limit = Number(readme.match(/每仓库每小时 (\d+) 次/)?.[1]);
  const sample = Number(readme.match(/P=H=(\d+) 时 REST\/小时/)?.[1]);
  assert.ok(limit > 0 && sample > 0, "开销表要给出额度与示例规模");
  const budget = readme.match(/即约 `(\d+) \+ (\d+)P` 次 REST 请求/);
  assert.ok(budget, "开销公式由整机测试与真实请求数比对");
  const [, fixed, perPr] = budget.map(Number);
  const perHour = ticks.length;
  const perDay = 24 * perHour;
  const eventExhaustion = Math.floor((limit / (perHour + 1) - fixed) / perPr) + 1;
  const scheduleExhaustion = Math.ceil((limit / perHour - fixed) / perPr);
  assert.equal(readme.split("\n").find((line) => line.startsWith("| 当前 cron |")),
    `| 当前 cron | ${perHour} | ${perDay} | ${perHour * (fixed + perPr * sample)} | ${2 * perDay} | ${perDay} | ${eventExhaustion} | ${scheduleExhaustion} |`,
    "频率、用量和额度阈值都必须从模板 cron 推出，不能只改门铃间隔");
  assert.match(row, /延迟|丢弃/);
  assert.match(read("gate/README.md"), /60 天/);
  assert.match(text.split(/^  gate:/m)[1], /if: always\(\)/, "定时触发和保存失败均走完整关卡");
});

test("aiwork 自己的策略：真拦截，不登记共用的 build 账号，罩住密钥、发布和判卷面", () => {
  const policy = JSON.parse(read(".aiwork/policy.json"));
  validatePolicy(policy);
  assert.equal(policy.check_name, "aiwork-gate");
  assert.equal(policy.builders["aiwork-build[bot]"], undefined);
  assert.equal(policy.modification_rounds.summary_account, "SunJ1ayuBoT");
  assert.equal(policy.builders[policy.modification_rounds.summary_account], undefined);
  for (const [login, {family}] of Object.entries(policy.builders)) {
    assert.equal(authorOf({ covers_head: true, actors: [login] }, policy).family, family);
  }
  assert.equal(policy.high_min_families, 2);
  for (const path of [
    ".github/workflows/ci.yml",
    ".aiwork/policy.json",
    "gate/main.mjs",
    "REVIEW-RULES.md",
    "AGENTS.md",
    "CLAUDE.md",
    "workflow/CLAUDE.md",
    "bin/rust-check-review-tooling",
    "tests/_no-egress.sh",
    "tests/_no_egress.py",
    "templates/aiwork-gate.yml",
    "templates/aiwork-review-ping.yml",
  ]) {
    assert.equal(matchAny(policy.judging_surface, path), true, path);
  }
  for (const path of [
    "bin/gh-app-token",
    "bin/privacy-check",
    "bin/_secret-shapes",
    "bin/_secret_shapes.py",
    "bin/review-pr",
  ]) {
    assert.equal(matchAny(policy.high, path), true, path);
  }
});

test("关卡自己的测试在判卷面", () => {
  const current = policy();
  const gateTests = tracked("tests").filter((path) =>
    /^tests\/test_aiwork_gate[^/]*\.mjs$/.test(path) || path === "tests/test-aiwork-gate.sh");
  for (const path of [
    "tests/test_aiwork_gate.mjs",
    "tests/test_aiwork_gate_workflow.mjs",
    "tests/test_aiwork_gate_run.mjs",
    "tests/test_aiwork_gate_main.mjs",
    "tests/test-aiwork-gate.sh",
  ]) {
    assert.ok(gateTests.includes(path), path);
  }
  const missing = gateTests.filter((path) => !matchAny(current.judging_surface, path));
  assert.deepEqual(missing, [], `关卡自己的测试改了不用业主批准:${missing.join("、")}`);
  assert.equal(matchAny(current.judging_surface, "tests/test_review_pr.py"), false, "普通测试文件不算判卷面");
});

test("判卷框架及 CI 总跑入口调用的工具都在判卷面", (t) => {
  const current = policy();
  const roots = frameworkRoots(current);
  const required = [...roots, ...binCalledByFramework(roots)];
  t.diagnostic(`框架依赖:${[...new Set(required)].sort().join("、")}`);
  const missing = required.filter((path) => !matchAny(current.judging_surface, path));
  assert.deepEqual(missing, [], `这些框架文件改了不用业主批准:${missing.join("、")}`);
  assert.equal(matchAny(current.judging_surface, "tests/_future_harness.sh"), true, "tests/_* 是一条 glob，新框架文件也要罩住");
  assert.equal(matchAny(current.judging_surface, "tests/test_foo.py"), false, "普通测试文件不算判卷面");
  assert.equal(matchAny(current.judging_surface, "bin/subcodex"), false, "被测代码不进判卷面");
});

test("框架调用推导沿启动链找到解释器辅助，不纳入普通套件的被测代码", () => {
  const called = binCalledByFramework(frameworkRoots());
  for (const path of ["bin/_python", "bin/_programs.sh"]) {
    assert.ok(called.includes(path), `启动链必须推导到 ${path}`);
  }
  assert.equal(called.includes("bin/subcodex"), false, "套件调用的被测代码不是框架依赖");
});

test("同目录调用按执行位置追踪，递归遇环终止，不把命令数组当作已执行", () => {
  const sources = new Map([
    ["bin/aiwork-timeout", '"""exec" "$(dirname "$(realpath "$0")")/_python" "$0" "$@"\n' +
      'COMMAND=("$BIN/subcodex" "$@")\n# exec "$BIN/subcodex"\n'],
    ["bin/_python", 'source "${BIN_DIR}/_programs.sh"\n'],
    ["bin/_programs.sh", '. "$BIN/_python"\n'],
  ]);
  assert.deepEqual(binCalledByFramework(["bin/aiwork-timeout"], (file) => sources.get(file)),
    ["bin/_programs.sh", "bin/_python"]);
  assert.deepEqual(sameDirectoryCalls("bin/_python", 'exec "$BIN_DIR/_programs.sh"\n'),
    ["bin/_programs.sh"]);
});

test("决定评审归属和家族的代码在判卷面或 high", () => {
  const current = policy();
  const tracked = execFileSync("git", ["ls-files", "-z"], { cwd: new URL(".", ROOT) })
    .toString("utf8")
    .split("\0")
    .filter((path) => path && exists(path) && statSync(new URL(path, ROOT)).isFile());
  const files = tracked.filter((path) => /^ADAPTER_IDENTITIES\s*=/m.test(read(path)));
  assert.deepEqual(files, ["bin/_review_result.py"]);
  const missing = files.filter((path) => !matchAny(current.judging_surface, path) && !matchAny(current.high, path));
  assert.deepEqual(missing, [], `改家族登记表不用业主批准:${missing.join("、")}`);
});

test("high 清单从 bin 里碰私钥、令牌、推送、发布的文件推出来", () => {
  const current = policy();
  const missing = highFiles().filter((path) => !matchAny(current.high, path));
  assert.deepEqual(missing, [], `这些文件改了只要一家 PASS:${missing.join("、")}`);
});

// 业主选择整条隔离保障链：从实际腿入口沿仓内运行依赖和种子目录展开，
// 包含启动检查、路径判断、事后核对；不从 high 反推入口，漏项才会被发现。
function isolationChain(readSource = read, files = tracked('.')) {
  const candidates=files.filter(path=>exists(path) && statSync(new URL(path,ROOT)).isFile() &&
    (path.startsWith('bin/') || /^[^/]+-review-home\//.test(path)));
  const pending=candidates.filter(path=>/^bin\/sub[^/]+$/.test(path));
  assert.ok(pending.length>0,'仓库要有真实评审腿入口');
  const visited=new Set();
  for (const file of pending) {
    if (visited.has(file)) continue;
    visited.add(file);
    const source=readSource(file).replace(/^\s*#.*$/gm,'');
    for (const path of candidates) {
      const leaf=path.slice(path.lastIndexOf('/')+1);
      const escaped=leaf.replace(/[.*+?^${}()|[\]\\]/g,'\\$&');
      const directory=path.split('/')[0];
      if (new RegExp('(?:\\$[^\\s"\'`]*|\\$\\([^\\n]*\\))/'+escaped+'(?=[\\s"\'`)};]|$)').test(source) ||
          new RegExp('/\\s*["\']'+escaped+'["\']').test(source) ||
          new RegExp('(?:with_name|joinpath)\\(\\s*["\']'+escaped+'["\']').test(source) ||
          new RegExp('(?:\\.\\.?|bin)/'+escaped+'["\']').test(source) ||
          sameDirectoryImports(file, source).includes(path) ||
          (directory!=='bin' && source.includes('../'+directory))) {
        if (!visited.has(path)) pending.push(path);
      }
    }
  }
  return [...visited].sort();
}
function missingIsolation(current) {
  return isolationChain().filter(path=>!matchAny(current.high,path));
}
test('整条隔离保障链由评审入口及仓内运行依赖推出并纳入 high', t => {
  const required=isolationChain();
  t.diagnostic('隔离保障链:'+required.join('、'));
  for (const file of ['bin/ro-repo-exec','bin/_reader_tools.py','bin/_paths.py',
                      'bin/_kimi_preflight.py','bin/_review-workspace.sh','kimi-review-home/hooks/guard.mjs']) {
    assert.ok(required.includes(file),'量具必须发现 '+file);
  }
  assert.deepEqual(missingIsolation(policy()),[]);
});
test('隔离保障链任意一个依赖漏出 high 都使覆盖检查变红', () => {
  for (const file of isolationChain()) {
    const current=policy(); current.high=current.high.filter(pattern=>!matchAny([pattern],file));
    assert.ok(missingIsolation(current).includes(file),file);
  }
});
test('新加入的间接运行依赖自动进入隔离保障链，不修改名单', () => {
  const unrelated='bin/privacy-check';
  const readSource=file=>read(file)+(file==='bin/_reader_tools.py'?`\n"$BIN/${unrelated.slice(4)}"\n`:'');
  assert.ok(isolationChain(readSource).includes(unrelated));
});

test('隔离依赖推导支持相对模块、Path 辅助和并列导入，不把诊断文案当调用', () => {
  const plain=source=>isolationChain(file=>file==='bin/subagent'?source:read(file));
  for (const source of ['import "./_review_dispatch.mjs";', 'Path(__file__).with_name("_review_dispatch.mjs")']) {
    assert.ok(plain(source).includes('bin/_review_dispatch.mjs'),source);
  }
  assert.ok(plain('import os, _leg_session').includes('bin/_leg_session.py'));
  assert.equal(plain('echo "review/explore needs a worktree"').includes('bin/explore'),false);
});

// Dispatch policy authorizes work from repository events, just as release tooling authorizes writes.
function dispatchDependencies(readSource = read, isFile = undefined) {
  return ['bin/label-dispatch', ...binCalledByFramework(['bin/label-dispatch'], readSource, isFile)];
}
function missingDispatchProtection(current = policy(), readSource = read, isFile = undefined) {
  return dispatchDependencies(readSource, isFile)
    .filter(path => !matchAny(current.high, path) && !matchAny(current.judging_surface, path));
}

test("新增 Python 导入模块没有保护时覆盖检查变红", () => {
  const fresh = 'bin/_fresh_admission_guard.py';
  for (const statement of ['import _fresh_admission_guard',
      'import os, _fresh_admission_guard as guard',
      'from _fresh_admission_guard import check',
      'from ._fresh_admission_guard import check']) {
    const readSource = file => file === 'bin/_label_dispatch.py' ? read(file) + '\n' + statement :
        file === fresh ? '' : read(file);
    const isFile = path => path === fresh || (exists(path) && statSync(new URL(path, ROOT)).isFile());
    const paths = dispatchDependencies(readSource, isFile);
    assert.ok(paths.includes(fresh), statement);
    const current = policy();
    const missing = missingDispatchProtection(current, readSource, isFile);
    assert.ok(missing.includes(fresh), '未登记的新依赖必须使保护检查失败');
  }
});

test("决定谁能指挥执行方的派活入口和实现纳入保护", () => {
  const current = policy();
  const paths = dispatchDependencies();
  assert.ok(paths.some(path => path.endsWith(".py")), "launcher script dependency must be discovered");
  assert.deepEqual(missingDispatchProtection(current), []);
});


test("共享解释器的脚本操作数是依赖，业务文案不是", () => {
  assert.deepEqual(sameDirectoryCalls("bin/entry", 'exec "$BIN_DIR/_python" "$BIN_DIR/renamed.py" "$@"'),
                   ["bin/_python", "bin/renamed.py"]);
  assert.deepEqual(sameDirectoryCalls("bin/entry", 'echo "diagnostic text"'), []);
});

test('合并授权独立任务没有并发队列；重算等待保存完成，仍全量串行',()=>{
 const text=read('templates/aiwork-gate.yml');
 assert.doesNotMatch(text.split(/^jobs:/m)[0],/^concurrency:/m);
 const binding=text.split(/^  binding:/m)[1]?.split(/^  gate:/m)[0];
 assert.ok(binding,'必须有独立保存任务');
 assert.doesNotMatch(binding,/concurrency:/);
 assert.match(binding,/AIWORK_GATE_PHASE: binding/);
 const gate=text.split(/^  gate:/m)[1];
 assert.match(gate,/needs: binding/);assert.match(gate,/if:.*always\(\)/);
 assert.match(gate,/concurrency:/);assert.match(gate,/AIWORK_GATE_PHASE: recompute/);
});

test('保存与重算共用一个步骤定义，检出和令牌接线不会单边漂移',()=>{
 const text=read('templates/aiwork-gate.yml');
 const binding=text.split(/^  binding:/m)[1]?.split(/^  gate:/m)[0];
 const anchor=binding?.match(/^    steps: &([\w-]+)$/m)?.[1];
 assert.ok(anchor,'共享步骤需要唯一锚点');
 assert.match(text.split(/^  gate:/m)[1],new RegExp(`^    steps: \\*${anchor}$`,'m'));
});


test("builder registry decisions match Python directly, including short boundary values", async () => {
  const { builderFamilies } = await import('../gate/builders.mjs');
  const cases = JSON.parse(read('tests/fixtures/builder-registry.json'));
  const python = execFileSync('python3', ['-c', `
import json,sys
sys.path.insert(0, 'bin')
from _aiwork_config import builder_families, ConfigError
results=[]
for policy in json.load(sys.stdin):
    try:
        results.append(dict(ok=True, value=builder_families(policy)))
    except ConfigError:
        results.append(dict(ok=False))
print(json.dumps(results))
`], {cwd:ROOT, input:JSON.stringify(cases.map(c => c.policy)), encoding:'utf8'});
  const expected = JSON.parse(python);
  for (const [i,c] of cases.entries()) {
    let actual;
    try { actual = {ok:true, value:builderFamilies(c.policy)}; }
    catch { actual = {ok:false}; }
    assert.deepEqual(actual, expected[i], c.name + ': JavaScript/Python disagree');
    assert.deepEqual(actual, c.families ? {ok:true,value:c.families} : {ok:false}, c.name);
  }
});

test("one added registry entry is recognized by the existing author rule", () => {
  const p = policy();
  p.builders['fixture-builder[bot]'] = {family:'fixture', role:'build-fixture'};
  validatePolicy(p);
  assert.deepEqual(authorOf({covers_head:true, actors:['fixture-builder[bot]']}, p),
    {known:true, family:'fixture', actors:['fixture-builder[bot]']});
});


test("legacy builder author results retain opaque string values", () => {
  const p = policy();
  p.builders = {'Display_Name':'FAMILY.V1', 'display_name':'MixedCase'};
  validatePolicy(p);
  for (const [login,family] of Object.entries(p.builders)) {
    assert.deepEqual(authorOf({covers_head:true,actors:[login]},p), {known:true,family,actors:[login]});
  }
});


test("editing the one format definition reaches both runtime readers", async t => {
  const directory = mkdtempSync(join(tmpdir(), 'builder-schema-'));
  t.after(() => rmSync(directory, {recursive:true,force:true}));
  for (const folder of ['bin', 'gate', '.aiwork']) mkdirSync(join(directory, folder));
  for (const file of ['bin/_aiwork_config.py', 'gate/builders.mjs']) copyFileSync(new URL(file, ROOT), join(directory, file));
  const schema = JSON.parse(read('.aiwork/builder-schema.json'));
  const role = schema.additionalProperties.properties.role;
  const original = role.pattern;
  role.pattern = role.pattern.replace('*', '+');
  assert.notEqual(role.pattern, original, 'mutation must change the actual shared definition');
  writeFileSync(join(directory, '.aiwork/builder-schema.json'), JSON.stringify(schema));
  const {builderFamilies} = await import(pathToFileURL(join(directory, 'gate/builders.mjs')));
  const sample = JSON.parse(read('tests/fixtures/builder-registry.json')).find(c => c.name === 'short structured boundaries').policy;
  assert.throws(() => builderFamilies(sample), /builders/);
  const python = execFileSync('python3', ['-c', `
import json,sys
sys.path.insert(0, 'bin')
from _aiwork_config import builder_families, ConfigError
try:
    builder_families(json.load(sys.stdin))
except ConfigError:
    print('rejected')
else:
    print('accepted')
`], {cwd:directory,input:JSON.stringify(sample),encoding:'utf8'});
  assert.equal(python.trim(), 'rejected');
});

test('发布入口直接导入的仓内模块全部受判卷面和high保护', () => {
  const imports = [...new Set(sameDirectoryImports('bin/review-pr', read('bin/review-pr')))]
    .filter(exists);
  assert.ok(imports.length > 0);
  const current = policy();
  for (const path of imports) {
    assert.ok(matchAny(current.judging_surface, path), `发布入口依赖未受判卷面保护: ${path}`);
    assert.ok(matchAny(current.high, path), `发布入口依赖未受high保护: ${path}`);
  }
});

test("文档：执行方分支前缀读取 builders family，发布机设置有定义与验收入口", () => {
  const workflow = read("workflow/CLAUDE.md").split("## 机器人推送与开 PR\n")[1];
  assert.match(workflow, /约定分支名以本家家族名加 `\/` 开头/);
  assert.match(workflow, /gate\/README\.md#执行方登记/);
  assert.match(workflow, /结构化.*旧.*格式/);
  assert.match(workflow, /不符合.*发布方拒绝/);
  const settings = read("docs/machine-settings.md");
  const publisher = settings.split("## 发布机\n")[1]?.split("\n## ")[0];
  assert.ok(publisher, "设置清单必须登记发布机");
  for (const item of ["发布方程序检出", "发布配置与路由", "App 角色与钥匙", "受限 SSH 通道", "执行方客户端设置"]) {
    const row = publisher.split("\n").find((line) => line.startsWith("|") && line.includes(item));
    assert.ok(row, item);
    assert.match(row, /guarded-push\.md#部署边界与更新/);
    assert.match(row, /guarded-push\.md#真单验收/);
  }

  assert.match(publisher.split("\n").find((line) => line.includes("App 角色与钥匙")), /业主决定.*本机操作员/);
});

test("文档：私人词表登记同时覆盖本机与发布方，定义指回隐私检查", () => {
  const terms = read("docs/machine-settings.md").split("\n").find((line) => line.startsWith("| 私人词表"));
  assert.match(terms, /各机器本机设置目录/);
  assert.match(terms, /发布方.*设置目录/);
  assert.match(terms, /README\.md#tests-run-for-tooling-changes/);
  assert.match(terms, /本机操作员/);
  assert.match(terms, /guarded-push\.md#真单验收/);
});

test("文档：受控推送设置只在发布机一处登记，保留两端限制与状态目录", () => {
  const settings = read("docs/machine-settings.md");
  const sections = settings.split(/^## /m).slice(1);
  const registrations = sections.flatMap((section) => section.split("\n")
    .filter((line) => line.startsWith("|") && line.includes("guarded-push.md#协议与本机设置"))
    .map((line) => ({ section: section.split("\n")[0], line })));
  assert.ok(registrations.length > 0);
  for (const { section, line } of registrations) {
    assert.equal(section, "发布机", `同组设置不应在另一节重复登记：${line}`);
  }
  const rows = settings.split("\n").filter((line) => line.startsWith("|"));
  for (const group of [/发布配置与路由|独立发布路由/, /受限 SSH 通道|执行方客户端设置|受控推送传输/]) {
    assert.equal(rows.filter((line) => group.test(line)).length, 1, `同组设置只能登记一次：${group}`);
  }
  const publisher = settings.split("## 发布机\n")[1].split("\n## ")[0];
  for (const item of ["分支范围", "检查设置", "状态目录", "发布方请求限制", "客户端请求限制"]) {
    assert.ok(publisher.includes(item), `不得丢失既有设置：${item}`);
  }
});

test("文档：看门人只在宿主查发布机实例运行状态，不读取发布机记录", () => {
  const monitor = read("docs/mac-host.md").split("## 看门人部署核对\n")[1].split("\n## ")[0];
  const row = read("docs/machine-settings.md").split("\n").find((line) => line.startsWith("| 发布机"));
  for (const text of [monitor, row]) {
    assert.match(text, /宿主/);
    assert.match(text, /实例.*运行/);
    assert.doesNotMatch(text, /history\.jsonl|state_dir|最近一次|系统原因|发布程序.*健康/);
  }
  assert.match(monitor, /不进发布机.*不读.*记录/);
  assert.match(monitor, /issues\/285#issuecomment-7551435277/);
});

test("文档：CLI 内存下限不套发布机", () => {
  const roles = read("docs/linux-vm.md").split("## 角色部署与评审派发\n")[1].split("\n### ")[0];
  assert.match(roles, /跑 CLI 的执行方和评审方/);
  assert.match(roles, /发布机不跑 CLI.*不适用/);
  assert.match(roles, /issues\/285#issuecomment-7551111852/);
});
