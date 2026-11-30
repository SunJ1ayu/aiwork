import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { reviewPlan, validateReviewPolicy } from '../gate/review-plan.mjs';
import { decide } from '../gate/decide.mjs';
import { validatePolicy } from '../gate/run.mjs';
const policy = JSON.parse(readFileSync(new URL('../.aiwork/policy.json', import.meta.url)));
const head = 'a'.repeat(40);
const review = (family, id = 1) => ({id, login:policy.reviewer_bot, type:'Bot', state:'COMMENTED', commit_id:head,
  submitted_at:'2026-11-10T00:00:00Z', body:'```json\n'+JSON.stringify({verdict:'PASS',head_sha:head,model:family+'-test',family,completeness:'complete'})+'\n```'});
const facts = (families, files=['bin/subcodex']) => ({pr:{number:1,state:'open',head_sha:head},files,
  ci:{state:'success'},pushes:{covers_head:true,actors:['aiwork-build-codex[bot]']},
  reviews:[...families.map((f,i)=>review(f,i+1)),{id:99,login:policy.owner,type:'User',state:'APPROVED',commit_id:head,submitted_at:'2026-11-10T01:00:00Z',body:''}]});
test('tiers use main policy: ordinary documents, code, judging documents, isolation', () => {
  for (const [files,tier,target,minimum] of [
    [['README.md'],'documentation',1,1], [['docs/linux-vm.md'],'documentation',1,1],
    [['bin/tool'],'code',2,1], [['workflow/CLAUDE.md'],'code',2,1],
    [['README.md','bin/tool'],'code',2,1], [['bin/subcodex'],'high',3,2],
    [['bin/_paths.py'],'high',3,2], [['bin/_kimi_preflight.py'],'high',3,2],
    [['bin/_review-workspace.sh'],'high',3,2], [[], 'code',2,1],
  ]) {
    const p=reviewPlan(files,policy);
    assert.deepEqual([p.tier,p.target,p.minimum],[tier,target,minimum],files.join(','));
  }
});
test('high minimum is independent of target and cannot be filled by duplicate family', () => {
  assert.equal(decide(facts(['deepseek']),policy).conclusion,'failure');
  assert.equal(decide(facts(['deepseek','deepseek']),policy).conclusion,'failure');
  assert.equal(decide(facts(['deepseek','moonshot']),policy).conclusion,'success');
  const r=decide(facts(['deepseek','moonshot']),policy);
  assert.match(r.summary,/目标.*3/);
  assert.match(r.summary,/底线.*2/);
});
test('shared policy changes affect both plan and gate, not just a hardcoded count', () => {
  const p=structuredClone(policy); p.high_min_families=3; p.review_dispatch.targets.high=4;
  assert.deepEqual([reviewPlan(['bin/subcodex'],p).target,reviewPlan(['bin/subcodex'],p).minimum],[4,3]);
  assert.equal(decide(facts(['deepseek','moonshot']),p).conclusion,'failure');
  assert.equal(decide(facts(['deepseek','moonshot','xiaomi']),p).conclusion,'success');
});
test('invalid targets and dispatch orders fail closed; legacy projects retain their gate', () => {
  validatePolicy(policy);
  for (const mutate of [
    p=>p.review_dispatch.minimum_families=0,
    p=>p.review_dispatch.targets.high=1,
    p=>p.review_dispatch.targets.code=0,
    p=>p.review_dispatch.targets.documentation=1.5,
    p=>p.review_dispatch.candidates.push(p.review_dispatch.candidates[0]),
    p=>p.review_dispatch.candidates=['../subcodex'],
    p=>p.review_dispatch.documentation_paths=[''],
    p=>p.review_dispatch.selection='fixed',
    p=>p.review_dispatch.high_only=[],
    p=>p.review_dispatch.order=[],
  ]) {const p=structuredClone(policy); mutate(p); assert.throws(()=>validatePolicy(p));}
  const old=structuredClone(policy); delete old.review_dispatch;
  validatePolicy(old); assert.equal(validateReviewPolicy(old),undefined);
  assert.equal(reviewPlan(['anything'],old).minimum,1);
  assert.equal(decide(facts(['deepseek','moonshot']),old).conclusion,'success');
});

test('G3 bottom line also comes from the shared policy', () => {
  const p=structuredClone(policy); p.review_dispatch.minimum_families=2;
  p.review_dispatch.targets.documentation=2;
  const plan=reviewPlan(['README.md'],p);
  assert.equal(plan.minimum,2);
  assert.equal(decide(facts(['deepseek'],['README.md']),p).conclusion,'failure');
  assert.equal(decide(facts(['deepseek','moonshot'],['README.md']),p).conclusion,'success');
});

test('关卡只把当前 head 上有效、完整、独立的评审计为已交卷', () => {
  const block=review('deepseek');block.body=block.body.replace('"verdict":"PASS"','"verdict":"BLOCK"');
  const cases=[
    [block,['deepseek']],
    [{...block,body:block.body.replace('"BLOCK"','"NEEDS_MORE_INFO"')},['deepseek']],
    [{...block,body:block.body.replace('"complete"','"partial"')},[]],
    [{...block,commit_id:'b'.repeat(40)},[]],
    [{...block,body:block.body.replace(head,'b'.repeat(40))},[]],
    [{...block,edited_at:'2026-11-10T02:00:00Z'},[]],
    [{...block,state:'DISMISSED'},[]],
    [{...block,body:'unreadable'},[]],
    [{...review('deepseek'),body:review('deepseek').body+'\nConclusion: BLOCK'},[]],
    [{...block,body:block.body.replace('"deepseek"','"openai"')},[]],
  ];
  for (const [record,expected] of cases) {
    const result=decide({...facts([]),reviews:[record]},policy);
    assert.deepEqual(result.review_state.reviewed_families,expected);
    assert.equal(result.review_state.minimum_met,false);
  }
});

test('every tier offers the entire randomized candidate pool', () => {
  for (const files of [['README.md'], ['bin/tool'], ['bin/subcodex']]) {
    const plan = reviewPlan(files, policy);
    assert.deepEqual(plan.order, policy.review_dispatch.candidates);
    assert.equal(plan.selection, 'random');
  }
});

test('「还差几家」按合格 PASS 算：交卷占满目标位、合格 PASS 不够仍要补派', () => {
  // #242 第 3 条：缺口按已交卷家数算时，BLOCK / 需要更多信息占满目标位后
  // review-pr --auto 一家也不派；按合格 PASS 算后仍能补派到目标家数。
  const block = review('deepseek', 1);
  block.body = block.body.replace('"verdict":"PASS"', '"verdict":"BLOCK"');
  const nmi = review('moonshot', 2);
  nmi.body = nmi.body.replace('"verdict":"PASS"', '"verdict":"NEEDS_MORE_INFO"');
  const filled = decide({ ...facts([], ['bin/tool']), reviews: [block, nmi] }, policy).review_state;
  assert.deepEqual([...filled.reviewed_families].sort(), ['deepseek', 'moonshot'], '两家都算已交卷');
  assert.equal(filled.missing_target, 2, '交卷占满 code 目标位，但合格 PASS 是 0 家');
  assert.equal(filled.target_met, false);
  const half = decide({ ...facts([], ['bin/tool']), reviews: [review('deepseek', 1), nmi] }, policy).review_state;
  assert.deepEqual([...half.reviewed_families].sort(), ['deepseek', 'moonshot']);
  assert.equal(half.missing_target, 1, '一家合格 PASS、一家交卷不算凑齐目标');
  assert.equal(half.target_met, false);
  const done = decide({ ...facts([], ['bin/tool']), reviews: [review('deepseek', 1), review('moonshot', 2)] }, policy).review_state;
  assert.equal(done.missing_target, 0);
  assert.equal(done.target_met, true);
});

test('restored Codex candidate is available in every tier and remains independent of builders', () => {
  for (const files of [['README.md'], ['bin/tool'], ['bin/subcodex']]) {
    assert.ok(reviewPlan(files, policy).order.includes('subcodex'),
      `Codex missing from ${files.join(',')} candidate pool`);
    for (const [login, builder] of Object.entries(policy.builders)) {
      const input = facts(['openai'], files);
      input.pushes.actors = [login];
      const state = decide(input, policy).review_state;
      const ownFamily = builder.family === 'openai';
      assert.equal(state.excluded.includes('openai'), ownFamily, login);
      assert.equal(state.reviewed_families.includes('openai'), !ownFamily, login);
    }
  }
});
