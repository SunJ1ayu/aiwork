#!/usr/bin/env node
// Advisory only. Privacy enforcement lives in the pre-push hook and the
// gh-app-token write-token gate, not here.
import { execFileSync } from 'node:child_process';
import { reviewPlan } from '../gate/review-plan.mjs';

try {
  const [remote, head, previous] = process.argv.slice(2);
  if (!remote || !/^[a-f0-9]{40,64}$/.test(head ?? '') ||
      !/^[a-f0-9]{40,64}$/.test(previous ?? '')) throw new Error('推送参数不完整');
  let step = '';
  const git = (...args) => {
    try {
      return execFileSync('git', args, { encoding: 'utf8', timeout: 15000,
        maxBuffer: 16 * 1024 * 1024, stdio: ['ignore', 'pipe', 'pipe'] });
    } catch {
      // Git diagnostics may contain credentials or private remote URLs.
      throw new Error(step);
    }
  };
  step = '无法读取远端 main';
  const main = git('ls-remote', '--exit-code', remote, 'refs/heads/main').split(/\s/)[0];
  if (!/^[a-f0-9]{40,64}$/.test(main)) throw new Error(step);
  step = '无法获取远端 main 提交';
  git('fetch', '--no-tags', '--no-write-fetch-head', remote, main);
  step = '无法读取 main 的策略';
  const policy = JSON.parse(git('show', `${main}:.aiwork/policy.json`));
  const filesAt = oid => {
    step = '无法计算相对 main 的改动';
    const base = git('merge-base', main, oid).trim();
    return git('diff', '--name-only', '--no-renames', '-z', base, oid).split('\0').filter(Boolean);
  };
  const files = filesAt(head);
  const after = reviewPlan(files, policy).tier;
  if (/^0+$/.test(previous)) {
    console.log(`评审档位：首次推送：${after}`);
  } else {
    step = '无法获取推送前远端 head';
    try { git('cat-file', '-e', `${previous}^{commit}`); }
    catch { git('fetch', '--no-tags', '--no-write-fetch-head', remote, previous); }
    const before = reviewPlan(filesAt(previous), policy).tier;
    const tiers = ['documentation', 'code', 'high'];
    if (tiers.indexOf(after) > tiers.indexOf(before)) {
      // Ask the shared classifier which individual paths cross the old tier.
      const causes = files.filter(file => tiers.indexOf(reviewPlan([file], policy).tier) > tiers.indexOf(before));
      console.log(`评审档位升级：${before} → ${after}；触发文件：${causes.map(file => JSON.stringify(file)).join('、')}`);
    } else {
      console.log(`评审当前档位：${after}（推送前：${before}）`);
    }
  }
} catch (error) {
  console.log(`评审档位：这次判断不了（${error instanceof SyntaxError ? 'main 策略不是有效 JSON' : error.message}）；仅提示，不影响推送。`);
}
