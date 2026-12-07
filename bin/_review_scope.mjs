// 复用关卡的读取与去重，不另定义哪些汇总记录可信。
import { readFileSync } from 'node:fs';
import { pathToFileURL } from 'node:url';
import { collectReviews } from '../gate/collect.mjs';
import { fencedBlocks, readSummaryRecords, reviewRecordOrder } from '../gate/decide.mjs';
import { githubClient } from '../gate/github.mjs';

export function selectPreviousReview(reviews, config, head) {
  if (!config?.summary_account) return { reason: '项目未登记汇总账号' };
  const read = readSummaryRecords(reviews, config);
  if (read.unclear) return { reason: `上一轮汇总读不清：${read.unclear.why}` };
  const previous = read.records.filter(r => r.value.next_step === '照单修' && r.value.head_sha !== head)
    .sort(reviewRecordOrder).at(-1);
  if (!previous) return { reason: '没有更早的照单修记录' };
  // 清单格式只在 summary skill 定义；其余修改单正文和各腿报告绝不交给腿。
  const blocks = fencedBlocks(previous.task, 'aiwork-summary-p1');
  let value;
  try { value = blocks.length === 1 && blocks[0].valid && JSON.parse(blocks[0].json); } catch {}
  if (!value || Object.keys(value).join(',') !== 'p1' || !Array.isArray(value.p1) || !value.p1.length ||
      !value.p1.every(p => p && Object.keys(p).sort().join(',') === 'id,location,problem' &&
        Object.values(p).every(v => typeof v === 'string' && v.trim())) ||
      new Set(value.p1.map(p => p.id)).size !== value.p1.length) {
    return { reason: `上一轮汇总 #${previous.id} 的 P1 清单读不到或读不清` };
  }
  const { task, key, ...record } = previous;
  return { record, p1: value.p1 };
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  try {
    const { repository, number, config, head } = JSON.parse(readFileSync(0, 'utf8'));
    const api = githubClient().reader(process.env.GH_TOKEN);
    const reviews = await collectReviews(api, repository, number);
    process.stdout.write(JSON.stringify(selectPreviousReview(reviews, config, head)));
  } catch {
    // 不将供应商报错、正文或凭证带进任务书。
    process.stdout.write(JSON.stringify({ reason: '上一轮汇总记录或改写事实读取失败' }));
  }
}
