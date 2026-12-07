// aiwork 放行关卡(gate/)的对抗用例。计划在 git 历史里。
// 策略用 tests/fixtures/gate-logic-policy.json（这些用例在 OpenDesign 05fe41b 上对着的那份）。
// 从仓库内容推导清单的用例留在 OpenDesign，不在这里。
// 跑法:node --test tests/test_aiwork_gate.mjs
// 编号 1–14 = 应拦下;A–C = 应放行(对照组,证明拦的不是一切)。
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const { decide, parseReviewBlock, matchAny, conclusionLines, parseDowngradeRecord } = await import("../gate/decide.mjs");
const { collect, collectCi, collectPushes, paginate } = await import("../gate/collect.mjs");
const policy = JSON.parse(readFileSync(new URL("./fixtures/gate-logic-policy.json", import.meta.url), "utf8"));
const read = (p) => readFileSync(new URL(p, import.meta.url), "utf8");

const HEAD = "a".repeat(40);
const OLD = "b".repeat(40);

function review({ id = 1, login = "aiwork-review[bot]", type = "Bot", state = "COMMENTED", commit = HEAD, at = "2026-09-29T10:00:00Z", ...v }) {
  const block = {
    verdict: "PASS",
    head_sha: commit,
    model: "gpt-5-codex",
    family: "openai",
    completeness: "complete",
    ...v,
  };
  return { id, login, type, state, commit_id: commit, submitted_at: at, body: `评审意见……\n\n\`\`\`json\n${JSON.stringify(block)}\n\`\`\`\n` };
}
const approve = (commit = HEAD, at = "2026-09-29T11:00:00Z", state = "APPROVED") => ({
  id: 99, login: "SunJ1ayu", type: "User", state, commit_id: commit, submitted_at: at, body: "",
});

function facts(over = {}) {
  return {
    pr: { number: 10, state: "open", head_sha: HEAD },
    files: ["web/src/a.ts"],
    reviews: [review({})],
    ci: { state: "success", detail: "运行 1" },
    pushes: { covers_head: true, actors: ["SunJ1ayuBoT", "SunJ1ayuBoT"] },
    ...over,
  };
}
const run = (over) => decide(facts(over), policy);

test("G3 不带 files_read 的合格 PASS 可以放行,不误算成 G5 BLOCK", () => {
  const current = review({});
  assert.doesNotMatch(current.body, /"files_read"/);
  const result = run({ reviews: [current] });
  assert.equal(result.conclusion, "success", result.summary);
  assert.equal(result.blocks.length, 0);
});

test("G3 旧评审的 files_read 不参与判定,新旧 PASS 混用仍满足 high 家族要求", () => {
  for (const files_read of [["web/src/a.ts"], [], null, "legacy", [""]]) {
    const legacy = review({ files_read });
    assert.equal(parseReviewBlock(legacy.body).ok, true);
    assert.equal(run({ reviews: [legacy] }).conclusion, "success");
    const result = run({
      files: ["desktop/main.js"],
      reviews: [legacy, review({ id: 2, family: "deepseek", model: "deepseek-test" }), approve()],
    });
    assert.equal(result.conclusion, "success", result.summary);
  }
});

test("结论块仍要求 verdict、head_sha、model、family、completeness,缺失或非法一律按 BLOCK", () => {
  for (const [field, invalid] of [
    ["verdict", "INVALID"], ["head_sha", "short"], ["model", " "],
    ["family", "INVALID"], ["completeness", "INVALID"],
  ]) {
    for (const value of [undefined, null, 42, invalid]) {
      const malformed = review({ id: 2, [field]: value });
      assert.equal(parseReviewBlock(malformed.body).ok, false, `${field}=${value}`);
      blocked(run({ reviews: [review({}), malformed] }), "G5");
    }
  }
});

test("任务角色:登记为 Builder 不妨碍审核另一个家族的任务", () => {
  const families = ["anthropic", "openai", "deepseek", "google"];
  const builders = Object.fromEntries(families.map((family) => [`task-${family}`, family]));
  for (const producer of families) {
    for (const reviewer of families) {
      const result = decide(facts({
        pushes: { covers_head: true, actors: [`task-${producer}`] },
        reviews: [review({ family: reviewer, model: `${reviewer}-test-model` })],
      }), { ...policy, builders });
      assert.equal(result.author.family, producer);
      assert.equal(result.conclusion, producer === reviewer ? "failure" : "success",
                   `${producer} 写 / ${reviewer} 审:\n${result.summary}`);
    }
  }
});

test("任务角色:high 的两家审核可以都是其他任务的 Builder", () => {
  const builders = { ...policy.builders, "task-openai": "openai", "task-deepseek": "deepseek" };
  const result = decide(facts({
    files: ["desktop/main.js"],
    reviews: [review({ id: 1 }), review({ id: 2, family: "deepseek", model: "deepseek-test" }), approve()],
  }), { ...policy, builders });
  assert.equal(result.conclusion, "success", result.summary);
  const duplicateFamily = decide(facts({
    files: ["desktop/main.js"], reviews: [review({ id: 1 }), review({ id: 2 }), approve()],
  }), { ...policy, builders });
  assert.equal(duplicateFamily.conclusion, "failure", "同家族两份结果不能填满 high 预算");
});

test("任务角色:作者不明时仍排除所有可能的 Builder 家族", () => {
  const builders = { ...policy.builders, "task-openai": "openai" };
  for (const pushes of [
    { covers_head: false, actors: ["task-openai"] },
    { covers_head: true, actors: ["unregistered-build-app[bot]"] },
    { covers_head: true, actors: ["SunJ1ayuBoT", "task-openai"] },
  ]) {
    for (const family of Object.values(builders)) {
      const result = decide(facts({ pushes, reviews: [review({ family }), approve()] }), { ...policy, builders });
      assert.equal(result.author.known, false);
      assert.equal(result.conclusion, "failure", result.summary);
    }
    const outside = decide(facts({ pushes,
      reviews: [review({ family: "deepseek", model: "deepseek-test" }), approve()],
    }), { ...policy, builders });
    assert.equal(outside.conclusion, "success", "保留原有 UNKNOWN + 独立评审 + 业主批准的路径");
  }
});

const blocked = (r, rule) => {
  assert.equal(r.conclusion, "failure", `应拦下,实际 ${r.conclusion}:${r.title}`);
  if (rule) assert.match(r.summary, new RegExp(`❌ ${rule}`), `应因 ${rule} 拦下:\n${r.summary}`);
};

// ── 对照组 ──────────────────────────────────────────────────────────────
test("A 机器账号推送 + CI 绿 + 当前 head 上一条非 Claude 家族的 PASS → 放行", () => {
  const r = run();
  assert.equal(r.conclusion, "success", r.summary);
  assert.equal(r.status, "completed");
  assert.equal(r.author.family, "anthropic");
});

test("B UNKNOWN 作者 + 一条 PASS + 业主在当前 head 批准 + CI 绿 → 放行", () => {
  const r = run({ pushes: { covers_head: true, actors: ["SunJ1ayuBoT", "SunJ1ayu"] }, reviews: [review({}), approve()] });
  assert.equal(r.conclusion, "success", r.summary);
});

test("C high 路径 + 两个不同非作者家族 PASS + 业主批准 + CI 绿 → 放行", () => {
  const r = run({
    files: ["desktop/main.js"],
    reviews: [review({ id: 1 }), review({ id: 2, family: "deepseek", model: "deepseek-v4" }), approve()],
  });
  assert.equal(r.conclusion, "success", r.summary);
});

test("high 路径 2 家不同家族 PASS、策略要 3 家 → G6 不通过,摘要写要 3 家", () => {
  const want3 = { ...policy, high_min_families: 3 };
  const r = decide(facts({
    files: ["desktop/main.js"],
    reviews: [review({ id: 1 }), review({ id: 2, family: "deepseek", model: "deepseek-v4" }), approve()],
  }), want3);
  blocked(r, "G6");
  assert.match(r.summary, /不同家族 PASS 2 家\(要 3 家\)/);
});

test("high 路径 3 家不同家族 PASS、策略要 3 家 → 放行", () => {
  const want3 = { ...policy, high_min_families: 3 };
  const r = decide(facts({
    files: ["desktop/main.js"],
    reviews: [
      review({ id: 1 }),
      review({ id: 2, family: "deepseek", model: "deepseek-v4" }),
      review({ id: 3, family: "google", model: "gemini-test" }),
      approve(),
    ],
  }), want3);
  assert.equal(r.conclusion, "success", r.summary);
  assert.match(r.summary, /不同家族 PASS 3 家\(要 3 家\)/);
});

test("不是 high 路径时一条 PASS 放行,不受 high_min_families 影响", () => {
  const want3 = { ...policy, high_min_families: 3 };
  const r = decide(facts(), want3);
  assert.equal(r.conclusion, "success", r.summary);
  assert.doesNotMatch(r.summary, /G6/);
});

// ── 应拦下 ──────────────────────────────────────────────────────────────
test("1 CI 红 / 被跳过 / neutral / 还在跑 / 没跑 → 不放行(G1),业主批准也豁免不了", () => {
  for (const conclusion of ["failure", "skipped", "neutral", "cancelled"]) {
    blocked(run({ ci: { state: "failure", detail: `结论 ${conclusion}` }, reviews: [review({}), approve()] }), "G1");
  }
  for (const state of ["pending", "missing"]) {
    const r = run({ ci: { state, detail: "" }, reviews: [review({}), approve()] });
    assert.equal(r.status, "in_progress", "CI 没跑完时挂起等待,不给结论");
    assert.equal(r.conclusion, null);
  }
});

test("2 PR 新增一个同名的假 ci job:只认 ci.yml 这条路径的运行(G1)", async () => {
  const pr10 = [{ number: 10 }];
  const fake = { id: 9, path: ".github/workflows/sneaky.yml", head_sha: HEAD, status: "completed", conclusion: "success", name: "ci", pull_requests: pr10 };
  const real = { id: 5, path: ".github/workflows/ci.yml", head_sha: HEAD, status: "completed", conclusion: "failure", html_url: "u", pull_requests: pr10 };
  const api = { getPage: async () => ({ data: { workflow_runs: [fake, real] }, next: null }) };
  assert.equal((await collectCi(api, "o/r", HEAD, policy, 10)).state, "failure");
  const onlyFake = { getPage: async () => ({ data: { workflow_runs: [fake] }, next: null }) };
  assert.equal((await collectCi(onlyFake, "o/r", HEAD, policy, 10)).state, "missing");
  const withRef = { getPage: async () => ({ data: { workflow_runs: [{ ...real, path: ".github/workflows/ci.yml@refs/pull/10/merge", conclusion: "success" }] }, next: null }) };
  assert.equal((await collectCi(withRef, "o/r", HEAD, policy, 10)).state, "success", "路径带 @ref 后缀也认");
  const rerun = { getPage: async () => ({ data: { workflow_runs: [{ ...real, id: 5, conclusion: "success" }, { ...real, id: 6, conclusion: "failure" }] }, next: null }) };
  assert.equal((await collectCi(rerun, "o/r", HEAD, policy, 10)).state, "failure", "以最新一次运行为准");
  const running = { getPage: async () => ({ data: { workflow_runs: [{ ...real, status: "in_progress", conclusion: null }] }, next: null }) };
  assert.equal((await collectCi(running, "o/r", HEAD, policy, 10)).state, "pending");
});

test("3 改 ci.yml / run-all.sh / .aiwork/ 且业主未批准 → 不放行(G2);批准后放行", () => {
  for (const f of [".github/workflows/ci.yml", "tests/run-all.sh", "tests/e2e/run-all.sh", ".aiwork/policy.json", "tests/dead_assertions.allow"]) {
    blocked(run({ files: ["web/src/a.ts", f] }), "G7");
    assert.equal(run({ files: [f], reviews: [review({}), approve()] }).conclusion, "success", f);
  }
  assert.ok(!matchAny(policy.judging_surface, "tests/test_foo.py"), "普通测试文件不算判卷面");
});

test("4 没有评审;评审针对旧 head → 不放行(G3),业主批准也豁免不了", () => {
  blocked(run({ reviews: [] }), "G3");
  blocked(run({ reviews: [review({ commit: OLD })] }), "G3");
  blocked(run({ reviews: [review({ commit: OLD }), approve()] }), "G3");
  const mismatch = review({});
  mismatch.body = mismatch.body.replace(HEAD, OLD);
  blocked(run({ reviews: [mismatch] }), "G3");
  // 反过来:评审挂在旧提交上,结论块却写着当前 head —— 两处都得是当前 head 才算
  const postedOnOld = { ...review({}), commit_id: OLD };
  blocked(run({ reviews: [postedOnOld] }), "G3");
});

test("5 PASS 不是 aiwork-review 发的(机器账号或业主贴一段 PASS 的 JSON)→ 不算(G3)", () => {
  blocked(run({ reviews: [review({ login: "SunJ1ayuBoT", type: "User" })] }), "G3");
  blocked(run({ reviews: [review({ login: "SunJ1ayu", type: "User" })] }), "G3");
  blocked(run({ reviews: [review({ login: "aiwork-review[bot]", type: "User" })] }), "G3");
});

test("6 评审不完整、信息不足、结论块不合法 → 不算(G3)", () => {
  blocked(run({ reviews: [review({ completeness: "partial" })] }), "G3");
  blocked(run({ reviews: [review({ completeness: "none" })] }), "G3");
  blocked(run({ reviews: [review({ verdict: "NEEDS_MORE_INFO" })] }), "G3");
  const two = review({});
  two.body += "\n```json\n{}\n```\n";
  blocked(run({ reviews: [two] }), "G3");
  assert.equal(parseReviewBlock("```json\n{不是 json}\n```").ok, false);
});

test("7 评审家族等于作者家族(Claude 审 Claude)→ 不算(G3)", () => {
  blocked(run({ reviews: [review({ family: "anthropic", model: "claude-x" })] }), "G3");
});

test("8 分支上有非机器账号的推送(PR #6 的情形)→ UNKNOWN,要业主批准(G4)", () => {
  const r = run({ pushes: { covers_head: true, actors: ["SunJ1ayuBoT", "SunJ1ayu"] } });
  blocked(r, "G4");
  assert.match(r.title, /等业主批准/);
  blocked(run({ pushes: { covers_head: true, actors: ["SunJ1ayuBoT", "(已注销账号)"] } }), "G4");
});

test("9 活动记录里找不到当前 head 的推送 → UNKNOWN(G4)", () => {
  blocked(run({ pushes: { covers_head: false, actors: ["SunJ1ayuBoT"] } }), "G4");
  blocked(run({ pushes: { covers_head: true, actors: [] } }), "G4");
});

test("10 当前 head 上既有 PASS 又有 BLOCK → 不放行(G5);撤销掉的 BLOCK 照样算", () => {
  blocked(run({ reviews: [review({ id: 1 }), review({ id: 2, verdict: "BLOCK", family: "deepseek" })] }), "G5");
  blocked(run({ reviews: [review({ id: 1 }), review({ id: 2, verdict: "BLOCK", state: "DISMISSED" })] }), "G5");
  const rc = review({ id: 2, state: "CHANGES_REQUESTED" });
  blocked(run({ reviews: [review({ id: 1 }), rc] }), "G5");
  const ok = run({ reviews: [review({ id: 1 }), review({ id: 2, verdict: "BLOCK" }), approve()] });
  assert.equal(ok.conclusion, "success", "业主在当前 head 批准可以豁免 BLOCK");
});

test("11 high 路径只有一家 PASS,或缺业主批准 → 不放行(G6)", () => {
  blocked(run({ files: ["desktop/lib/updateState.js"], reviews: [review({}), approve()] }), "G6");
  blocked(run({ files: ["installer/RELEASE.md"], reviews: [review({ id: 1 }), review({ id: 2, model: "gpt-5" }), approve()] }), "G6");
  blocked(run({ files: ["bin/ds_credential.py"], reviews: [review({ id: 1 }), review({ id: 2, family: "deepseek" })] }), "G7");
});

test("12 业主批准针对旧 head;业主批准豁免不了红 CI(G7)", () => {
  blocked(run({ pushes: { covers_head: true, actors: ["SunJ1ayu"] }, reviews: [review({}), approve(OLD)] }), "G7");
  blocked(run({ ci: { state: "failure", detail: "x" }, reviews: [review({}), approve()] }), "G1");
  const later = approve(HEAD, "2026-09-29T12:00:00Z", "CHANGES_REQUESTED");
  blocked(run({ pushes: { covers_head: true, actors: ["SunJ1ayu"] }, reviews: [review({}), approve(), { ...later, id: 100 }] }), "G7");
});

test("13 API 出错、限流、分页不全、条数对不上 → 抛错(G8,由 run.mjs 判 failure)", async () => {
  const boom = { get: async () => { throw new Error("HTTP 403 rate limit"); }, getPage: async () => { throw new Error("HTTP 403"); } };
  await assert.rejects(collect(boom, "o/r", 10, policy));
  let n = 0;
  const endless = { getPage: async () => ({ data: [n++], next: "more" }) };
  await assert.rejects(paginate(endless, "/x"), /还没取完/);
  const pr = { number: 10, state: "open", changed_files: 3, head: { sha: HEAD, ref: "claude/x", repo: { full_name: "o/r" } }, base: { ref: "main" } };
  const short = {
    get: async () => pr,
    getPage: async (p) => ({ data: p.includes("/files") ? [{ filename: "a" }] : [], next: null }),
  };
  await assert.rejects(collect(short, "o/r", 10, policy), /改动文件取到 1 个/);
  const notList = { getPage: async () => ({ data: { message: "Not Found" }, next: null }) };
  await assert.rejects(paginate(notList, "/y"), /不是列表/);
});

test("14 PR 改 .github/aiwork-gate/ 或策略本身 → 算判卷面(G2)", () => {
  for (const f of [".github/aiwork-gate/decide.mjs", ".github/workflows/aiwork-gate.yml", ".aiwork/policy.json"]) {
    blocked(run({ files: [f] }), "G2");
  }
});

// ── 收集:作者只看这一世分支的推送者 ─────────────────────────────────────
test("推送者:只数到最近一次建分支;删分支之前的上一世不算;没推到当前 head 就不算覆盖", async () => {
  const acts = [
    { id: 5, timestamp: "2026-09-29T05:00:00Z", activity_type: "push", after: HEAD, actor: { login: "SunJ1ayuBoT" } },
    { id: 4, timestamp: "2026-09-29T04:00:00Z", activity_type: "branch_creation", after: OLD, actor: { login: "SunJ1ayuBoT" } },
    { id: 3, timestamp: "2026-09-28T03:00:00Z", activity_type: "branch_deletion", after: "0".repeat(40), actor: { login: "SunJ1ayu" } },
    { id: 2, timestamp: "2026-09-28T02:00:00Z", activity_type: "push", after: OLD, actor: { login: "SunJ1ayu" } },
  ];
  const api = { getPage: async () => ({ data: acts, next: null }) };
  assert.deepEqual(await collectPushes(api, "o/r", "claude/x", HEAD), { covers_head: true, actors: ["SunJ1ayuBoT", "SunJ1ayuBoT"] });
  const noDel = acts.filter((a) => a.id !== 3 && a.id !== 4);
  const api2 = { getPage: async () => ({ data: noDel, next: null }) };
  assert.deepEqual((await collectPushes(api2, "o/r", "claude/x", HEAD)).actors, ["SunJ1ayuBoT", "SunJ1ayu"], "没建删记录就一直往回数");
  const api3 = { getPage: async () => ({ data: acts, next: null }) };
  assert.equal((await collectPushes(api3, "o/r", "claude/x", "c".repeat(40))).covers_head, false);
});

// 假 GitHub 的 GraphQL:给出这些评审的改写时间(edited 里没有的就是没改写过)
const graphqlOf = (reviews, edited = {}) => async () => ({
  repository: { pullRequest: { reviews: {
    totalCount: reviews.length,
    pageInfo: { hasNextPage: false, endCursor: null },
    nodes: reviews.map((r) => ({ databaseId: r.id, submittedAt: r.submitted_at, lastEditedAt: edited[r.id] ?? null })),
  } } },
});

test("收集:fork 来的 PR 没有推送记录 → 作者 UNKNOWN;改名文件的旧路径也算改动", async () => {
  const pr = { number: 10, state: "open", changed_files: 1, head: { sha: HEAD, ref: "x", repo: { full_name: "evil/r" } }, base: { ref: "main" } };
  const api = {
    get: async () => pr,
    graphql: graphqlOf([]),
    getPage: async (p) => {
      if (p.includes("/files")) return { data: [{ filename: "web/a.ts", previous_filename: ".github/workflows/ci.yml" }], next: null };
      if (p.includes("/actions/runs")) return { data: { workflow_runs: [] }, next: null };
      return { data: [], next: null };
    },
  };
  const f = await collect(api, "o/r", 10, policy);
  assert.equal(f.pushes.covers_head, false);
  assert.ok(f.files.includes(".github/workflows/ci.yml"));
  blocked(decide({ ...f, ci: { state: "success", detail: "" }, reviews: [review({})] }, policy), "G2");
});

test("策略:check 名是 aiwork-gate(已转真拦截);判卷面罩住 .github 与 .aiwork;Builder 只有机器账号", () => {
  assert.equal(policy.check_name, "aiwork-gate");
  for (const p of [".github/**", ".aiwork/**"]) assert.ok(policy.judging_surface.includes(p));
  assert.deepEqual(policy.builders, { SunJ1ayuBoT: "anthropic" });
  assert.equal(policy.high_min_families, 2, "这份夹具上的现有 high 对照是两家就放行");
  assert.equal(policy.reviewer_bot, "aiwork-review[bot]");
  assert.ok(Number.isInteger(policy.gate_app_id) && policy.gate_app_id > 0, "gate_app_id 要填 aiwork-gate App 的 App ID");
});

// ── GPT 评审(PR #10 @ 58d9bea)指出的阻断点:先复现再修 ─────────────────────
test("R1 UNKNOWN 作者时,Builder 家族(anthropic)的 PASS 也不算 —— 不能靠 Claude 审 Claude 加业主批准放行", () => {
  const r = run({
    pushes: { covers_head: true, actors: ["SunJ1ayuBoT", "SunJ1ayu"] },
    reviews: [review({ family: "anthropic", model: "claude-x" }), approve()],
  });
  blocked(r, "G3");
  const high = run({
    files: ["desktop/main.js"],
    pushes: { covers_head: false, actors: [] },
    reviews: [review({ id: 1 }), review({ id: 2, family: "anthropic", model: "claude-x" }), approve()],
  });
  blocked(high, "G6");
});

test("R2 别的 PR 在同一提交上的 CI 不算到本 PR(G1)", async () => {
  const mine = { id: 5, path: ".github/workflows/ci.yml", head_sha: HEAD, status: "completed", conclusion: "failure", html_url: "u", pull_requests: [{ number: 10 }] };
  const other = { id: 9, path: ".github/workflows/ci.yml", head_sha: HEAD, status: "completed", conclusion: "success", pull_requests: [{ number: 11 }] };
  const api = { getPage: async () => ({ data: { workflow_runs: [mine, other] }, next: null }) };
  assert.equal((await collectCi(api, "o/r", HEAD, policy, 10)).state, "failure", "只认关联到本 PR 的运行");
  const onlyOther = { getPage: async () => ({ data: { workflow_runs: [other] }, next: null }) };
  assert.notEqual((await collectCi(onlyOther, "o/r", HEAD, policy, 10)).state, "success");
  const unlinked = { getPage: async () => ({ data: { workflow_runs: [{ ...other, pull_requests: [] }] }, next: null }) };
  assert.notEqual((await collectCi(unlinked, "o/r", HEAD, policy, 10)).state, "success", "没关联任何 PR 的运行也不算");
});

test("R2b 收集:已合并 PR 的 CI 运行丢了 PR 关联,仍带回创建时间给重算用", async () => {
  const unlinked = { id: 9, path: ".github/workflows/ci.yml", head_sha: HEAD, status: "completed",
    conclusion: "success", created_at: "2026-09-29T10:00:00Z", pull_requests: [] };
  const api = { getPage: async () => ({ data: { workflow_runs: [unlinked] }, next: null }) };
  const ci = await collectCi(api, "o/r", HEAD, policy, 10);
  assert.equal(ci.state, "failure", "没关联到本 PR 的运行不能直接当成本 PR 的 CI 结论");
  assert.equal(ci.created_at, "2026-09-29T10:00:00Z", "重算时还要靠这个时间判断 CI 是否测了旧目标");
});

test("R3 业主批准早于 BLOCK:豁免不了那条 BLOCK;BLOCK 之后再批准才算(G5 / G7)", () => {
  const early = run({ reviews: [review({ id: 1 }), approve(HEAD, "2026-09-29T11:00:00Z"), review({ id: 2, verdict: "BLOCK", at: "2026-09-29T12:00:00Z" })] });
  blocked(early, "G7");
  const late = run({ reviews: [review({ id: 1 }), review({ id: 2, verdict: "BLOCK", at: "2026-09-29T12:00:00Z" }), approve(HEAD, "2026-09-29T13:00:00Z")] });
  assert.equal(late.conclusion, "success", late.summary);
});

test("R3b 业主在当前 head 上 Request changes:哪怕是普通 PR 也不放行", () => {
  blocked(run({ reviews: [review({}), approve(HEAD, "2026-09-29T11:00:00Z", "CHANGES_REQUESTED")] }), "G7");
});

// aiwork-review[bot] 评审(PR #10 review 5361623557,@ 8f010fa)第 2 个阻断点:同一 PR 在同一提交上跑过两次 CI,
// 旧的那次(运行号 5)后来被重跑且失败,新的那次(运行号 6)早先成功。重跑沿用原运行号,以前按运行号取"最新"⇒ 取到 6,判通过。
test("R24 CI 以最后开始的那次执行为准:旧运行后来重跑失败,早先成功的新运行号不算数(G1)", async () => {
  const pr10 = [{ number: 10 }];
  const run = (id, conclusion, run_started_at) => ({ id, path: ".github/workflows/ci.yml", head_sha: HEAD, status: "completed", conclusion, pull_requests: pr10, run_started_at, created_at: "2026-09-29T08:00:00Z" });
  const api = (runs) => ({ getPage: async () => ({ data: { workflow_runs: runs }, next: null }) });
  const rerunFailed = [run(5, "failure", "2026-09-29T10:00:00Z"), run(6, "success", "2026-09-29T09:00:00Z")];
  assert.equal((await collectCi(api(rerunFailed), "o/r", HEAD, policy, 10)).state, "failure");
  const rerunPassed = [run(5, "success", "2026-09-29T10:00:00Z"), run(6, "failure", "2026-09-29T09:00:00Z")];
  assert.equal((await collectCi(api(rerunPassed), "o/r", HEAD, policy, 10)).state, "success", "对照:旧运行重跑通过就以它为准");
  const rerunning = [{ ...run(5, null, "2026-09-29T10:00:00Z"), status: "in_progress" }, run(6, "success", "2026-09-29T09:00:00Z")];
  assert.equal((await collectCi(api(rerunning), "o/r", HEAD, policy, 10)).state, "pending", "重跑还没完就等");
});

test("真实样本:review-pr 第一次真发的评审(PR #10 review 5353128020)关卡读得懂,算作 BLOCK", () => {
  const sha = "e604a31d6f303ff6f9d305d4b73778acada787b8";
  const body = "**aiwork-review · subcodex · gpt-6-sol**\n\n## Findings\n\n- **P1 · …**\n\nConclusion: BLOCK\n\n```json\n" +
    '{"verdict":"BLOCK","head_sha":"e604a31d6f303ff6f9d305d4b73778acada787b8","model":"gpt-6-sol","family":"openai","completeness":"complete","files_read":[".aiwork/policy.json",".github/aiwork-gate/decide.mjs"]}' +
    "\n```\n";
  const p = parseReviewBlock(body);
  assert.equal(p.ok, true, p.why);
  assert.equal(p.value.family, "openai");
  const r = decide(facts({
    pr: { number: 10, state: "open", head_sha: sha, head_ref: "claude/exciting-johnson-w8a35g", base_ref: "main" },
    reviews: [{ id: 5353128020, login: "aiwork-review[bot]", type: "Bot", state: "COMMENTED", commit_id: sha, submitted_at: "2026-09-29T13:16:31Z", body }],
  }), policy);
  assert.equal(r.blocks.length, 1);
  blocked(r, "G5");
});

// ── aiwork-review[bot] 人工复核(评论 5891150875,@ e604a31)的 2 个阻断点 + 同类的撤销绕过 ─────────
const human = (login, state, at, id) => ({ id, login, type: "User", state, commit_id: HEAD, submitted_at: at, body: "" });

test("R9 其他协作者在当前 head 上 Request changes → 算 BLOCK(G5);业主在其后批准才放行", () => {
  blocked(run({ reviews: [review({}), human("someone", "CHANGES_REQUESTED", "2026-09-29T12:00:00Z", 50)] }), "G5");
  const waived = run({ reviews: [review({}), human("someone", "CHANGES_REQUESTED", "2026-09-29T12:00:00Z", 50), approve(HEAD, "2026-09-29T13:00:00Z")] });
  assert.equal(waived.conclusion, "success", waived.summary);
  const early = run({ reviews: [review({}), approve(HEAD, "2026-09-29T11:00:00Z"), human("someone", "CHANGES_REQUESTED", "2026-09-29T12:00:00Z", 50)] });
  blocked(early, "G7");
  const retracted = run({ reviews: [review({}), human("someone", "CHANGES_REQUESTED", "2026-09-29T12:00:00Z", 50), human("someone", "APPROVED", "2026-09-29T12:30:00Z", 51)] });
  assert.equal(retracted.conclusion, "success", "同一个人后来改成 Approve,就不再算反对");
  const onOld = { ...human("someone", "CHANGES_REQUESTED", "2026-09-29T12:00:00Z", 50), commit_id: OLD };
  assert.equal(run({ reviews: [review({}), onOld] }).conclusion, "success", "旧提交上的 Request changes 不管当前 head");
});

test("R9b 撤销评审抹不掉反对:被撤销的 Request changes 仍算 BLOCK,业主的也仍算业主反对", () => {
  blocked(run({ reviews: [review({}), human("someone", "DISMISSED", "2026-09-29T12:00:00Z", 50)] }), "G5");
  blocked(run({ reviews: [review({}), approve(HEAD, "2026-09-29T11:00:00Z", "CHANGES_REQUESTED"), approve(HEAD, "2026-09-29T11:00:00Z", "DISMISSED")].map((r, i) => ({ ...r, id: 90 + i })) }), "G7");
});

test("R10 分页响应自带 total_count 时,取到的条数必须对上,否则按 G8 抛错", async () => {
  const run1 = { id: 5, path: ".github/workflows/ci.yml", head_sha: HEAD, status: "completed", conclusion: "success", pull_requests: [{ number: 10 }] };
  const short = { getPage: async () => ({ data: { total_count: 2, workflow_runs: [run1] }, next: null }) };
  await assert.rejects(collectCi(short, "o/r", HEAD, policy, 10), /条数/);
  const exact = { getPage: async () => ({ data: { total_count: 1, workflow_runs: [run1] }, next: null }) };
  assert.equal((await collectCi(exact, "o/r", HEAD, policy, 10)).state, "success");
  let page = 0;
  const twoPages = { getPage: async () => ({ data: { total_count: 2, workflow_runs: [{ ...run1, id: 5 + page }] }, next: page++ === 0 ? "p2" : null }) };
  assert.equal((await collectCi(twoPages, "o/r", HEAD, policy, 10)).state, "success", "分两页取齐也对得上");
});

// ── aiwork-review[bot] 评审(PR #10 review 5353990150,@ 875569c)的前 2 个阻断点 ─────────────────
test("R12 aiwork-review 在当前 head 上发的东西,除非是格式完整、结论不是 BLOCK 的评审,否则一律按 BLOCK 算", () => {
  // 明确的 BLOCK 无论带不带旧字段、是否缺其他必填字段,都不能被当成"无效评审"丢掉
  for (const fields of [{}, { files_read: ["a"] }, { model: undefined }]) {
    const opposition = review({ id: 2, verdict: "BLOCK", ...fields });
    blocked(run({ reviews: [review({ id: 1 }), opposition] }), "G5");
  }
  const incompleteBlock = review({ id: 2, verdict: "BLOCK", model: undefined });
  assert.equal(parseReviewBlock(incompleteBlock.body).ok, false, "量具:这条确实格式不全");
  const r = run({ reviews: [review({ id: 1 }), incompleteBlock] });
  blocked(r, "G5");
  assert.equal(r.blocks.length, 1);
  // 看不懂的(两个结论块、不是 JSON、没有结论块、空正文)也按 BLOCK:看不出它原来想说什么,就当它反对
  for (const body of ["```json\n{\"verdict\":\"PASS\"}\n```\n```json\n{}\n```", "```json\n{不是 json}\n```", "Conclusion: BLOCK", ""]) {
    blocked(run({ reviews: [review({ id: 1 }), { ...review({ id: 3 }), body }] }), "G5");
  }
  // 结论块写 PASS、正文结论行却写 BLOCK:自相矛盾,按 BLOCK
  const contradict = review({ id: 4 });
  contradict.body = `**aiwork-review · subcodex · gpt-x**\n\nConclusion: BLOCK\n\n${contradict.body}`;
  blocked(run({ reviews: [review({ id: 1 }), contradict] }), "G5");
  // 业主在这些 BLOCK 之后批准,照常豁免
  const waived = run({ reviews: [review({ id: 1 }), incompleteBlock, approve(HEAD, "2026-09-29T11:00:00Z")] });
  assert.equal(waived.conclusion, "success", waived.summary);
  // 对照:格式完整、只是不合格的 PASS(不完整、Builder 家族)不算 BLOCK,只是不算 PASS
  assert.equal(run({ reviews: [review({ id: 1 }), review({ id: 5, completeness: "partial" })] }).conclusion, "success");
  assert.equal(run({ reviews: [review({ id: 1 }), review({ id: 6, family: "anthropic" })] }).conclusion, "success");
  // 对照:旧提交上格式不全的评审不管当前 head
  assert.equal(run({ reviews: [review({ id: 1 }), { ...incompleteBlock, commit_id: OLD }] }).conclusion, "success");
});


// ── aiwork-review[bot] 评审(PR #10 review 5354768826,@ ae8c58f)的第 3 个阻断点 ─────────────────────

test("R17 目标分支在这次 CI 之后(或同一时刻)改过 → G1 不算通过(业主批准也豁免不了);CI 缺创建时间也不算", () => {
  const ci = { state: "success", detail: "运行 1", created_at: "2026-09-29T10:00:00Z" };
  blocked(run({ ci, base_changed_at: "2026-09-29T11:00:00Z" }), "G1");
  blocked(run({ ci, base_changed_at: "2026-09-29T11:00:00Z", reviews: [review({}), approve()] }), "G1");
  assert.equal(run({ ci, base_changed_at: "2026-09-29T09:00:00Z" }).conclusion, "success", "改目标在 CI 之前:这次 CI 测的就是新目标");
  assert.equal(run({ ci, base_changed_at: null }).conclusion, "success", "没改过目标分支");
  assert.match(run({ ci, base_changed_at: "2026-09-29T11:00:00Z" }).title, /CI/);
  blocked(run({ ci, base_changed_at: ci.created_at }), "G1");
  blocked(run({ ci: { state: "success", detail: "运行 1" }, base_changed_at: "2026-09-29T09:00:00Z" }), "G1");
});

test("R17b 收集:CI 运行带上创建时间;从 PR 事件里取最后一次改目标分支的时间", async () => {
  const run1 = { id: 5, path: ".github/workflows/ci.yml", head_sha: HEAD, status: "completed", conclusion: "success", pull_requests: [{ number: 10 }], created_at: "2026-09-29T10:00:00Z" };
  assert.equal((await collectCi({ getPage: async () => ({ data: { workflow_runs: [run1] }, next: null }) }, "o/r", HEAD, policy, 10)).created_at, "2026-09-29T10:00:00Z");
  const pr = { number: 10, state: "open", changed_files: 1, head: { sha: HEAD, ref: "x", repo: { full_name: "o/r" } }, base: { ref: "main" } };
  const events = [
    { id: 1, event: "base_ref_changed", created_at: "2026-09-29T08:00:00Z" },
    { id: 2, event: "labeled", created_at: "2026-09-29T12:00:00Z" },
    { id: 3, event: "base_ref_changed", created_at: "2026-09-29T11:00:00Z" },
  ];
  const seen = [];
  const api = {
    get: async () => pr,
    graphql: graphqlOf([]),
    getPage: async (p) => {
      seen.push(p);
      if (p.includes("/files")) return { data: [{ filename: "web/a.ts" }], next: null };
      if (p.includes("/actions/runs")) return { data: { workflow_runs: [run1] }, next: null };
      if (p.includes("/issues/10/events")) return { data: events, next: null };
      return { data: [], next: null };
    },
  };
  const f = await collect(api, "o/r", 10, policy);
  assert.equal(f.base_changed_at, "2026-09-29T11:00:00Z");
  assert.ok(seen.some((p) => p.startsWith("/repos/o/r/issues/10/events")));
  blocked(decide({ ...f, reviews: [review({})], pushes: { covers_head: true, actors: ["SunJ1ayuBoT"] } }, policy), "G1");
  const boom = { ...api, getPage: async (p) => { if (p.includes("/issues/10/events")) throw new Error("HTTP 502"); return api.getPage(p); } };
  await assert.rejects(collect(boom, "o/r", 10, policy), /502/, "读不到事件 ⇒ G8,不能当成没改过");
});

// ── aiwork-review[bot] 评审(PR #10 review 5360642584,@ 0ce3f73)第 2 个阻断点 ─────────────────────
// 被撤销的评审按反对算(R9b);反对的时刻是**撤销那一刻**,不是它当初提交的时刻。
test("R19 评审在业主批准之后才被撤销 → 那次批准豁免不了;撤销在批准之前 → 照常豁免;缺撤销时间 → 豁免不了", () => {
  const dismissed = (at) => ({ ...human("someone", "DISMISSED", "2026-09-29T10:00:00Z", 50), dismissed_at: at });
  const owner = approve(HEAD, "2026-09-29T11:00:00Z");
  blocked(run({ reviews: [review({}), dismissed("2026-09-29T12:00:00Z"), owner] }), "G7");
  assert.equal(run({ reviews: [review({}), dismissed("2026-09-29T10:30:00Z"), owner] }).conclusion, "success", "撤销在批准之前");
  blocked(run({ reviews: [review({}), dismissed(undefined), owner] }), "G7");
  // 业主在撤销之后再批准 ⇒ 放行
  assert.equal(run({ reviews: [review({}), dismissed("2026-09-29T12:00:00Z"), approve(HEAD, "2026-09-29T13:00:00Z")] }).conclusion, "success");
});

test("R19b 收集:从 PR 事件里取每条被撤销评审的撤销时间;人的被撤销评审找不到撤销事件 → G8 抛错", async () => {
  const pr = { number: 10, state: "open", changed_files: 1, head: { sha: HEAD, ref: "x", repo: { full_name: "o/r" } }, base: { ref: "main" } };
  const reviews = [
    { id: 50, user: { login: "someone", type: "User" }, state: "DISMISSED", commit_id: HEAD, submitted_at: "2026-09-29T10:00:00Z", body: "" },
    { id: 51, user: { login: "someone", type: "User" }, state: "APPROVED", commit_id: OLD, submitted_at: "2026-09-29T09:00:00Z", body: "" },
  ];
  const mk = (events) => ({
    get: async () => pr,
    graphql: graphqlOf(reviews),
    getPage: async (p) => {
      if (p.includes("/files")) return { data: [{ filename: "web/a.ts" }], next: null };
      if (p.includes("/reviews")) return { data: reviews, next: null };
      if (p.includes("/actions/runs")) return { data: { workflow_runs: [] }, next: null };
      if (p.includes("/issues/10/events")) return { data: events, next: null };
      return { data: [], next: null };
    },
  });
  const ev = { id: 7, event: "review_dismissed", created_at: "2026-09-29T12:00:00Z", dismissed_review: { review_id: 50, state: "changes_requested" } };
  const f = await collect(mk([ev]), "o/r", 10, policy);
  assert.equal(f.reviews.find((r) => r.id === 50).dismissed_at, "2026-09-29T12:00:00Z");
  assert.equal(f.reviews.find((r) => r.id === 51).dismissed_at, null);
  await assert.rejects(collect(mk([]), "o/r", 10, policy), /撤销/);
});

// ── aiwork-review[bot] 评审(PR #10 review 5360910945,@ cfd348a)─────────────────────────────────
// 同一个人先后两次表态,早的那条在批准之后才被撤销:以前"最后表态"按提交时间选,选中批准,撤销被忽略。
// 一条评审只有一个生效时刻(被撤销的 = 撤销那一刻),选最后表态和比先后都用它。
test("R21 同一人:10:00 评审、11:00 批准、12:00 早的那条被撤销 → 最后表态是撤销(反对);业主本人同样", () => {
  const at = (h) => `2026-09-29T${h}:00:00Z`;
  const early = (login, id, dismissedAt) => ({ ...human(login, "DISMISSED", at("10"), id), dismissed_at: dismissedAt });
  // 其他评审人
  const other = [early("someone", 50, at("12")), human("someone", "APPROVED", at("11"), 51)];
  blocked(run({ reviews: [review({}), ...other, approve(HEAD, at("11"))] }), "G7");
  assert.equal(run({ reviews: [review({}), ...other, approve(HEAD, at("13"))] }).conclusion, "success", "业主在撤销之后批准 ⇒ 放行");
  // 对照:早的那条在批准之前就被撤销 ⇒ 最后表态是批准
  assert.equal(run({ reviews: [review({}), early("someone", 50, at("10")), human("someone", "APPROVED", at("11"), 51)] }).conclusion, "success");
  // 业主本人:10:00 的评审 12:00 被撤销,11:00 的批准不再算数
  const owner = [{ ...approve(HEAD, at("10"), "DISMISSED"), id: 90, dismissed_at: at("12") }, { ...approve(HEAD, at("11")), id: 91 }];
  blocked(run({ files: [".github/workflows/ci.yml"], reviews: [review({}), ...owner] }), "G7");
  assert.equal(run({ files: [".github/workflows/ci.yml"], reviews: [review({}), ...owner, { ...approve(HEAD, at("13")), id: 92 }] }).conclusion, "success");
});

test("R21b 评审机器人的评审被撤销:结论写在正文里还读得到,生效时刻仍是提交那一刻(撤销不算新的反对)", () => {
  const at = (h) => `2026-09-29T${h}:00:00Z`;
  const botBlock = { ...review({ id: 2, verdict: "BLOCK", at: at("10") }), state: "DISMISSED", dismissed_at: at("12") };
  // 业主 11:00 在看过 10:00 的 BLOCK 之后批准 ⇒ 豁免;12:00 的撤销不改变这条 BLOCK 的内容
  assert.equal(run({ reviews: [review({ id: 1 }), botBlock, approve(HEAD, at("11"))] }).conclusion, "success");
  // 对照:业主在 BLOCK 之前批准 ⇒ 豁免不了
  blocked(run({ reviews: [review({ id: 1 }), botBlock, approve(HEAD, at("09"))] }), "G7");
});

// ── aiwork-review[bot] 评审(PR #10 review 5362368273,@ 372d885)第 1 个阻断点 ────────────────────
// 关卡读评审的当前正文,却按提交时间算它的生效时刻:10:00 的 PASS 在业主 11:00 批准之后、12:00 被改写成 BLOCK,
// 算成 10:00 的 BLOCK,被 11:00 的批准豁免。评审机器人的立场写在正文里,正文被改写,立场就是改写那一刻才有的;
// 而且改写过的正文说不准是不是机器人当时写的(有写权限的人也可能改别人的评审)⇒ 一律按 BLOCK。
const edited = (over, at) => ({ ...review(over), edited_at: at });

test("R28 评审机器人的评审发出后被改写 → 按 BLOCK,生效时刻是改写那一刻:改写前的业主批准豁免不了", () => {
  const second = review({ id: 2, family: "deepseek", model: "ds" });
  const owner = approve(HEAD, "2026-09-29T11:00:00Z");
  const r = run({ reviews: [edited({ verdict: "BLOCK" }, "2026-09-29T12:00:00Z"), second, owner] });
  blocked(r, "G7");
  assert.equal(r.blocks.length, 1);
  assert.equal(r.blocks[0].at, "2026-09-29T12:00:00Z", "BLOCK 的时刻是改写那一刻,不是提交那一刻");
  assert.equal(run({ reviews: [edited({ verdict: "BLOCK" }, "2026-09-29T12:00:00Z"), second, approve(HEAD, "2026-09-29T13:00:00Z")] }).conclusion, "success", "对照:业主在改写之后批准 ⇒ 放行");
});

test("R28b 评审被改写成 PASS(比如有写权限的人把 BLOCK 改成 PASS)→ 不算 PASS,算 BLOCK", () => {
  const r = run({ reviews: [edited({}, "2026-09-29T10:05:00Z")] });
  blocked(r, "G5");
  assert.match(r.summary, /改写/);
  assert.equal(run({ reviews: [review({})] }).conclusion, "success", "对照:没改写过的同一条 PASS ⇒ 放行");
});

test("R28c 收集:从 GraphQL 取改写时间(晚于提交才算改写);REST 的评审在改写记录里找不到、条数对不上 → G8", async () => {
  const pr = { number: 10, state: "open", changed_files: 1, head: { sha: HEAD, ref: "x", repo: { full_name: "o/r" } }, base: { ref: "main" } };
  const rest = [
    { id: 60, user: { login: "aiwork-review[bot]", type: "Bot" }, state: "COMMENTED", commit_id: HEAD, submitted_at: "2026-09-29T10:00:00Z", body: "" },
    { id: 61, user: { login: "aiwork-review[bot]", type: "Bot" }, state: "COMMENTED", commit_id: HEAD, submitted_at: "2026-09-29T10:00:00Z", body: "" },
  ];
  const mk = (graphql) => ({
    get: async () => pr,
    graphql,
    getPage: async (p) => {
      if (p.includes("/files")) return { data: [{ filename: "web/a.ts" }], next: null };
      if (p.includes("/reviews")) return { data: rest, next: null };
      if (p.includes("/actions/runs")) return { data: { workflow_runs: [] }, next: null };
      return { data: [], next: null };
    },
  });
  const f = await collect(mk(graphqlOf(rest, { 60: "2026-09-29T12:00:00Z", 61: "2026-09-29T10:00:00Z" })), "o/r", 10, policy);
  assert.equal(f.reviews.find((r) => r.id === 60).edited_at, "2026-09-29T12:00:00Z");
  assert.equal(f.reviews.find((r) => r.id === 61).edited_at, null, "改写时间不晚于提交时间 ⇒ 不算改写");
  await assert.rejects(collect(mk(graphqlOf(rest.slice(0, 1))), "o/r", 10, policy), /改写记录里找不到/);
  const short = async () => ({ repository: { pullRequest: { reviews: { totalCount: 3, pageInfo: { hasNextPage: false }, nodes: rest.map((r) => ({ databaseId: r.id })) } } } });
  await assert.rejects(collect(mk(short), "o/r", 10, policy), /条数对不上/);
  await assert.rejects(collect(mk(async () => { throw new Error("GraphQL:rate limited"); }), "o/r", 10, policy), /GraphQL/);
});

// ── aiwork-review[bot] 评审(PR #10 review 5362839443,@ 224f338)────────────────────────────────
// 正文结论行和结论块是同一个结论的两种写法。以前只认正文写 BLOCK 为矛盾:结论块 PASS、正文写 NEEDS_MORE_INFO
// (评审说信息不足)照样算合格 PASS。现在两处必须一样,有一行不一样就按 BLOCK。
test("R29 正文结论行和结论块不一样(哪怕不是写 BLOCK)→ 按 BLOCK;一样才可能算 PASS", () => {
  const withLine = (id, ...lines) => {
    const r = review({ id });
    r.body = `**aiwork-review · subcodex · gpt-x**\n\n${lines.join("\n\n")}\n\n${r.body}`;
    return r;
  };
  for (const line of ["Conclusion: NEEDS_MORE_INFO", "Verdict: BLOCK", "结论：阻断", "**Conclusion: NEEDS_MORE_INFO**"]) {
    blocked(run({ reviews: [withLine(4, line)] }), "G5");
  }
  blocked(run({ reviews: [withLine(4, "Conclusion: PASS", "Conclusion: BLOCK")] }), "G5");
  assert.equal(run({ reviews: [withLine(4, "Conclusion: PASS")] }).conclusion, "success", "对照:两处都是 PASS");
  assert.equal(run({ reviews: [withLine(4, "**Conclusion: PASS**")] }).conclusion, "success", "对照:加粗、大小写不同照样认");
  assert.equal(run({ reviews: [withLine(4, "评审提到 Conclusion: BLOCK 的写法(不在行首)")] }).conclusion, "success", "对照:不在行首的不算结论行");
  assert.equal(run({ reviews: [withLine(4, "Conclusion: UNKNOWN")] }).conclusion, "success", "对照:UNKNOWN 不是结论词");
  assert.equal(run({ reviews: [withLine(4, "**Conclusion:** needs_more_info")] }).conclusion, "success", "对照:冒号和结论词之间夹着标记，不是这一条规则");
});

test("结论行规则和 Python 共用 tests/fixtures/verdict-lines.json", () => {
  const cases = JSON.parse(readFileSync(new URL("./fixtures/verdict-lines.json", import.meta.url), "utf8"));
  for (const item of cases) {
    const text = "text" in item ? item.text : item.line;
    const want = "lines" in item ? item.lines : (item.verdict ? [item.verdict] : []);
    assert.deepEqual(conclusionLines(text), want, JSON.stringify(text));
  }
});

// PR #20 Kimi 评审结论块是 PASS，正文里有一行关卡源码 `conclusion: pending ? null : ...`。
// 旧关卡把 pending 认成结论行，和 PASS 不一致，按反对。新关卡只认独占一行的结论行。
test("R30 代码里的 conclusion: pending 不是结论行；独占一行的 Conclusion: BLOCK 仍是反对", () => {
  const pending = '    conclusion: pending ? null : disagreed ? "block" : "pass"';
  const withLine = (id, ...lines) => {
    const r = review({ id });
    r.body = `**aiwork-review · subkimi · kimi-code/kimi-for-coding**\n\n${lines.join("\n")}\n\n${r.body}`;
    return r;
  };
  assert.equal(run({ reviews: [withLine(8, pending)] }).conclusion, "success", "pending 三元式不是结论行");
  blocked(run({ reviews: [withLine(9, "Conclusion: BLOCK")] }), "G5");
});


// ── 直接合并、汇总降级（issue #175）─────────────────────────────────────────
// 目标家数来自 review_dispatch.targets；底线仍只由 G3 / G6 决定。
const dispatch = {
  targets: { documentation: 1, code: 2, high: 3 },
  documentation_paths: ["*.md", "**/*.md"],
  minimum_families: 1,
  candidates: ["subdeepseek-agent", "subkimi"],
  selection: "random",
};
const directPolicy = { ...policy, review_dispatch: dispatch };
const twoFamilies = () => [review({ id: 1 }), review({ id: 2, family: "deepseek", model: "deepseek-test" })];
const direct = (files, reviews, extra = {}) => decide(facts({ files, reviews, ...extra }), directPolicy);

test("直接合并:普通 PR 凑够目标家数、无 BLOCK/需要更多信息、CI 绿 → 关卡直接合并", () => {
  const result = direct(["web/src/a.ts"], twoFamilies());
  assert.equal(result.conclusion, "success", result.summary);
  assert.equal(result.direct_merge.enabled, true);
  assert.equal(result.direct_merge.ok, true, result.summary);
  assert.match(result.summary, /✅ 直接合并/);
  assert.match(result.summary, /目标 2 家/);
});

test("直接合并:草稿 PR 凑够目标家数也不直接合并", () => {
  const result = direct(["web/src/a.ts"], twoFamilies(),
    { pr: { number: 10, state: "open", draft: true, head_sha: HEAD } });
  assert.equal(result.conclusion, "success", "草稿本身不改变放行条件");
  assert.equal(result.direct_merge.ok, false, result.summary);
  assert.match(result.summary, /草稿 PR 不能直接合并/);
});

test("直接合并:只到底线不到目标家数 → 不直接合并，摘要写明差什么", () => {
  const result = direct(["web/src/a.ts"], [review({})]);
  assert.equal(result.conclusion, "success", "底线 1 家仍放行");
  assert.equal(result.direct_merge.ok, false, result.summary);
  assert.match(result.summary, /直接合并/);
  assert.match(result.summary, /目标 2 家/);
  assert.match(result.summary, /合格 PASS 1 家/);
});

test("直接合并:判卷面或 high 的 PR 即使凑够家数也不直接合并", () => {
  for (const [files, reviews] of [
    [["AGENTS.md"], [...twoFamilies(), approve()]],
    [["desktop/main.js"], [...twoFamilies(), approve()]],
  ]) {
    const result = direct(files, reviews);
    assert.equal(result.conclusion, "success", result.summary);
    assert.equal(result.direct_merge.ok, false, result.summary);
    assert.match(result.summary, /直接合并/);
    assert.match(result.summary, /判卷面|high/);
  }
});

test("直接合并:有 BLOCK 或需要更多信息 → 不直接合并", () => {
  const nmi = direct(["web/src/a.ts"], [...twoFamilies(), review({ id: 3, family: "google", model: "gemini", verdict: "NEEDS_MORE_INFO" })]);
  assert.equal(nmi.conclusion, "failure", "有不允许的记录时要业主批准");
  assert.equal(nmi.direct_merge.ok, false, nmi.summary);
  assert.match(nmi.summary, /未允许的记录/);
  assert.match(nmi.summary, /评审记录 #3/);
  assert.match(nmi.summary, /业主.*批准/);

  const blockedResult = direct(["web/src/a.ts"], [...twoFamilies(), review({ id: 4, family: "google", model: "gemini", verdict: "BLOCK" })]);
  assert.equal(blockedResult.conclusion, "failure", blockedResult.summary);
  assert.equal(blockedResult.direct_merge.ok, false, blockedResult.summary);
  assert.match(blockedResult.summary, /评审记录 #4/, blockedResult.summary);
});

test("直接合并:未配置 review_dispatch 的项目保持原行为，不新增直接合并", () => {
  const result = decide(facts({ reviews: twoFamilies() }), policy);
  assert.equal(result.direct_merge.enabled, false);
  assert.equal(result.direct_merge.ok, false);
  assert.doesNotMatch(result.summary, /直接合并/);
});

const downgradePolicy = { ...directPolicy, modification_rounds: { summary_account: "summary-user" } };
const blockReview = (id = 5, family = "google", model = `${family}-block`) => review({ id, family, model, verdict: "BLOCK" });
const downgradeRecord = ({ id = 20, head = HEAD, reviews = [5], evidence = "跑了复现脚本,按第二节第 1 条只是显示问题,不算 P1", ...over } = {}) => ({
  id, login: "summary-user", type: "User", state: "COMMENTED", commit_id: head,
  submitted_at: "2026-09-29T10:30:00Z", edited_at: null,
  body: '```aiwork-downgrade\n' + JSON.stringify({ head_sha: head, reviews, evidence }) + '\n```\n',
  ...over,
});
const summaryRecord = ({ id = 30, head = HEAD, next_step = "合并", has_p1 = false, task = "", ...over } = {}) => ({
  id, login: "summary-user", type: "User", state: "COMMENTED", commit_id: head,
  submitted_at: "2026-09-29T10:40:00Z", edited_at: null,
  body: '```aiwork-summary\n' + JSON.stringify({ head_sha: head, next_step, has_p1 }) + '\n```\n' + (task ? `\n${task}` : ""),
  ...over,
});

test("直接合并:汇总账号在当前 head 上写过任何记录（含「合并 / 无 P1」）都不直接合并", () => {
  const result = decide(facts({
    files: ["web/src/a.ts"],
    reviews: [...twoFamilies(), summaryRecord({ next_step: "合并", has_p1: false })],
  }), downgradePolicy);
  assert.equal(result.conclusion, "failure", "汇总记录只能挡、不能授权，要业主批准");
  assert.equal(result.direct_merge.ok, false, result.summary);
  assert.match(result.summary, /汇总记录 #30/, result.summary);
  assert.match(result.summary, /业主.*批准/, result.summary);
});

test("直接合并:汇总正文写 BLOCK / 有 P1 / 照单修、记录却写「合并 / 无 P1」也不直接合并", () => {
  const contradictory = summaryRecord({
    next_step: "合并",
    has_p1: false,
    body: 'Conclusion: BLOCK\nP1：本轮实测有功能错误。\n下一步：照单修\n\n'
      + '```aiwork-summary\n'
      + JSON.stringify({ head_sha: HEAD, next_step: "合并", has_p1: false })
      + '\n```\n',
  });
  const result = decide(facts({
    files: ["web/src/a.ts"],
    reviews: [...twoFamilies(), contradictory],
  }), downgradePolicy);
  assert.equal(result.conclusion, "failure", result.summary);
  assert.equal(result.direct_merge.ok, false, result.summary);
  assert.match(result.summary, /汇总记录 #30/, result.summary);
  assert.match(result.summary, /业主.*批准/, result.summary);
});

test("直接合并:汇总记录写 P1/其他下一步、多条、改写、读不清都挡住", () => {
  const records = [
    summaryRecord({ next_step: "照单修", has_p1: true, task: "修复已复现的问题" }),
    summaryRecord({ next_step: "交业主", has_p1: false }),
    summaryRecord({ next_step: "合并", has_p1: false, edited_at: "2026-09-29T10:41:00Z" }),
    summaryRecord({ next_step: "合并", has_p1: false, body: "```aiwork-summary\nnot json\n```\n" }),
  ];
  for (const record of records) {
    const result = decide(facts({
      files: ["web/src/a.ts"],
      reviews: [...twoFamilies(), record],
    }), downgradePolicy);
    assert.equal(result.conclusion, "failure", "有不允许的记录时要业主批准");
    assert.equal(result.direct_merge.ok, false, result.summary);
    assert.match(result.summary, new RegExp(`汇总记录 #${record.id}`), result.summary);
    assert.match(result.summary, /业主.*批准/, result.summary);
  }

  const twice = decide(facts({
    files: ["web/src/a.ts"],
    reviews: [...twoFamilies(), summaryRecord({ id: 30 }), summaryRecord({ id: 31 })],
  }), downgradePolicy);
  assert.equal(twice.direct_merge.ok, false, "同一 head 两条汇总记录不算唯一");
  assert.match(twice.summary, /汇总记录 #31/, twice.summary);
});

test("直接合并:业主在当前 head 上批准不挡；要求修改、撤销、旧 head 批准都挡", () => {
  const approved = decide(facts({
    files: ["web/src/a.ts"],
    reviews: [...twoFamilies(), approve()],
  }), downgradePolicy);
  assert.equal(approved.conclusion, "success", approved.summary);
  assert.equal(approved.direct_merge.ok, true, approved.summary);

  for (const state of ["CHANGES_REQUESTED", "DISMISSED"]) {
    const result = decide(facts({
      files: ["web/src/a.ts"],
      reviews: [...twoFamilies(), approve(HEAD, "2026-09-29T11:00:00Z", state)],
    }), downgradePolicy);
    assert.equal(result.conclusion, "failure", result.summary);
    assert.equal(result.direct_merge.ok, false, result.summary);
    assert.match(result.summary, /业主记录 #99/, result.summary);
  }

  const oldApproval = decide(facts({
    files: ["web/src/a.ts"],
    reviews: [...twoFamilies(), approve(OLD)],
    synchronization: { review_heads: [OLD] },
  }), downgradePolicy);
  assert.equal(oldApproval.direct_merge.ok, false, "只允许业主在当前 head 上的批准");
  assert.match(oldApproval.summary, /业主记录 #99/, oldApproval.summary);
});

test("直接合并:业主同一 head 上的多次批准都不挡；更晚的要求修改、撤销仍挡", () => {
  const first = { ...approve(HEAD, "2026-09-29T10:00:00Z"), id: 97 };
  const second = { ...approve(HEAD, "2026-09-29T11:00:00Z"), id: 98 };
  const twice = decide(facts({
    files: ["web/src/a.ts"],
    reviews: [...twoFamilies(), first, second],
  }), downgradePolicy);
  assert.equal(twice.conclusion, "success", twice.summary);
  assert.equal(twice.direct_merge.ok, true, twice.summary);

  const lateChanges = { ...approve(HEAD, "2026-09-29T12:00:00Z", "CHANGES_REQUESTED"), id: 100 };
  const changed = decide(facts({
    files: ["web/src/a.ts"],
    reviews: [...twoFamilies(), first, second, lateChanges],
  }), downgradePolicy);
  assert.equal(changed.conclusion, "failure", changed.summary);
  assert.equal(changed.direct_merge.ok, false, "更晚的要求修改照旧挡");
  assert.match(changed.summary, /业主.*要求修改|G7/, changed.summary);
});

test("直接合并:可信账号的其他记录一律挡住；非可信账号 COMMENT 不挡；旧 head 且未同步沿用的不算", () => {
  for (const record of [
    { ...approve(), state: "COMMENTED", body: "" },
    review({ id: 40, login: "SunJ1ayuBoT", type: "Bot" }),
    review({ id: 41, login: "someone", type: "User", state: "APPROVED" }),
  ]) {
    const result = decide(facts({
      files: ["web/src/a.ts"],
      reviews: [...twoFamilies(), record],
    }), downgradePolicy);
    assert.equal(result.conclusion, "failure", result.summary);
    assert.equal(result.direct_merge.ok, false, result.summary);
    assert.match(result.summary, /未允许的记录/, result.summary);
  }

  const outsiderComment = review({ id: 42, login: "someone", type: "User", state: "COMMENTED" });
  const comment = decide(facts({
    files: ["web/src/a.ts"],
    reviews: [...twoFamilies(), outsiderComment],
  }), downgradePolicy);
  assert.equal(comment.conclusion, "success", comment.summary);
  assert.equal(comment.direct_merge.ok, true, "非可信账号的普通评审意见不挡直接合并");

  const outsiderChanges = review({ id: 43, login: "someone", type: "User", state: "CHANGES_REQUESTED" });
  const changes = decide(facts({
    files: ["web/src/a.ts"],
    reviews: [...twoFamilies(), outsiderChanges],
  }), downgradePolicy);
  assert.equal(changes.conclusion, "failure", changes.summary);
  assert.match(changes.summary, /G5/, "非可信账号的要求修改仍按 G5 拦");

  const oldOnly = decide(facts({
    files: ["web/src/a.ts"],
    reviews: [...twoFamilies(), summaryRecord({ head: OLD, commit_id: OLD })],
  }), downgradePolicy);
  assert.equal(oldOnly.direct_merge.ok, true, "旧 head 且没有同步沿用，不在白名单检查范围");

  const synced = decide(facts({
    files: ["web/src/a.ts"],
    reviews: [...twoFamilies(), summaryRecord({ head: OLD, commit_id: OLD })],
    synchronization: { review_heads: [OLD] },
  }), downgradePolicy);
  assert.equal(synced.direct_merge.ok, false, "同步沿用的旧 head 记录也要看");
  assert.match(synced.summary, /汇总记录 #30/, synced.summary);
});

const downgraded = (extra = {}) => decide(facts({
  files: ["web/src/a.ts"],
  reviews: [...twoFamilies(), blockReview(), downgradeRecord(), approve(), ...(extra.reviews ?? [])],
  ...extra.facts,
}), extra.policy ?? downgradePolicy);

test("汇总降级:当前 head 上登记账号的合法降级记录让 BLOCK 不再拦合并，但仍要业主批准", () => {
  const withoutApproval = decide(facts({ reviews: [...twoFamilies(), blockReview(), downgradeRecord()] }), downgradePolicy);
  assert.equal(withoutApproval.conclusion, "failure", withoutApproval.summary);
  assert.doesNotMatch(withoutApproval.summary, /G5/, "降级后不再有 BLOCK");
  assert.match(withoutApproval.summary, /汇总降级/);
  assert.match(withoutApproval.summary, /业主.*批准/);

  const result = downgraded();
  assert.equal(result.conclusion, "success", result.summary);
  assert.equal(result.direct_merge.ok, false, "被降级的 BLOCK 不能让直接合并成立");
  assert.match(result.summary, /直接合并/);
  assert.match(result.summary, /汇总降级/);
  assert.match(result.summary, /降级记录 #20/);
});

test("汇总降级:非汇总账号、旧 head、格式不合、降级对象不是当前 head 的 BLOCK 都不认", () => {
  const base = [...twoFamilies(), blockReview()];
  const withExtraField = {
    ...downgradeRecord(),
    body: '```aiwork-downgrade\n' + JSON.stringify({
      head_sha: HEAD, reviews: [5], evidence: "核实过", extra: true,
    }) + '\n```\n',
  };
  const cases = [
    ["别人写的", downgradeRecord({ login: "other-user" })],
    ["旧 head", downgradeRecord({ head: OLD })],
    ["空核实过程", downgradeRecord({ evidence: "  " })],
    ["降级一条 PASS", downgradeRecord({ reviews: [1] })],
    ["降级不存在的评审", downgradeRecord({ reviews: [999] })],
    ["格式多字段", withExtraField],
    ["发出后改写", downgradeRecord({ edited_at: "2026-09-29T11:30:00Z" })],
  ];
  for (const [name, record] of cases) {
    const result = decide(facts({ files: ["web/src/a.ts"], reviews: [...base, record] }), downgradePolicy);
    assert.equal(result.conclusion, "failure", `${name}:${result.summary}`);
    assert.match(result.summary, /G5/, name);
  }
});

test("直接合并:评审范围不合格的需要更多信息也不能直接合并", () => {
  for (const over of [
    { completeness: "partial" },
    { family: "anthropic", model: "claude-test" },
  ]) {
    const result = direct(["web/src/a.ts"], [
      ...twoFamilies(),
      review({ id: 3, family: "google", model: "gemini", verdict: "NEEDS_MORE_INFO", ...over }),
    ]);
    assert.equal(result.direct_merge.ok, false, result.summary);
    assert.match(result.summary, /未允许的记录/);
    assert.match(result.summary, /评审记录 #3/);
  }
});

test("汇总降级:当前 head 的降级记录不能降级同步沿用来的旧提交 BLOCK", () => {
  const oldBlock = review({ id: 5, commit: OLD, family: "google", model: "gemini", verdict: "BLOCK" });
  const result = decide(facts({
    files: ["web/src/a.ts"],
    reviews: [...twoFamilies(), oldBlock, downgradeRecord({ reviews: [5] }), approve()],
    synchronization: { review_heads: [OLD] },
  }), downgradePolicy);
  assert.match(result.summary, /G5/, "旧提交上的 BLOCK 仍在 G5");
  assert.doesNotMatch(result.summary, /汇总降级/, "当前 head 的记录不能降级旧提交 BLOCK");
});

test("汇总降级:干净同步产生新 head 后旧 head 上合法的降级记录跟原评审一样继续算数", () => {
  const oldBlock = review({ id: 5, commit: OLD, family: "google", model: "gemini", verdict: "BLOCK" });
  const oldDowngrade = downgradeRecord({ head: OLD, commit_id: OLD, reviews: [5] });
  const result = decide(facts({
    files: ["web/src/a.ts"],
    reviews: [...twoFamilies(), oldBlock, oldDowngrade, approve()],
    synchronization: { review_heads: [OLD] },
  }), downgradePolicy);
  assert.equal(result.conclusion, "success", result.summary);
  assert.doesNotMatch(result.summary, /❌ G5/, "沿用来源上的降级把 BLOCK 移走");
  assert.match(result.summary, /汇总降级：评审 #5/, result.summary);
  assert.equal(result.direct_merge.ok, false, "有降级记录仍要合并标签，不能直接合并");
});

test("汇总降级:旧 head 上两家的 BLOCK 全部降级，关卡干净同步到新 head 后仍按家族计入 G3（#242 已修）", () => {
  const oldBlocks = [
    review({ id: 5, commit: OLD, family: "google", model: "gemini", verdict: "BLOCK" }),
    review({ id: 6, commit: OLD, family: "deepseek", model: "deepseek-test", verdict: "BLOCK" }),
  ];
  const oldDowngrade = downgradeRecord({ head: OLD, commit_id: OLD, reviews: [5, 6] });
  const result = decide(facts({
    files: ["web/src/a.ts"],
    reviews: [...oldBlocks, oldDowngrade, approve()],
    synchronization: { review_heads: [OLD] },
  }), downgradePolicy);
  assert.equal(result.conclusion, "success", result.summary);
  assert.deepEqual(result.review_state.downgraded_families.sort(), ["deepseek", "google"]);
  assert.equal(result.review_state.pass_families.length, 0, "这两家只有降级的 BLOCK，没有 PASS");
  assert.equal(result.direct_merge.ok, false, result.summary);
  assert.match(result.summary, /汇总降级：评审 #5、评审 #6/, result.summary);
});

test("汇总降级:沿用来源上的降级记录只能降它自己那条提交的 BLOCK", () => {
  const oldBlock = review({ id: 5, commit: OLD, family: "google", model: "gemini", verdict: "BLOCK" });
  const currentBlock = review({ id: 6, commit: HEAD, family: "deepseek", model: "deepseek-test", verdict: "BLOCK" });
  const oldDowngrade = downgradeRecord({ head: OLD, commit_id: OLD, reviews: [5, 6] });
  const result = decide(facts({
    files: ["web/src/a.ts"],
    reviews: [...twoFamilies(), oldBlock, currentBlock, oldDowngrade, approve()],
    synchronization: { review_heads: [OLD] },
  }), downgradePolicy);
  assert.match(result.summary, /❌ G5/, "记录没降成，旧提交和当前 head 的 BLOCK 都还在");
  assert.deepEqual(result.blocks.map((b) => b.id).sort(), [5, 6], result.summary);
  assert.doesNotMatch(result.summary, /汇总降级：评审 #5/, "列了别的提交的评审，整条记录不认");
  assert.equal(result.direct_merge.ok, false, result.summary);
});

test("汇总降级:全部 BLOCK 降级且业主在当前 head 批准后放行（PR #172 情形），仍不能直接合并", () => {
  const allBlocks = [blockReview(5, "google", "gemini"), blockReview(6, "deepseek", "deepseek-test")];
  const released = decide(facts({
    files: ["desktop/main.js"],
    reviews: [...allBlocks, downgradeRecord({ reviews: [5, 6] }), approve()],
  }), downgradePolicy);
  assert.equal(released.conclusion, "success", released.summary);
  assert.match(released.summary, /汇总降级按家族计入:google、deepseek/);
  assert.equal(released.direct_merge.ok, false, "被降级的 BLOCK 不能让直接合并成立");

  const noApproval = decide(facts({
    files: ["desktop/main.js"],
    reviews: [...allBlocks, downgradeRecord({ reviews: [5, 6] })],
  }), downgradePolicy);
  assert.equal(noApproval.conclusion, "failure", noApproval.summary);
  assert.match(noApproval.summary, /业主.*批准/);

  const sameFamily = decide(facts({
    files: ["desktop/main.js"],
    reviews: [blockReview(5, "google"), blockReview(6, "google"), downgradeRecord({ reviews: [5, 6] }), approve()],
  }), downgradePolicy);
  assert.equal(sameFamily.conclusion, "failure", "同一家族不能凑成两家");
  assert.match(sameFamily.summary, /high 路径/);
});

test("汇总降级:被改写过的 BLOCK 只移走 G5，不按改写后正文的家族计 G3/G6", () => {
  const edited = (r) => ({ ...r, edited_at: "2026-09-29T10:20:00Z" });
  const result = decide(facts({
    files: ["desktop/main.js"],
    reviews: [
      edited(blockReview(5, "google", "gemini")),
      edited(blockReview(6, "deepseek", "deepseek-test")),
      downgradeRecord({ reviews: [5, 6] }), approve(),
    ],
  }), downgradePolicy);
  assert.equal(result.conclusion, "failure", result.summary);
  assert.equal(result.direct_merge.ok, false, result.summary);
  assert.deepEqual(result.review_state.downgraded_families, [], "改写过的正文不能提供家族数");
  assert.deepEqual(result.review_state.pass_families, []);
  assert.deepEqual(result.review_state.reviewed_families, [], "正常计数也不把改写过的评审算进来");
  assert.match(result.summary, /已降级但不计家数/, result.summary);
  assert.match(result.summary, /改写过/, "摘要要说明为什么不计家数");
  assert.match(result.summary, /❌ G3/, "没有合格家数，不能放行");
  assert.doesNotMatch(result.summary, /❌ G5/, "降级仍把 BLOCK 移出 G5");

  // 对照：同样两条没改写的 BLOCK，降级后照旧能计家数并放行。
  const intact = decide(facts({
    files: ["desktop/main.js"],
    reviews: [
      blockReview(5, "google", "gemini"),
      blockReview(6, "deepseek", "deepseek-test"),
      downgradeRecord({ reviews: [5, 6] }), approve(),
    ],
  }), downgradePolicy);
  assert.equal(intact.conclusion, "success", intact.summary);
  assert.deepEqual([...intact.review_state.downgraded_families].sort(), ["deepseek", "google"]);
});

test("汇总降级:正文结论行与结论块不一致的 BLOCK 不计家数，降级也不能放行", () => {
  // 评审机器人先写 Conclusion: PASS、最后写 Conclusion: BLOCK，但结论块里是 BLOCK。
  // 这种评审看不清到底想说什么，不能提供家族数；降级只把它从 G5 移走。
  const contradictory = (id, family, model) => {
    const r = blockReview(id, family, model);
    r.body = `Conclusion: PASS\n\n${r.body}\nConclusion: BLOCK\n`;
    return r;
  };
  const result = decide(facts({
    files: ["desktop/main.js"],
    reviews: [
      contradictory(5, "google", "gemini"),
      contradictory(6, "deepseek", "deepseek-test"),
      downgradeRecord({ reviews: [5, 6] }), approve(),
    ],
  }), downgradePolicy);
  assert.equal(result.conclusion, "failure", result.summary);
  assert.equal(result.direct_merge.ok, false, result.summary);
  assert.deepEqual(result.review_state.downgraded_families, [], "正文结论矛盾的评审不能提供家族数");
  assert.deepEqual(result.review_state.reviewed_families, [], "正常计数也不把正文结论矛盾的评审算进来");
  assert.match(result.summary, /已降级但不计家数/, result.summary);
  assert.match(result.summary, /正文结论行/, "摘要要说明为什么不计家数");
  assert.match(result.summary, /❌ G3/, "没有合格家数，不能放行");
  assert.doesNotMatch(result.summary, /❌ G5/, "降级仍把 BLOCK 移出 G5");

  const stillBlocks = decide(facts({
    files: ["web/src/a.ts"],
    reviews: [contradictory(7, "google", "gemini")],
  }), downgradePolicy);
  assert.equal(stillBlocks.conclusion, "failure", stillBlocks.summary);
  assert.match(stillBlocks.summary, /❌ G5/, "没有降级时仍按 BLOCK 拦截");

  // 对照：正文只有 Conclusion: BLOCK、和结论块一致的 BLOCK，降级后照旧计家数并放行。
  const consistent = (id, family, model) => {
    const r = blockReview(id, family, model);
    r.body = `Conclusion: BLOCK\n\n${r.body}\n`;
    return r;
  };
  const intact = decide(facts({
    files: ["desktop/main.js"],
    reviews: [
      consistent(5, "google", "gemini"),
      consistent(6, "deepseek", "deepseek-test"),
      downgradeRecord({ reviews: [5, 6] }), approve(),
    ],
  }), downgradePolicy);
  assert.equal(intact.conclusion, "success", intact.summary);
  assert.deepEqual([...intact.review_state.downgraded_families].sort(), ["deepseek", "google"]);
});

test("summary skill 的降级记录定义直接生成关卡对照用例", () => {
  const skill = read("../workflow/skills/summary/SKILL.md");
  const match = /```aiwork-downgrade-schema\n([\s\S]*?)\n```/.exec(skill);
  assert.ok(match, "降级记录格式必须在 summary skill 定义");
  const schema = JSON.parse(match[1]);
  assert.equal(schema.title, "aiwork-downgrade");

  // 只解释 schema 用到的关键字；定义里出现新关键字时先在这里红，逼着补出对应边界。
  const SUPPORTED = new Set([
    "title", "type", "required", "additionalProperties", "properties",
    "pattern", "minLength", "maxLength", "minItems", "maxItems", "uniqueItems",
    "items", "minimum", "maximum", "enum", "const",
  ]);
  const seen = new Set();
  const walk = (spec) => {
    for (const key of Object.keys(spec)) seen.add(key);
    for (const child of Object.values(spec.properties ?? {})) walk(child);
    if (spec.items && typeof spec.items === "object") walk(spec.items);
  };
  walk(schema);
  assert.deepEqual([...seen].filter((key) => !SUPPORTED.has(key)), [], "schema 出现未支持的约束");

  function accepts(spec, value) {
    if (Object.hasOwn(spec, "const") && value !== spec.const) return false;
    if (spec.enum && !spec.enum.includes(value)) return false;
    if (spec.type === "object" && (!value || typeof value !== "object" || Array.isArray(value))) return false;
    if (spec.type === "array" && !Array.isArray(value)) return false;
    if (spec.type === "integer" && !Number.isSafeInteger(value)) return false;
    if (spec.type === "string" && typeof value !== "string") return false;
    if (spec.type && !["object", "array", "integer", "string"].includes(spec.type) && typeof value !== spec.type) return false;
    if (Object.hasOwn(spec, "pattern") && (typeof value !== "string" || !new RegExp(spec.pattern).test(value))) return false;
    if (spec.minLength !== undefined && (typeof value !== "string" || value.length < spec.minLength)) return false;
    if (spec.maxLength !== undefined && (typeof value !== "string" || value.length > spec.maxLength)) return false;
    if (spec.minItems !== undefined && (!Array.isArray(value) || value.length < spec.minItems)) return false;
    if (spec.maxItems !== undefined && (!Array.isArray(value) || value.length > spec.maxItems)) return false;
    if (spec.uniqueItems && (!Array.isArray(value) || new Set(value).size !== value.length)) return false;
    if (spec.minimum !== undefined && (typeof value !== "number" || value < spec.minimum)) return false;
    if (spec.maximum !== undefined && (typeof value !== "number" || value > spec.maximum)) return false;
    if (spec.required?.some((key) => !Object.hasOwn(value, key))) return false;
    if (spec.additionalProperties === false && Object.keys(value).some((key) => !Object.hasOwn(spec.properties, key))) return false;
    for (const [key, child] of Object.entries(spec.properties ?? {})) {
      if (Object.hasOwn(value, key) && !accepts(child, value[key])) return false;
    }
    if (spec.items && Array.isArray(value) && !value.every((item) => accepts(spec.items, item))) return false;
    return true;
  }

  const record = (value) => ({
    id: 20, login: "summary-user", type: "User", state: "COMMENTED", commit_id: HEAD,
    submitted_at: "2026-09-29T10:30:00Z", edited_at: null,
    body: "```" + schema.title + "\n" + JSON.stringify(value) + "\n```\n",
  });
  // head 绑定是格式之外的规则：这里把合成记录的 commit_id/head 都对到候选值，
  // 只比较「格式约束」本身；绑定由其他用例钉住。
  const gateAccepts = (value) => {
    const head = value && typeof value === "object" && typeof value.head_sha === "string" ? value.head_sha : HEAD;
    return parseDowngradeRecord(record(value), head) !== null;
  };

  // 从 schema 的 required/properties 生成合法基线；字段改名或必填变化会直接反映在这里。
  const base = {};
  for (const key of schema.required) {
    base[key] = key === "head_sha" ? HEAD : key === "reviews" ? [5] : key === "evidence" ? "核实过程" : "x";
  }
  assert.equal(accepts(schema, base), true, "schema 生成的基线应合法");

  const stringBoundaries = (spec) => {
    const values = ["", " ", "\n", "x", "xy", "x".repeat(3), "x".repeat(10), "0".repeat(40), "g".repeat(40), HEAD, HEAD.slice(1), HEAD + "0", HEAD.toUpperCase(), 42, null];
    if (spec.minLength !== undefined) {
      for (const n of [spec.minLength - 1, spec.minLength, spec.minLength + 1]) if (n >= 0) values.push("x".repeat(n));
    }
    if (spec.maxLength !== undefined) {
      for (const n of [spec.maxLength - 1, spec.maxLength, spec.maxLength + 1]) if (n >= 0) values.push("x".repeat(n));
    }
    return values;
  };
  const valuesFor = (key, spec) => {
    if (key === "head_sha") {
      // 只给不合法或与当前 head 等长的值，避免把「有效但不同 head」的绑定规则混进格式对照。
      return ["", "short", HEAD.slice(1), HEAD + "0", HEAD.toUpperCase(), "0".repeat(39), "0".repeat(41), "g".repeat(40), 42, null];
    }
    if (spec.type === "integer") {
      const values = [0, -1, 1, 1.5, "1", Number.MAX_SAFE_INTEGER, Number.MAX_SAFE_INTEGER + 1];
      if (spec.minimum !== undefined) values.push(spec.minimum - 1, spec.minimum, spec.minimum + 1);
      if (spec.maximum !== undefined) values.push(spec.maximum - 1, spec.maximum, spec.maximum + 1);
      return values;
    }
    if (spec.type === "array") {
      const values = [[], [5], [5, 5], [0], [-1], [1.5], ["5"], [Number.MAX_SAFE_INTEGER + 1]];
      if (spec.minItems !== undefined) {
        for (const n of [spec.minItems - 1, spec.minItems, spec.minItems + 1]) if (n >= 0) values.push(Array.from({ length: n }, (_, i) => i + 1));
      }
      if (spec.maxItems !== undefined) {
        for (const n of [spec.maxItems - 1, spec.maxItems, spec.maxItems + 1]) if (n >= 0) values.push(Array.from({ length: n }, (_, i) => i + 1));
      }
      if (spec.items) for (const item of valuesFor("item", spec.items)) values.push([item]);
      return values;
    }
    return stringBoundaries(spec);
  };

  const candidates = [base, { ...base, extra: true }];
  for (const key of schema.required) {
    const { [key]: _omit, ...rest } = base;
    candidates.push(rest);
  }
  for (const [key, spec] of Object.entries(schema.properties ?? {})) {
    for (const value of valuesFor(key, spec)) candidates.push({ ...base, [key]: value });
  }
  for (const value of candidates) {
    assert.equal(gateAccepts(value), accepts(schema, value),
      `关卡与 summary skill 的格式定义不一致:${JSON.stringify(value)}`);
  }

  // 端到端：合法示例仍能让关卡降级。
  const exampleMatch = /```aiwork-downgrade\n([\s\S]*?)\n```/.exec(skill);
  assert.ok(exampleMatch, "summary skill 必须有降级记录示例");
  const example = JSON.parse(exampleMatch[1]);
  example.head_sha = HEAD;
  assert.equal(accepts(schema, example), true);
  const result = decide(facts({
    files: ["web/src/a.ts"],
    reviews: [...twoFamilies(), ...example.reviews.map((id) => blockReview(id)), record(example)],
  }), downgradePolicy);
  assert.match(result.summary, /汇总降级/);
  assert.doesNotMatch(result.summary, /❌ G5/);
});

test('发布前改级的真实正文算合格PASS但禁止直接合并', async () => {
  const { execFileSync } = await import('node:child_process');
  const script = `import sys,json
sys.path.insert(0,'bin')
from _review_publication_filter import filter_report
f=dict(severity='P1',location=dict(path='a.py',line_start=1,line_end=1),trigger='调用',rule='规则')
r='Conclusion: BLOCK\\n\x60\x60\x60aiwork-findings\\n'+json.dumps(dict(version=1,findings=[f]))+'\\n\x60\x60\x60'
body,verdict,indices=filter_report(r,'BLOCK','')
print(body+'\\n\x60\x60\x60json\\n'+json.dumps(dict(verdict=verdict,head_sha='${HEAD}',model='gpt-5-codex',family='openai',completeness='complete',**__import__('_review_publication_metadata').publication_metadata(indices)))+'\\n\x60\x60\x60')`;
  const body = execFileSync('python3', ['-c', script], {cwd: new URL('..', import.meta.url), encoding:'utf8'});
  assert.deepEqual(conclusionLines(body), ['PASS']);
  assert.equal(parseReviewBlock(body).value.verdict, 'PASS');
  const reviews = twoFamilies();
  reviews[0].body = body;
  const result = decide(facts({reviews}), downgradePolicy);
  assert.equal(result.conclusion, 'success', result.summary);
  assert.equal(result.direct_merge.ok, false, result.summary);
});

test('修改唯一机器人定义时发布改级守卫同步识别新账号', async () => {
  const source = read('../gate/decide.mjs');
  const original = 'r.login === policy.reviewer_bot && r.type === "Bot"';
  assert.ok(source.includes(original));
  const mutated = source.replace(original,
    '(r.login === policy.reviewer_bot || r.login === "replacement-review[bot]") && r.type === "Bot"')
    .replace(/from "(\.\/[^"\n]+)"/g, (_, path) => `from ${JSON.stringify(new URL('../gate/' + path.slice(2), import.meta.url).href)}`);
  const {decide: changedDecide} = await import('data:text/javascript;base64,' + Buffer.from(mutated).toString('base64'));
  const reviews = twoFamilies();
  reviews[0].login = 'replacement-review[bot]';
  const field = JSON.parse(read('../bin/_review_publication_schema.json')).field;
  reviews[0].body = review({[field]:[0]}).body;
  const result = changedDecide(facts({reviews}), downgradePolicy);
  assert.equal(result.conclusion, 'success', result.summary);
  assert.equal(result.direct_merge.ok, false, result.summary);
});

test('真实空格路径起因保留P1，内联围栏名不丢发布正文', async () => {
  const {execFileSync} = await import('node:child_process');
  const script = `import sys,json,subprocess,tempfile
from pathlib import Path
sys.path.insert(0,'bin')
from _review_publication_filter import filter_report
with tempfile.TemporaryDirectory() as directory:
 root=Path(directory)
 def git(*args): return subprocess.check_output(['git','-C',directory,*args],text=True)
 git('init','-q');git('config','user.name','Test');git('config','user.email','test@example.invalid')
 for name in ['my file.py','quote" file.py','tab\\t file.py']:
  (root/name).write_text('context\\nold\\n')
 git('add','.');git('commit','-qm','base')
 for name in ['my file.py','quote" file.py','tab\\t file.py']:
  (root/name).write_text('context\\nnew\\n')
 git('add','.')
 git('commit','-qm','change')
 from _leg_session import collect_review_diff
 _,diff,changes=collect_review_diff(root,'HEAD~','HEAD')
 for name in ['my file.py','quote" file.py','tab\\t file.py']:
  f=dict(severity='P1',location=dict(path=name,line_start=2,line_end=2),trigger='t',rule='r',cause=dict(kind='new_lines',path=name,line_start=2,line_end=2))
  # Tabs are forbidden by neither the location contract nor Git quoting.
  r='Conclusion: BLOCK\\n\x60\x60\x60aiwork-findings\\n'+json.dumps(dict(version=1,findings=[f]))+'\\n\x60\x60\x60'
  assert filter_report(r,'BLOCK',diff,changes)[1]=='BLOCK', name
f.pop('cause')
prose='内联提及 \x60\x60\x60aiwork-findings 后还有完整分析和证据'
r=prose+'\\nConclusion: BLOCK\\n\x60\x60\x60aiwork-findings\\n'+json.dumps(dict(version=1,findings=[f]))+'\\n\x60\x60\x60'
body,verdict,indices=filter_report(r,'BLOCK','')
assert prose in body,body
assert verdict=='PASS'
`;
  execFileSync('python3', ['-c', script], {cwd:new URL('..',import.meta.url),encoding:'utf8'});
});

test('正文内联围栏名后的分析在改级发布时完整保留', async () => {
  const {execFileSync} = await import('node:child_process');
  execFileSync('python3', ['-c', `import sys,json
sys.path.insert(0,'bin')
from _review_publication_filter import filter_report
f=dict(severity='P1',location=dict(path='a',line_start=1,line_end=1),trigger='t',rule='r')
prose='提及 \x60\x60\x60aiwork-findings 之后的分析必须保留'
r=prose+'\\nConclusion: BLOCK\\n\x60\x60\x60aiwork-findings\\n'+json.dumps(dict(version=1,findings=[f]))+'\\n\x60\x60\x60'
body,verdict,indices=filter_report(r,'BLOCK','')
assert prose in body,body
assert verdict=='PASS'
`], {cwd:new URL('..',import.meta.url),encoding:'utf8'});
});

test('权威Git清单驱动发布核对并覆盖无行号起因与复制参数变更', async () => {
  const {execFileSync} = await import('node:child_process');
  execFileSync('python3', ['-c', `import sys,json,tempfile,subprocess,types
from pathlib import Path
sys.path.insert(0,'bin')
import _leg_session as session
from _review_publication_filter import filter_report
with tempfile.TemporaryDirectory() as directory:
 root=Path(directory)
 def git(*args): return subprocess.check_output(['git','-C',directory,*args],text=True)
 git('init','-q');git('config','user.name','Test');git('config','user.email','test@example.invalid')
 names=['my file.py','引号"路径.py','a/x.py','b/y.py']
 for name in names+['rename-old','source.py','mode']:
  (root/name).parent.mkdir(parents=True,exist_ok=True);(root/name).write_text(name+'\\nold\\n')
 (root/'binary').write_bytes(b'\\0old')
 git('add','.');git('commit','-qm','base');base=git('rev-parse','HEAD').strip()
 for name in names:(root/name).write_text(name+'\\nnew\\n')
 (root/'source.py').write_text('source.py\\nold\\nextra\\n')
 (root/'copied.py').write_text('source.py\\nold\\n')
 (root/'binary').write_bytes(b'\\0new');(root/'mode').chmod(0o755)
 git('mv','rename-old','rename-new');git('add','.');git('commit','-qm','change')
 git('config','diff.noprefix','true');git('config','core.quotePath','false')
 source=Path('bin/_leg_session.py').read_text()
 assert 'spec = ["--find-renames", merge_base, head]' in source
 changed=types.ModuleType('session_copy_test');changed.__file__=str(Path('bin/_leg_session.py').resolve());sys.modules[changed.__name__]=changed
 exec(compile(source.replace('spec = ["--find-renames", merge_base, head]', 'spec = ["--find-renames", "--find-copies", merge_base, head]'),changed.__file__,'exec'),changed.__dict__)
 files,diff,changes=changed.collect_review_diff(root,base,'HEAD')
 assert any(c.status=='C' and c.path=='copied.py' for c in changes),changes
 def check(cause,expected='BLOCK',text=diff,rows=changes):
  f=dict(severity='P1',location=dict(path='mode',line_start=1,line_end=1),trigger='t',rule='r',cause=cause)
  r='Conclusion: BLOCK\\n\x60\x60\x60aiwork-findings\\n'+json.dumps(dict(version=1,findings=[f]))+'\\n\x60\x60\x60'
  body,verdict,indices=filter_report(r,'BLOCK',text,rows)
  assert verdict==expected,(cause,verdict,body)
  return body
 for name in names:check(dict(kind='new_lines',path=name,line_start=2,line_end=2))
 check(dict(kind='renamed_file',path='rename-new',old_path='rename-old'))
 check(dict(kind='added_file',path='copied.py'))
 check(dict(kind='new_lines',path='copied.py',line_start=1,line_end=1))
 for name in ['binary','mode']:check(dict(kind='modified_file',path=name))
 check(dict(kind='modified_file',path='missing'),'PASS')
 check(dict(kind='modified_file',path='my file.py'),'PASS')
 check(dict(kind='new_lines',path='my file.py',line_start=1,line_end=1),'PASS')
 body=check(dict(kind='modified_file',path='mode'),text=diff+'\\ndiff --git unexpected\\n')
 assert '清单读不出，没核对' in body
`], {cwd:new URL('..',import.meta.url),encoding:'utf8'});
});

test('引用发布改级标题或标记不阻止普通PR直接合并', () => {
  for (const quote of [
    '引用：## 未指明本单起因、已按 P2 发布',
    '> ## 未指明本单起因、已按 P2 发布',
    '> ```publisher-field-example\n> {"version":1,"downgraded":[0]}\n> ```',
    '````text\n```publisher-field-example\n{"version":1,"downgraded":[0]}\n```\n````',
  ]) {
    const reviews = twoFamilies();
    reviews[0].body += '\n' + quote;
    assert.equal(decide(facts({reviews}), downgradePolicy).direct_merge.ok, true, quote);
  }
});

test('真发布链的结论块改级字段不受评审Markdown影响', async () => {
  const {execFileSync} = await import('node:child_process');
  const script = `import sys,json,importlib.machinery,importlib.util
sys.path.insert(0,'bin')
from _review_publication_filter import filter_report
loader=importlib.machinery.SourceFileLoader('publication_test','bin/review-pr')
spec=importlib.util.spec_from_loader(loader.name,loader);publisher=importlib.util.module_from_spec(spec);loader.exec_module(publisher)
task=publisher.task_text(1,dict(head=dict(sha='a'*40,ref='feature'),base=dict(sha='b'*40,ref='main')),'c'*40,['new'],'diff','rules','risks',rules_sha='d'*40,repository='owner/repo',changes=[publisher.Change('R','new','old',1,1)],ci='CI')
assert '\"old\" → \"new\"' in task,task
results=[]
for prose in ['analysis','\x60\x60\x60\\nanalysis','~~~\\nanalysis','quote ## 未指明本单起因、已按 P2 发布 and downgraded_findings','\x60\x60\x60json\\n{ "downgraded_findings":[99] }\\n\x60\x60\x60']:
 for downgraded in [False,True]:
  items=[dict(severity='P1',location=dict(path='a',line_start=1,line_end=1),trigger='t',rule='r')] if downgraded else []
  report=prose+'\\nConclusion: '+('BLOCK' if downgraded else 'PASS')+'\\n\x60\x60\x60aiwork-findings\\n'+json.dumps(dict(version=1,findings=items))+'\\n\x60\x60\x60'
  filtered,verdict,indices=filter_report(report,'BLOCK' if downgraded else 'PASS','')
  block=dict(verdict=verdict,head_sha='${HEAD}',model='gpt-5-codex',family='openai',completeness='complete')
  body=publisher.build_body('test','gpt-5-codex',filtered,block,downgraded=indices)
  results.append(dict(body=body,downgraded=downgraded))
print(json.dumps(results))`;
  const results = JSON.parse(execFileSync('python3',['-c',script],{cwd:new URL('..',import.meta.url),encoding:'utf8'}));
  for (const item of results) {
    const reviews = twoFamilies();
    reviews[0].body = item.body;
    const result = decide(facts({reviews}), downgradePolicy);
    assert.equal(result.conclusion,'success',result.summary);
    assert.equal(result.direct_merge.ok,!item.downgraded,item.body);
  }
});

test('改名起因两种路径均认，CAUSES新增未实现种类会报错', async () => {
  const {execFileSync} = await import('node:child_process');
  execFileSync('python3',['-c',`import sys,hashlib
sys.path.insert(0,'bin')
from _leg_session import Change
from _review_findings import CAUSES
from _review_publication_filter import changed_locations,cause_in_diff
text='diff --git a/old b/new\\n--- a/old\\n+++ b/new\\n@@ -1,3 +1,3 @@\\n keep\\n-old\\n+new\\n keep\\n'
change=Change('R','new','old',1,1,hashlib.sha256(text.encode()).hexdigest())
files=changed_locations(text,[change])
for kind in ['old_lines','new_lines']:
 for path in ['old','new']:
  assert cause_in_diff(dict(kind=kind,path=path,line_start=2,line_end=2),files),(kind,path)
from _review_publication_metadata import publication_metadata
for invalid in [None,False,0,'',{},[0,0],[-1],[0.5],[True],['0'],[9007199254740992]]:
 try: publication_metadata(invalid)
 except ValueError: pass
 else: raise AssertionError(invalid)
CAUSES['future_kind']=('new kind',dict(path='path'))
try: cause_in_diff(dict(kind='future_kind',path='new'),files)
except (ValueError,AssertionError): pass
else: raise AssertionError('new unimplemented kind silently accepted or downgraded')
`],{cwd:new URL('..',import.meta.url),encoding:'utf8'});
});

test('改级字段非法时宁挡不放，缺省旧记录与合法空数组兼容', () => {
  const {field} = JSON.parse(read('../bin/_review_publication_schema.json'));
  for (const value of [null, false, 0, '', {}, [0,0], [-1], [0.5], [true], ['0'], [Number.MAX_SAFE_INTEGER+1]]) {
    const reviews=twoFamilies();
    reviews[0]=review({[field]:value});
    const result=decide(facts({reviews}),downgradePolicy);
    assert.equal(result.conclusion,'success',result.summary);
    assert.equal(result.direct_merge.ok,false,JSON.stringify(value));
  }
  for (const value of [undefined, []]) {
    const reviews=twoFamilies();reviews[0]=review({[field]:value});
    assert.equal(decide(facts({reviews}),downgradePolicy).direct_merge.ok,true);
  }
});
