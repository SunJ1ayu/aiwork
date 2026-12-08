// 复用关卡的读取与去重，不另定义哪些汇总记录可信。
import { readFileSync } from 'node:fs';
import { pathToFileURL } from 'node:url';
import { collectReviews } from '../gate/collect.mjs';
import { selectPreviousReview } from '../gate/decide.mjs';
import { githubClient } from '../gate/github.mjs';

export { selectPreviousReview };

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
