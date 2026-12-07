import { branchHistory } from "./branch-history.mjs";
import { proveSynchronizations } from "./synchronize.mjs";
import { MERGE_BINDING_CHECK, bindingIdentity, retainsAuthorization, isMergeRequester } from "./merge-request.mjs";

// aiwork 放行关卡的收集部分:从 GitHub API 读判定要的事实。只读,不执行、不检出 PR 的代码。
// G8 失败即拒:任何一次请求出错、分页没取完、条数对不上,都抛错,由 run.mjs 判 failure。

const MAX_PAGES = 30;

// api:{ get(path) → JSON, getPage(pathOrUrl) → { data, next }, graphql(query, variables) → data };真实实现在 main.mjs,测试里用替身。
// 响应自带 total_count 的(如 workflow_runs),取到的条数必须等于它:少一条可能正好是最新那次失败的运行。
export async function paginate(api, path, key) {
  const out = [];
  let url = path;
  let expected = null;
  for (let page = 0; page < MAX_PAGES; page++) {
    const { data, next } = await api.getPage(url);
    const items = key ? data?.[key] : data;
    if (!Array.isArray(items)) throw new Error(`${path}:第 ${page + 1} 页不是列表`);
    if (key && page === 0 && Number.isInteger(data.total_count)) expected = data.total_count;
    out.push(...items);
    if (!next) {
      if (expected !== null && out.length !== expected) {
        throw new Error(`${path}:条数对不上,取到 ${out.length} 条,接口说有 ${expected} 条`);
      }
      return out;
    }
    url = next;
  }
  throw new Error(`${path}:超过 ${MAX_PAGES} 页还没取完`);
}

function stripRef(workflowPath) {
  return String(workflowPath ?? "").replace(/@.*$/, "");
}

// main 基线与 PR 共用工作流/SHA 匹配及重跑排序；main 基线不作 PR 归属判断。
export function orderedCiRuns(runs, headSha, policy) {
  return runs
    .filter((r) => stripRef(r.path) === policy.ci.workflow_path && r.head_sha === headSha)
    // 同一 PR 重跑沿用运行号，按开始时间挑，时间相同再按运行号挑。
    .sort((a, b) => String(b.run_started_at ?? "").localeCompare(String(a.run_started_at ?? "")) || b.id - a.id);
}

// 同一个提交可能同时是别的 PR 的 head(基线不同,合并结果就不同):只认明确关联到本 PR 的那次运行。
export function selectCiRun(runs, headSha, policy, prNumber) {
  const ciRuns = orderedCiRuns(runs, headSha, policy);
  return { run: ciRuns.find((r) => (r.pull_requests ?? []).some((p) => p.number === prNumber)) ?? null,
           count: ciRuns.length, latest: ciRuns[0] ?? null };
}

export async function collectCi(api, repo, headSha, policy, prNumber) {
  const runs = await paginate(
    api,
    `/repos/${repo}/actions/runs?head_sha=${headSha}&event=${policy.ci.event}&per_page=100`,
    "workflow_runs",
  );
  const { run, count, latest } = selectCiRun(runs, headSha, policy, prNumber);
  if (!run) {
    // 合并后 GitHub 不再把这些运行关联到 PR,但仍要带回创建时间:
    // 派发桥给已合并的 PR 重算时靠它判断 CI 有没有测旧目标。
    const createdAt = latest?.created_at ?? null;
    return count
      ? { state: "failure", detail: `这个提交上有 ${count} 次 ci.yml 运行,但都没关联到 PR #${prNumber}`,
          ...(createdAt ? { created_at: createdAt } : {}) }
      : { state: "missing", detail: "没有 ci.yml 的运行" };
  }
  // created_at 是触发这次运行的事件的时间;重跑(re-run)沿用当时的合并提交,所以不看 run_started_at
  const at = { created_at: run.created_at ?? null };
  if (run.status !== "completed") return { state: "pending", detail: `运行 ${run.id} 状态 ${run.status}`, ...at };
  if (run.conclusion === "success") return { state: "success", detail: `运行 ${run.id}`, ...at };
  return { state: "failure", detail: `结论 ${run.conclusion}(运行 ${run.html_url ?? run.id})`, ...at };
}

// 从 PR 的事件里取两样时间:
//   · 最后一次改目标分支:改了目标,PR 的 CI 不会自己重跑(ci.yml 不订阅 edited),旧的 CI 测的是旧目标;
//   · 每条评审被撤销的时刻:评审接口只给提交时间,被撤销的评审按反对算,反对的时刻是撤销那一刻。
// 以及合并请求是谁提的:合并标签最后一次被贴上 / 撤掉的那条记录,最后一次是贴上,贴的人就是提请求的人。
export async function collectPrEvents(api, repo, prNumber, mergeLabel) {
  const events = await paginate(api, `/repos/${repo}/issues/${prNumber}/events?per_page=100`);
  const times = events.filter((e) => e.event === "base_ref_changed").map((e) => e.created_at).sort();
  const dismissedAt = new Map();
  for (const e of events) {
    if (e.event !== "review_dismissed" || e.dismissed_review?.review_id == null) continue;
    const id = e.dismissed_review.review_id;
    if (!dismissedAt.has(id) || dismissedAt.get(id) < e.created_at) dismissedAt.set(id, e.created_at);
  }
  const lastMergeLabel = events
    .filter((e) => (e.event === "labeled" || e.event === "unlabeled") && e.label?.name === mergeLabel)
    .sort((a, b) => (a.created_at === b.created_at ? a.id - b.id : a.created_at < b.created_at ? -1 : 1))
    .at(-1);
  const mergeLabelBy = lastMergeLabel?.event === "labeled" ? lastMergeLabel.actor?.login ?? null : null;
  return { base_changed_at: times.at(-1) ?? null, dismissedAt, mergeLabelBy };
}

// 每条评审发出之后有没有被改写过、何时改写(REST 不给,只有 GraphQL 的 lastEditedAt 有)。
// 评审机器人的结论写在正文里:正文被改写过,就不再是它当时写下的结论(有写权限的人也可能改别人的评审)。
const REVIEW_EDITS = `query($owner: String!, $name: String!, $number: Int!, $after: String) {
  repository(owner: $owner, name: $name) { pullRequest(number: $number) { reviews(first: 100, after: $after) {
    totalCount pageInfo { hasNextPage endCursor } nodes { databaseId submittedAt lastEditedAt } } } } }`;

export async function collectReviewEdits(api, repo, prNumber) {
  const [owner, name] = repo.split("/");
  const seen = new Set();
  const editedAt = new Map();
  let after = null;
  for (let page = 0; page < MAX_PAGES; page++) {
    const conn = (await api.graphql(REVIEW_EDITS, { owner, name, number: prNumber, after }))?.repository?.pullRequest?.reviews;
    if (!conn || !Array.isArray(conn.nodes)) throw new Error(`PR #${prNumber} 的评审改写记录读不出`);
    for (const n of conn.nodes) {
      seen.add(n.databaseId);
      if (n.submittedAt && n.lastEditedAt && n.lastEditedAt > n.submittedAt) editedAt.set(n.databaseId, n.lastEditedAt);
    }
    if (!conn.pageInfo?.hasNextPage) {
      if (seen.size !== conn.totalCount) throw new Error(`PR #${prNumber} 的评审改写记录条数对不上,取到 ${seen.size} 条,接口说有 ${conn.totalCount} 条`);
      return { seen, editedAt };
    }
    after = conn.pageInfo.endCursor;
  }
  throw new Error(`PR #${prNumber} 的评审改写记录超过 ${MAX_PAGES} 页还没取完`);
}

// 读取分支活动；分类、排序与生命周期边界见 branch-history.mjs。
export async function collectPushes(api, repo, headRef, headSha, includeActivities = false) {
  const acts = await paginate(
    api,
    `/repos/${repo}/activity?ref=${encodeURIComponent(`refs/heads/${headRef}`)}&direction=desc&per_page=100`,
  );
  const history = branchHistory(acts);
  const { pushes } = history;
  return {
    covers_head: pushes.some((a) => a.after === headSha),
    actors: pushes.map((a) => a.actor?.login ?? "(已注销账号)"),
    ...(includeActivities ? { activities: pushes, history } : {}),
  };
}

// 评审正文和改写事实由关卡、复审入口共用；读取失败不把未知当成未改写。
export async function collectReviews(api, repo, prNumber) {
  const reviews = (await paginate(api, `/repos/${repo}/pulls/${prNumber}/reviews?per_page=100`)).map((r) => ({
    id: r.id,
    login: r.user?.login ?? null,
    type: r.user?.type ?? null,
    state: r.state,
    commit_id: r.commit_id,
    body: r.body ?? "",
    submitted_at: r.submitted_at ?? "",
  }));

  const edits = await collectReviewEdits(api, repo, prNumber);
  for (const r of reviews) {
    if (!edits.seen.has(r.id)) throw new Error(`评审 #${r.id}(${r.login})在改写记录里找不到`);
    r.edited_at = edits.editedAt.get(r.id) ?? null;
  }

  return reviews;
}

export async function collect(api, repo, prNumber, policy, bindingApi = api) {
  const pr = await api.get(`/repos/${repo}/pulls/${prNumber}`);
  const headSha = pr.head.sha;

  const fileEntries = await paginate(api, `/repos/${repo}/pulls/${prNumber}/files?per_page=100`);
  if (fileEntries.length !== pr.changed_files) {
    throw new Error(`改动文件取到 ${fileEntries.length} 个,PR 说有 ${pr.changed_files} 个`);
  }
  const files = [...new Set(fileEntries.flatMap((f) => [f.filename, f.previous_filename].filter(Boolean)))];

  const reviews = await collectReviews(api, repo, prNumber);
  const ci = await collectCi(api, repo, headSha, policy, pr.number);
  const { base_changed_at, dismissedAt, mergeLabelBy } = await collectPrEvents(api, repo, pr.number, policy.merge_label);
  for (const r of reviews) {
    r.dismissed_at = r.state === "DISMISSED" ? dismissedAt.get(r.id) ?? null : null;
    if (r.state === "DISMISSED" && !r.dismissed_at) throw new Error(`评审 #${r.id}(${r.login})被撤销,但 PR 事件里找不到撤销时间`);
  }

  const sameRepo = pr.head.repo?.full_name === repo;
  const pushes = sameRepo
    ? await collectPushes(api, repo, pr.head.ref, headSha, true)
    : { covers_head: false, actors: [] };

  const sync = sameRepo ? await proveSynchronizations(api, bindingApi, repo, pr, policy, pushes.activities, files) : {proven:new Map(),current:null};
  if (sameRepo) {
    pushes.actors = pushes.activities.filter(a => !sync.proven.has(a.id)).map(a => a.actor?.login ?? "(已注销账号)");
  }
  let synchronization = sync.reason ? {review_heads:[],note:sync.reason} : null;
  if (sync.current) {
    const v=sync.current;
    const advanced=v.base_advanced ? `（写下意向后 main 又前进到 ${v.base.slice(0,7)}，已按实际合并基准核实）` : '';
    const note=v.tree_complete === false
      ? `无法完整比对关卡同步前后的 Git tree（接口截断），不能证明 PR 自身改动未变，须按当前 head 重新评审，再按当时的合并路径继续${advanced}。`
      : !v.unchanged
        ? `关卡同步后 PR 自身改动发生变化，须重新评审，再按当时的合并路径继续${advanced}。`
        : v.retains
          ? `沿用提交 ${v.review_heads.join("、")} 的评审：关卡自动干净同步，main 新提交未碰本单文件${advanced}。`
          : v.truncated
            ? `关卡自动干净同步，但同步意向超长被截断，无法确认是否碰了本单文件，须重新评审，再按当时的合并路径继续${advanced}。`
            : v.overlap_unknown
              ? `关卡自动干净同步，但 main 有提交的文件列表可能被接口截断，无法确认是否碰了本单文件，须重新评审，再按当时的合并路径继续${advanced}。`
              : `关卡自动干净同步，但 main 碰了本单文件（${v.overlap.join("、")}），须重新评审，再按当时的合并路径继续${advanced}。`;
    synchronization={review_heads:v.review_heads,note};
  }
  let mergeRequest = null;
  if ((pr.labels ?? []).some(l => l.name === policy.merge_label)) {
    let bound = false;
    let key = null;
    let reason = null;
    if (!isMergeRequester(mergeLabelBy, policy)) {
      reason = mergeLabelBy ? `合并请求是 ${mergeLabelBy} 提的，不算数(只认业主和 merge_requesters)。`
        : '合并标签在历史中找不到有效申请人，不合并。';
    } else if (!sameRepo) {
      reason = '叉库 PR 不支持自动合并，请人工处理。';
    } else {
      const records = await paginate(bindingApi,
        `/repos/${repo}/commits/${headSha}/check-runs?check_name=${MERGE_BINDING_CHECK}&filter=all&per_page=100`, "check_runs");
      const candidates = records.filter(r => r.name === MERGE_BINDING_CHECK && r.app?.id === policy.gate_app_id &&
        r.head_sha === headSha && r.status === 'completed' && r.conclusion === 'neutral').map(r => r.external_id);
      if (sync.current?.retains === true) candidates.push(sync.current.binding);
      for (const candidate of candidates) {
        const source = bindingIdentity(candidate, pr.number, policy.merge_label, policy);
        if (source && retainsAuthorization(pushes.history, headSha, source, sync.proven)) {
          key = candidate; bound = true; break;
        }
      }
      if (!bound) reason = candidates.some(k => bindingIdentity(k, pr.number, policy.merge_label, policy))
        ? '分支活动不能证明授权提交连续保留（可能换走后回到旧提交或记录不完整），不合并；要重新贴标签，仍无法证明时请人工处理。'
        : '合并标签不对应当前提交：没有可信授权记录，要摘掉重贴。';
    }
    mergeRequest = { by: mergeLabelBy, bound, key, reason };
  }

  delete pushes.activities;
  delete pushes.history;
  return {
    pr: {
      number: pr.number, state: pr.state, draft: pr.draft === true,
      merged: pr.merged === true, merged_by: pr.merged_by?.login ?? null,
      head_sha: headSha, base_ref: pr.base?.ref,
    },
    files,
    reviews,
    ci,
    base_changed_at,
    pushes,
    // 申请人、提交授权和连续性共用这一份事实。
    merge_request: mergeRequest,
    ...(synchronization ? {synchronization} : {}),
  };
}
