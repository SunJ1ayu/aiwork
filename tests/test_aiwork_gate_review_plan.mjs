import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { reviewPlan, validateReviewPolicy } from '../gate/review-plan.mjs';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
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

const summary = (sha, step, hasP1, id) => ({id, login:policy.modification_rounds.summary_account,
  type:'User',state:'COMMENTED',commit_id:sha,submitted_at:`2026-11-10T00:00:${id}Z`,
  body:'```aiwork-summary\n'+JSON.stringify({head_sha:sha,next_step:step,has_p1:hasP1})+'\n```'+
    (step==='照单修'?'\n修改单\n```aiwork-summary-p1\n'+JSON.stringify({p1:[{id:'p1',location:'file:1',problem:'wrong'}]})+'\n```':'')});
test('兜底等待当前无 P1 汇总；首轮无 P1 不派；兜底 PASS 不凑底线',()=>{
  const f=facts(['deepseek'],['bin/tool']);
  assert.equal(decide(f,policy).review_state.fallback.required,false);
  f.reviews.push(summary('b'.repeat(40),'照单修',true,10));
  let r=decide(f,policy);
  assert.equal(r.review_state.fallback.required,true);
  assert.equal(r.review_state.fallback.ready,false);
  assert.equal(r.conclusion,'failure');
  f.reviews.push(summary(head,'合并',false,11));
  r=decide(f,policy);
  assert.equal(r.review_state.fallback.ready,true);
  const fallback=review('moonshot',20);
  fallback.body=fallback.body.replace('"completeness":"complete"','"completeness":"complete","purpose":"fallback"');
  f.reviews.push(fallback);
  r=decide(f,policy);
  assert.equal(r.review_state.fallback.done,true);
  assert.deepEqual(r.review_state.pass_families,['deepseek']);
  assert.equal(r.review_state.missing_target,1);
  assert.equal(r.conclusion,'success');
  f.reviews=f.reviews.filter(v=>v.id!==1);
  r=decide(f,policy);
  assert.equal(r.review_state.minimum_met,false);
  assert.equal(r.conclusion,'failure');
});
test('汇总读不清宁可派兜底，兜底 BLOCK 仍拦，旧 head 兜底不沿用',()=>{
  const f=facts(['deepseek','moonshot'],['bin/tool']);
  const broken=summary('b'.repeat(40),'照单修',true,10);broken.edited_at='2026-11-11T00:00:00Z';
  f.reviews.push(broken);
  assert.equal(decide(f,policy).review_state.fallback.ready,true);
  const old=review('xiaomi',20);old.commit_id='c'.repeat(40);
  old.body=old.body.replace('"completeness":"complete"','"completeness":"complete","purpose":"fallback"');
  f.reviews.push(old);f.synchronization={review_heads:[old.commit_id]};
  assert.equal(decide(f,policy).review_state.fallback.done,false);
});

test('干净同步沿用无 P1 汇总，新 head 真正续派兜底而不借旧 head 交卷',()=>{
  const f=facts(['deepseek','moonshot'],['bin/tool']);
  f.reviews.push(summary('b'.repeat(40),'照单修',true,10),summary(head,'合并',false,11));
  const fallback=review('xiaomi',20);
  fallback.body=fallback.body.replace('"completeness":"complete"','"completeness":"complete","purpose":"fallback"');
  f.reviews.push(fallback);
  assert.equal(decide(f,policy).conclusion,'success');
  const fresh='c'.repeat(40);
  f.pr.head_sha=fresh;
  f.reviews.find(r=>r.id===99).commit_id=fresh;
  f.synchronization={review_heads:[head]};
  const r=decide(f,policy);
  assert.equal(r.review_state.fallback.required,true);
  assert.equal(r.review_state.fallback.ready,true);
  assert.equal(r.review_state.fallback.done,false);
  assert.equal(r.review_state.missing_target,0);
  assert.match(r.title,/等待同一 head 的兜底/);
  // Pass the real gate state to the real dispatcher; replace only model execution.
  const script=`import json,sys
sys.path.insert(0,sys.argv[1])
from _review_dispatch import dispatch
from _review_result import leg_identity
state=json.load(sys.stdin)
calls=[]
def run(leg,model,head,*,purpose):
    calls.append(dict(leg=leg,head=head,purpose=purpose))
    state['fallback'].update(ready=False,done=True)
    return dict(ok=True)
def identify(leg):
    return leg_identity(leg,'grok-fixture' if leg=='subcursor' else None)
dispatch(lambda:state,identify,run,shuffle=lambda items:None)
dispatch(lambda:state,identify,run,shuffle=lambda items:None)
print(json.dumps(calls))`;
  const dispatched=spawnSync('python3',['-c',script,fileURLToPath(new URL('../bin/',import.meta.url))],{
    input:JSON.stringify({...r.review_state,head:fresh,policy_sha:'d'.repeat(40),gate:{}}),encoding:'utf8'});
  assert.equal(dispatched.status,0,dispatched.stderr);
  const calls=JSON.parse(dispatched.stdout);
  assert.equal(calls.length,1);
  assert.equal(calls[0].purpose,'fallback');
  assert.equal(calls[0].head,fresh);
  // Unverified source heads must never start this continuation.
  delete f.synchronization;
  assert.equal(decide(f,policy).review_state.fallback.ready,false);
  // A summary on this head takes precedence by the existing chronological record rule.
  f.synchronization={review_heads:[head]};
  f.reviews.push(summary(fresh,'交业主',true,21));
  assert.equal(decide(f,policy).review_state.fallback.ready,false);
});
test('未配置自动派评审的合法策略保持旧关卡行为，不等待兜底',()=>{
  const legacy=structuredClone(policy);delete legacy.review_dispatch;
  validatePolicy(legacy);
  const f=facts(['deepseek','moonshot'],['bin/tool']);
  f.reviews.push(summary('b'.repeat(40),'照单修',true,10),summary(head,'合并',false,11));
  const r=decide(f,legacy);
  assert.equal(r.review_state.fallback.required,false);
  assert.equal(r.review_state.fallback.ready,false);
  assert.equal(r.conclusion,'success');
  assert.doesNotMatch(r.summary,/等待.*兜底/);
});
