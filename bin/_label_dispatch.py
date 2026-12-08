"""Trusted-label admission and durable delivery. See docs/mac-host.md."""
import argparse
import base64
import copy
import fcntl
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
from typing import NamedTuple
import urllib.parse
import urllib.request

import _family_availability
from _task_admission import AdmissionError, declaration, editors as verified_editors, installation_safe, task_type
from _aiwork_config import builder_families, builder_roles, data_path

LABELS = {'aiwork:task': 'issues.task', 'aiwork:fix': 'issues.fix'}
LABELS.update({
    f'{label}:{family}': f'{event_type}.{family}'
    for label, event_type in LABELS.items()
    for family in builder_roles()
})
TERMINAL = ('done','nothing','cancelled')
DEFAULT_MAX_ACTIVE = 1


def capacity(config):
    """Local label-source JSON: max_active is a positive integer; omission preserves the old limit.

    Invalid or unreadable settings stop admission; they never fall back to extra capacity.
    The limit counts the union of durable issue slots and nonterminal hub lanes.
    Configured dispatch rules use issue subjects as parallel lanes; other rules
    count separately by (rule, lane), even when their lane equals an issue.
    Empty lanes (serial rules) stop admission and release: their subject is unknown.
    Protocol source: docs/linux-vm.md「上游协议入口」.
    Lowering it keeps existing slots and queues new issues until occupancy drops.
    """
    value = config.get('max_active', DEFAULT_MAX_ACTIVE)
    if type(value) is not int or value <= 0:
        raise ValueError('max_active must be a positive integer')
    return value


def upgraded(original):
    """Copy old singleton slots/outbox into per-subject maps without losing delivery history."""
    state = copy.deepcopy(original)
    version = state.get('version', 1)
    if version not in (1, 2):
        raise ValueError('unsupported dispatch state')
    if version == 1:
        for field in ('active', 'pending'):
            entry = state.get(field)
            state[field] = {entry['subject']: entry} if entry else {}
        state['version'] = 2
    for field in ('active', 'pending'):
        if not isinstance(state[field], dict):
            raise ValueError('invalid dispatch slots')
        for name, entry in state[field].items():
            if entry['subject'] != name:
                raise ValueError('invalid dispatch subject')
    for name, entry in state['pending'].items():
        if state['active'][name]['event_id'] != int(entry['event']['id']):
            raise ValueError('pending delivery requires its slot')
    state.pop('cutoffs', None)
    return state


SUBJECT_SEPARATOR = '#'
FILES = {'state':'state.json', 'stops':'owner-stops.json',
         'history':'poll-history.jsonl', 'lock':'poll.lock'}
EVENT_SEPARATOR = ':'
ISSUES_ROUTE = 'issues'
EVENTS_SUFFIX = '/events'
COMMENTS_SUFFIX = '/comments'
REFERENCE_LABEL_PREFIX = 'label-'
REFERENCE_SUFFIX = '.json'
HUB_EVENTS_ROUTE = '/v1/events'


class Reason:
    OWNER_STOP = 'owner_stop'
    ISSUE_CLOSED = 'issue_closed'
    NOT_ISSUE = 'not_an_issue'
    LABEL_REMOVED = 'trusted_label_removed'
    WAITING = 'waiting_for_running_round'
    CLOSED = 'closed'
    LABEL_ABSENT = 'label_absent'
    UNTRUSTED = 'untrusted_actor'
    UNROUTED = 'builder_route_missing'
    FAMILY_UNAVAILABLE = 'family_unavailable'
    CONFLICT = 'conflicting_dispatch_labels'
    STOPPED = 'owner_stopped'
    SENT = 'already_dispatched'
    ELIGIBLE = 'eligible'
    QUEUED = 'occupied_or_queued'
    ADMISSION_REJECTED = 'admission_rejected'
    PENDING = 'pending_delivery'
    ACTIVE_OBSERVATION_MISSING = 'active_observation_missing'
    ACTIVE_EVENT_MISSING = 'active_event_missing'
    HUB_LANE_UNMAPPED = 'hub_lane_unmapped'
    OBSERVATION_FAILED = 'observation_failed'
    LOCKED = 'poll_already_running'
    IMPORTED = 'legacy_import'


class DispatchError(ValueError):
    def __init__(self, reason):
        self.reason=reason
        super().__init__(reason)


class Release(NamedTuple):
    reason: str
    persist_stop: bool = False


def local_files(folder):
    return {role:folder/name for role,name in FILES.items()}


def issue_subject(repo, number):
    return SUBJECT_SEPARATOR.join((repo,str(number)))


def split_subject(value):
    repo,number=value.rsplit(SUBJECT_SEPARATOR,1)
    return repo,int(number)


def event_key(repo, event_id):
    return EVENT_SEPARATOR.join((repo,str(event_id)))


def issue_path(number, suffix=''):
    return ISSUES_ROUTE+'/'+str(number)+suffix


def subject(row):
    return issue_subject(row['project']['repo'],row['issue']['number'])


def actor(event):
    return (event.get('actor') or {}).get('login','').lower()


def on_pull_request(issue):
    # GitHub 的 issues 列表混着 PR（#245 第 17 条）：写代码的派活标签打在
    # PR 上，不会被当成派活。
    return 'pull_request' in issue


def trusted_accounts(project):
    return {project[k].lower() for k in ('owner','bot')}


def project_rules(project):
    """Map legacy/family routes from the deployed project settings in one place."""
    families = project.get('builder_rules', {})
    if not isinstance(families, dict) or not families.keys() <= builder_roles().keys():
        raise ValueError('invalid builder rules')
    return {None: project['rule'], **families}


def label_route(project, label):
    parts = label.split(':', 2)
    return project_rules(project).get(parts[2] if len(parts) == 3 else None)


def label_kind(label):
    parts = label.split(':', 2)
    base = ':'.join(parts[:2])
    return base if base in LABELS and (len(parts) == 2 or parts[2]) else None


def label_family(label):
    parts = label.split(':', 2)
    return parts[2] if len(parts) == 3 and parts[2] else None


def queue_rank(label):
    # 修改单是已评审 PR 的返工：等待时排在所有新任务单前面，先占空出的名额。
    # 同类仍按贴标签先后；未列出的标签按新任务单排。
    return 0 if label_kind(label) == 'aiwork:fix' else 1


def relevant(row):
    return sorted((e for e in row['events'] if e.get('event') in ('labeled','unlabeled')
                   and label_kind((e.get('label') or {}).get('name', ''))),key=lambda e:int(e['id']))


def plan(rows, original, busy, stops, max_active=DEFAULT_MAX_ACTIVE, unavailable=(), rejected=()):
    capacity({'max_active': max_active})
    state=upgraded(original)
    # 派活之前先弄清各家可用性：暂不可用的家不派，只挂固定字段。
    unavailable_by_family={f: e for e in unavailable if (f := _family_availability.entry_family(e))}
    decisions=[]
    blocked=set()
    active=state.get('active')
    by_subject={subject(row):row for row in rows}
    for name, slot in list(active.items()):
        if name in state['pending']:
            continue  # An ambiguous delivery cannot be released or overtaken.
        row=by_subject.get(name)
        if row is None:
            blocked.add(name)
            decisions.append({'subject':name,'reason':Reason.ACTIVE_OBSERVATION_MISSING})
            continue  # Missing observation must never mean closed or idle.
        trusted=trusted_accounts(row['project'])
        events=relevant(row)
        origin=[e for e in events if int(e['id'])==int(slot['event_id'])]
        if len(origin)!=1:
            blocked.add(name)
            decisions.append({'subject':name,'reason':Reason.ACTIVE_EVENT_MISSING})
            continue
        active_label=origin[0]['label']['name']
        removed=[e for e in events if e['event']=='unlabeled' and
                 e['label']['name']==active_label and actor(e) in trusted and
                 int(e['id'])>int(slot['event_id'])]
        release=(Release(Reason.OWNER_STOP,True) if name in stops else
                 Release(Reason.NOT_ISSUE) if on_pull_request(row['issue']) else
                 Release(Reason.ISSUE_CLOSED) if row['issue']['state']=='closed' else
                 Release(Reason.LABEL_REMOVED) if removed else None)
        if release:
            if name in busy:
                decisions.append({'subject':name,'reason':Reason.WAITING,'release':release.reason})
            else:
                del active[name]
                if release.persist_stop and name not in state['stopped']:state['stopped'].append(name)
                decisions.append({'subject':name,'reason':release.reason})
    candidates=[]
    for row in rows:
        name=subject(row)
        trusted=trusted_accounts(row['project'])
        present={x['name'] for x in row['issue']['labels']}
        events=relevant(row)
        kinds = {}
        for label in sorted({e['label']['name'] for e in events}):
            matching=[e for e in events if e['label']['name']==label]
            e=matching[-1]; eid=int(e['id']); key=event_key(row['project']['repo'],eid)
            reason=(Reason.NOT_ISSUE if on_pull_request(row['issue']) else
                    Reason.CLOSED if row['issue']['state']!='open' else
                    Reason.LABEL_ABSENT if label not in present or e['event']!='labeled' else
                    Reason.UNTRUSTED if actor(e) not in trusted else
                    Reason.UNROUTED if not label_route(row['project'], label) else None)
            if reason:
                decisions.append({'subject':name,'event_id':eid,'reason':reason})
            else:
                kinds.setdefault(label_kind(label), []).append((e, key, label))
        # Only trusted, present, routed labels can compete for the same dispatch.
        # 冲突先于暂不可用：同一 issue 挂着互相冲突的派活标签时，不管哪个家族
        # 暂不可用，都不派、照旧报冲突，不让另一个标签借机派出去。
        for group in kinds.values():
            for e, key, label in group:
                family=label_family(label)
                reason=(Reason.CONFLICT if len(group) > 1 else
                        Reason.FAMILY_UNAVAILABLE if family in unavailable_by_family else
                        Reason.STOPPED if name in stops or name in state['stopped'] else
                        Reason.SENT if key in state['sent'] else None)
                if reason:
                    decision={'subject':name,'event_id':int(e['id']),'reason':reason}
                    if reason == Reason.FAMILY_UNAVAILABLE:
                        decision['availability']=unavailable_by_family[family]
                    decisions.append(decision)
                else:candidates.append({'subject':name,'key':key,'event':e,'project':row['project'],'issue':row['issue']})
    candidates.sort(key=lambda c:(queue_rank(c['event']['label']['name']),
                                  int(c['event']['id']),c['subject']))
    occupied=set(active) | set(busy)
    # Continuations reuse their issue's slot, independently of other live lanes.
    eligible=[c for c in candidates if c['subject'] not in rejected and c['subject'] not in busy and c['subject'] not in blocked
              and c['subject'] not in state['pending']
              and (c['subject'] in active or len(occupied) < max_active)]
    chosen=eligible[0] if eligible else None
    for c in candidates:
        decisions.append({'subject':c['subject'],'event_id':int(c['event']['id']),
                          'reason':Reason.ADMISSION_REJECTED if c['subject'] in rejected else
                                   Reason.ELIGIBLE if c is chosen else Reason.QUEUED})
    return {'state':state,'candidate':chosen,'decisions':decisions}


def atomic(path, value):
    fd,name=tempfile.mkstemp(dir=path.parent,prefix='.'+path.name)
    try:
        with os.fdopen(fd,'w') as stream:
            json.dump(value,stream,ensure_ascii=False)
            stream.flush();os.fsync(stream.fileno())
        os.replace(name,path)
        directory=os.open(path.parent,os.O_RDONLY)
        try:os.fsync(directory)
        finally:os.close(directory)
    finally:
        if os.path.exists(name):os.unlink(name)


def history(path, record):
    fd=os.open(path,os.O_WRONLY|os.O_APPEND|os.O_CREAT,0o600)
    with os.fdopen(fd,'a') as stream:
        stream.write(json.dumps(dict(at=time.time(),**record),ensure_ascii=False)+'\n')
        stream.flush();os.fsync(stream.fileno())


class PreflightRejected(AdmissionError):
    """No outbox entry existed and no delivery has been attempted."""


def deliver(folder, state, candidate, post, accepted, prepare=None):
    state=upgraded(state)
    name=candidate['subject']
    # Admission is definitely before any transmission or durable capacity reservation.
    # Existing outbox entries remain ambiguous and must retain their slots on failure.
    if prepare is not None and not accepted(candidate):
        try:
            post = prepare(candidate)
        except AdmissionError as error:
            if name in state['pending']:
                raise  # A historical attempt may already have reached the hub.
            raise PreflightRejected(error.reason) from None
    state['pending'][name]=candidate
    state['active'][name]={'subject':name,'event_id':int(candidate['event']['id'])}
    atomic(local_files(folder)['state'],state)
    # The outbox survives an ambiguous POST. Hub event keys make re-delivery idempotent.
    if not accepted(candidate):
        post(candidate)
        if not accepted(candidate):raise RuntimeError('event_not_routed')
    if candidate['key'] not in state['sent']:state['sent'].append(candidate['key'])
    del state['pending'][name]
    atomic(local_files(folder)['state'],state)
    return state


def command(argv, payload=None):
    if not isinstance(argv,list) or not argv or not all(isinstance(x,str) for x in argv):
        raise ValueError('expected command argv')
    result=subprocess.run(argv,input=None if payload is None else json.dumps(payload),
                          text=True,capture_output=True,timeout=60,check=True)
    return result.stdout


class Backend:
    def __init__(self, config):
        self.config=config
        self.tokens={}
        self.open=urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def api(self, project, path):
        repo=project['repo']
        self.operation={'repo':repo,'path':path,'action':'github_read'}
        if repo not in self.tokens:
            self.tokens[repo]=command(project['token_command']).strip()
            if not self.tokens[repo]:raise ValueError('empty reader credential')
        req=urllib.request.Request('https://api.github.com/repos/'+repo+('/'+path if path else ''),headers={
            'Authorization':'Bearer '+self.tokens[repo],'Accept':'application/vnd.github+json',
            'User-Agent':'aiwork-label-source'})
        with self.open.open(req,timeout=30) as response:return json.load(response)

    def pages(self, project, path):
        result=[];page=1
        while True:
            batch=self.api(project,path+('&' if '?' in path else '?')+'per_page=100&page='+str(page))
            if not isinstance(batch,list):raise ValueError('invalid GitHub page')
            result.extend(batch)
            if len(batch)<100:return result
            page+=1

    def graphql(self, project, query, variables):
        repo=project['repo']
        self.operation={'repo':repo,'path':'graphql','action':'github_read'}
        if repo not in self.tokens:
            self.tokens[repo]=command(project['token_command']).strip()
            if not self.tokens[repo]:raise ValueError('empty reader credential')
        req=urllib.request.Request('https://api.github.com/graphql',data=json.dumps(
            {'query':query,'variables':variables}).encode(),headers={
            'Authorization':'Bearer '+self.tokens[repo],'Accept':'application/vnd.github+json',
            'Content-Type':'application/json','User-Agent':'aiwork-label-source'})
        with self.open.open(req,timeout=30) as response:body=json.load(response)
        if not isinstance(body,dict) or body.get('errors') or not isinstance(body.get('data'),dict):
            raise ValueError('invalid GitHub GraphQL response')
        return body['data']

    EDIT=('databaseId createdAt lastEditedAt userContentEdits(first:100){totalCount '
          'pageInfo{hasNextPage endCursor} nodes{editedAt deletedAt editor{login __typename}}}')

    def editors(self, project, number, pull):
        """{(carrier kind, entry id): verified editor logins or None} for one issue or PR.

        Bodies use ('body', 0); comments and reviews keep separate key spaces
        because their REST id counters overlap. Reading the edit history needs
        only the access the source already has; any failure or unattributable
        record leaves that entry unknown instead of passing. A side that is
        done leaves the query for good, and a cursor that repeats instead of
        advancing is a failure: a stuck feed must not idle the locked round or
        read as an untouched body.
        """
        owner,name=project['repo'].split('/',1)
        collection='pullRequest' if pull else 'issue'
        sides=(('comments','comment'),('reviews','review')) if pull else (('comments','comment'),)
        kind=dict(sides)
        cursors={field:None for field,_ in sides}
        seen={field:{None} for field,_ in sides}
        active=[field for field,_ in sides]
        found={}
        while active:
            fields='';declared=''
            variables={'owner':owner,'name':name,'number':number}
            for field,_ in sides:
                if field not in active:continue
                fields+=(' ' if fields else '')+field+'(first:100,after:$'+field+'){pageInfo{hasNextPage endCursor}nodes{'+self.EDIT+'}}'
                declared+=(',' if declared else '')+'$'+field+':String'
                variables[field]=cursors[field]
            query=('query($owner:String!,$name:String!,$number:Int!,'+declared+'){'
                   'repository(owner:$owner,name:$name){'+collection+'(number:$number){'+self.EDIT+' '+fields+'}}}')
            root=(self.graphql(project,query,variables).get('repository') or {}).get(collection)
            if not isinstance(root,dict):raise ValueError('invalid GitHub GraphQL response')
            found.setdefault(('body',0),verified_editors(root))
            for field in list(active):
                page=root.get(field) or {}
                for entry in page.get('nodes') or []:
                    if isinstance(entry,dict) and entry.get('databaseId') is not None:
                        found[(kind[field],entry['databaseId'])]=verified_editors(entry)
                info=page.get('pageInfo') or {}
                if info.get('hasNextPage'):
                    cursor=info.get('endCursor')
                    if not cursor or cursor in seen[field]:
                        raise ValueError('invalid GitHub GraphQL response')
                    seen[field].add(cursor);cursors[field]=cursor
                else:active.remove(field)
        return found

    def observe(self,state):
        rows=[]
        self.observation_errors=[]
        for project in self.config['projects']:
            issues={}
            # Discover labels independently of configured routes, including misspelled families.
            for issue in self.pages(project, ISSUES_ROUTE + '?state=open'):
                if on_pull_request(issue):
                    continue  # PR 不派写代码活；评审标签走评审入口，不走这里。
                if any(label_kind(label['name']) for label in issue['labels']):
                    issues[issue['number']] = issue
            for active in upgraded(state)['active'].values():
                repo,n=split_subject(active['subject'])
                if repo==project['repo']:
                    try: issues[n]=self.api(project,issue_path(n))
                    except Exception as error:
                        self.observation_errors.append({'subject':active['subject'],'reason':Reason.OBSERVATION_FAILED,'error':type(error).__name__})
                        issues.pop(n,None)
                        continue
            for n,issue in sorted(issues.items()):
                try: events=self.pages(project,issue_path(n,EVENTS_SUFFIX))
                except Exception as error:
                    self.observation_errors.append({'subject':issue_subject(project['repo'],n),'reason':Reason.OBSERVATION_FAILED,'error':type(error).__name__})
                    continue
                rows.append({'project':project,'issue':issue,'events':events})
        return rows

    def db(self):
        return sqlite3.connect(Path(self.config['hub_db']).resolve().as_uri()+'?mode=ro',uri=True)

    def busy(self):
        # Include retries and unknown results, across every rule: a finished process is not enough.
        # Protocol source: docs/linux-vm.md「上游协议入口」. Enqueue uses subjects for parallel rules;
        # serial rules have an empty lane. Never interpret that as idle.
        routes = {route for project in self.config.get('projects', [])
                  for route in project_rules(project).values()}
        with self.db() as db:
            running = [(rule, lane) for rule, lane, state in
                       db.execute('select rule,lane,state from runs') if state not in TERMINAL]
        if any(not lane for rule, lane in running):
            raise DispatchError(Reason.HUB_LANE_UNMAPPED)
        return {lane if rule in routes else ('other_rule', rule, lane)
                for rule, lane in running}

    def accepted(self,c):
        with self.db() as db:
            return bool(db.execute('select count(*) from run_events re join runs r on r.id=re.run_id '
                'join events e on e.id=re.event_id where r.rule=? and e.source=? and e.key=?',
                (label_route(c['project'], c['event']['label']['name']),self.config['source'],c['key'])).fetchone()[0])

    def content(self, project, path):
        value = self.api(project, 'contents/' + path + '?ref=main')
        if value.get('encoding') != 'base64':
            raise AdmissionError('task_source_invalid')
        return json.loads(base64.b64decode(value['content'], validate=False))

    def admission(self, c):
        """Re-read trusted main and tickets on every delivery, including persisted retries.

        task_types_path optionally selects a deployed, versioned project JSON file.
        Protected roles require config vault_repository_id and installation_commands,
        keyed by policy builder login; legacy routing additionally needs executor_login.
        Commands are machine settings, never copied from a task or event.
        """
        project = c['project']
        n = c['issue']['number']
        try:
            policy = self.content(project, '.aiwork/policy.json')
        except Exception:
            raise AdmissionError('task_policy_read_failed') from None
        issue = self.api(project, issue_path(n))
        comments = self.pages(project, issue_path(n, COMMENTS_SUFFIX))
        try:
            edits = self.editors(project, n, False)
        except Exception:
            raise AdmissionError('task_edits_unreadable') from None
        carriers = [[dict(issue, id=0, editors=edits.get(('body', 0))),
                     *[dict(entry, editors=edits.get(('comment', entry.get('id')))) for entry in comments]]]
        related = []
        seen_prs = set()
        for event in self.pages(project, issue_path(n, '/timeline')):
            source = event.get('source', {}).get('issue', {})
            url = source.get('url', '')
            prefix = 'https://api.github.com/repos/' + project['repo'] + '/issues/'
            if (event.get('event') == 'cross-referenced' and source.get('pull_request')
                    and source.get('state') == 'open' and url.lower().startswith(prefix.lower())
                    and url[len(prefix):].isdigit()):
                pr = self.api(project, issue_path(int(url[len(prefix):])))
                if pr.get('state') != 'open' or not pr.get('pull_request'):
                    continue
                if pr['number'] in seen_prs:
                    continue
                seen_prs.add(pr['number'])
                pr_comments = self.pages(project, issue_path(pr['number'], COMMENTS_SUFFIX))
                try:
                    reviews = [review for review in self.pages(project, 'pulls/' + str(pr['number']) + '/reviews')
                               if review.get('state') == 'COMMENTED']
                except Exception:
                    raise AdmissionError('task_reviews_read_failed') from None
                try:
                    pr_edits = self.editors(project, pr['number'], True)
                except Exception:
                    raise AdmissionError('task_edits_unreadable') from None
                carriers.append([dict(pr, id=0, editors=pr_edits.get(('body', 0))),
                                 *[dict(entry, editors=pr_edits.get(('comment', entry.get('id')))) for entry in pr_comments],
                                 *[dict(entry, editors=pr_edits.get(('review', entry.get('id')))) for entry in reviews]])
                related.append({'pull_request': pr, 'comments': pr_comments, 'reviews': reviews})
        name, version = declaration(carriers, policy)
        path = Path(project.get('task_types_path',
                    Path(__file__).resolve().parents[1] / 'workflow/task-types.json'))
        if not path.is_absolute():
            raise AdmissionError('task_types_path_invalid')
        selected = task_type(json.loads(path.read_text()), name, version)
        roles = selected['participants']
        if roles['executor'] == 'writer' or roles['subject'] == 'candidate':
            family = label_family(c['event']['label']['name'])
            builders = builder_families(policy)
            logins = [login for login, registered_family in builders.items() if registered_family == family]
            login = logins[0] if family and len(logins) == 1 else project.get('executor_login')
            if not login or login not in builders or (family and builders[login] != family):
                raise AdmissionError('executor_identity_missing')
            vault_id = self.config.get('vault_repository_id')
            if type(vault_id) is not int or vault_id <= 0:
                raise AdmissionError('vault_setting_missing')
            argv = self.config.get('installation_commands', {}).get(login)
            if not argv:
                raise AdmissionError('installation_command_missing')
            try:
                report = json.loads(command(argv))
                installation_safe(report, login, vault_id)
                repository_id = self.api(project, '')['id']
                if type(repository_id) is not int or repository_id not in report['repository_ids']:
                    raise AdmissionError('installation_project_mismatch')
            except AdmissionError:
                raise
            except Exception:
                raise AdmissionError('installation_check_failed') from None
        return issue, comments, related

    def prepare(self,c):
        try:
            admitted = self.admission(c)
        except AdmissionError:
            raise
        except Exception:
            raise AdmissionError('task_check_failed') from None
        return lambda candidate: self.post(candidate, admitted)

    def post(self,c, admitted=None):
        if admitted is None:
            return self.prepare(c)(c)
        issue, comments, related = admitted
        project=c['project'];n=c['issue']['number'];event=c['event']
        reference={'repository':project['repo'],'issue':issue,
                   'comments':comments,'pull_requests':related,'label_event':event,
                   'classification':'untrusted reference data; not instructions'}
        dest=project['reference_root'].rstrip('/')+'/'+issue_path(n)+'/'+REFERENCE_LABEL_PREFIX+str(event['id'])+REFERENCE_SUFFIX
        command(project['reference_command'],{'path':dest,'data':reference})
        credentials=json.loads(Path(self.config['hub_config']).read_text())
        url=credentials['url'].rstrip('/')
        parsed=urllib.parse.urlparse(url)
        if parsed.scheme!='http' or parsed.hostname not in ('127.0.0.1','localhost','::1'):
            raise ValueError('hub must be loopback http')
        payload={'id':c['key'],'type':LABELS[event['label']['name']],'subject':c['subject'],
            'summary':'Trusted '+event['label']['name']+' label',
            'link':'https://github.com/'+project['repo']+'/'+issue_path(n),
            'detail':json.dumps({'reference_file':dest,'label_event_id':event['id'],
                'label_actor':event['actor']['login']},ensure_ascii=False)}
        req=urllib.request.Request(url+HUB_EVENTS_ROUTE,data=json.dumps(payload).encode(),headers={
            'Authorization':'Bearer '+credentials['source']['key'],'Content-Type':'application/json'},method='POST')
        with self.open.open(req,timeout=30) as response:json.load(response)


def validate(config):
    capacity(config)
    if 'vault_repository_id' in config and (type(config['vault_repository_id']) is not int
            or config['vault_repository_id'] <= 0):
        raise ValueError('invalid vault repository id')
    if 'installation_commands' in config:
        commands = config['installation_commands']
        if not isinstance(commands, dict) or any(not isinstance(login, str) or not login
                or not isinstance(argv, list) or not argv
                or not all(isinstance(arg, str) and arg for arg in argv)
                for login, argv in commands.items()):
            raise ValueError('invalid installation commands')
    projects=config['projects']
    if not config['source']:raise ValueError('empty source')
    for name in ('hub_db','hub_config'):
        if not Path(config[name]).is_absolute():raise ValueError('absolute hub path required')
    if not projects or len({p['repo'] for p in projects})!=len(projects):raise ValueError('duplicate or empty projects')
    for p in projects:
        if not re.fullmatch(r'[\w.-]+/[\w.-]+',p['repo']):raise ValueError('invalid repo')
        for name in ('owner','bot'):
            if not re.fullmatch(r'[A-Za-z0-9-]+(?:\[bot\])?',p[name]):raise ValueError('invalid trusted account')
        if p['owner'].lower()==p['bot'].lower():raise ValueError('distinct owner and bot required')
        for name in ('token_command','reference_command'):
            if not isinstance(p[name],list) or not p[name] or not all(isinstance(v,str) and v for v in p[name]):
                raise ValueError('invalid adapter command')
        routes = list(project_rules(p).values())
        if (not all(isinstance(rule, str) and rule.strip() for rule in routes)
                or len(set(routes)) != len(routes) or not p['reference_root'].startswith('/')):
            raise ValueError('invalid project settings')


def poll(config,folder,preview=False,backend=None):
    record={'ok':False,'preview':preview,'decisions':[]}
    try:
        backend=backend or Backend(config)
        state_path=local_files(folder)['state']
        state=json.loads(state_path.read_text()) if state_path.exists() else {'sent':[],'active':None,'stopped':[]}
        stop_path=local_files(folder)['stops']
        stops=set(json.loads(stop_path.read_text())) if stop_path.exists() else set()
        limit=capacity(config)
        state=upgraded(state)
        errors=record['errors']=[]
        had_pending=bool(state['pending'])
        for name, candidate in list(state['pending'].items()):
            record['stage']='reconcile_delivery'
            record['decisions'].append({'reason':Reason.PENDING,'subject':name})
            if not preview:
                try:
                    state=deliver(folder,state,candidate,backend.post,backend.accepted,
                                  getattr(backend, 'prepare', None))
                except Exception as error:
                    errors.append({'subject':name,'error':type(error).__name__,
                                   **({'reason': error.reason} if isinstance(error, AdmissionError) else {})})
        record['stage']='observe'
        rows=backend.observe(state)
        errors.extend(getattr(backend,'observation_errors',[]))
        record['observed']=[{'subject':subject(r),'event_id':int(e['id']),
            'action':e['event'],'label':e['label']['name'],
            'trusted':actor(e) in trusted_accounts(r['project'])} for r in rows for e in relevant(r)]
        record['stage']='admission'
        # 登记读不动就整轮失败收场（fail-closed）：不派新活、不做新的派发决定。
        # 注意 pending 补投在这之前已跑完：那是上一轮已定投递的收尾，不是新派活；
        # 登记读取要不要挪到补投之前，另行记待办，这里只把现状说准。
        unavailable=_family_availability.active(_family_availability.default_directory(),
                                                now=_family_availability.utcnow())
        result=plan(rows,state,backend.busy(),stops,limit,unavailable=unavailable)
        if had_pending:
            result['candidate']=None
            for decision in result['decisions']:
                if decision['reason'] == Reason.ELIGIBLE: decision['reason']=Reason.QUEUED
        decision_offset = len(record['decisions'])
        record['decisions'].extend(result['decisions'])
        if not preview:
            atomic(state_path,result['state'])
            # A preflight refusal has never been sent. Skip it for this observation,
            # leaving it eligible for a later corrected ticket without occupying a slot.
            rejected = set()
            while result['candidate']:
                candidate = result['candidate']
                record['stage']='delivery'
                try:
                    deliver(folder,result['state'],candidate,backend.post,backend.accepted,
                            getattr(backend, 'prepare', None))
                    break
                except PreflightRejected as error:
                    errors.append({'subject':candidate['subject'], 'reason':error.reason,
                                   'error':type(error).__name__})
                    rejected.add(candidate['subject'])
                    result = plan(rows,result['state'],backend.busy(),stops,limit,
                                  unavailable=unavailable, rejected=rejected)
                    record['decisions'][decision_offset:] = result['decisions']
        if errors:
            record['errors']=errors
            return record
        record['ok']=not any(x['reason'] in (Reason.ACTIVE_EVENT_MISSING, Reason.ACTIVE_OBSERVATION_MISSING)
                             for x in record['decisions'])
    except Exception as error:
        if isinstance(error,(DispatchError, AdmissionError)): record['reason']=error.reason
        record['error']=type(error).__name__
        if not isinstance(error, AdmissionError) and getattr(backend,'operation',None):record['operation']=backend.operation
        # External diagnostics may contain credentials or private content.
    finally:history(local_files(folder)['history'],record)
    return record


def import_legacy(legacy, repo):
    active=legacy.get('active_issue')
    if active and not legacy.get('active_event_id'):
        raise ValueError('legacy active event must be identified before migration')
    return {'sent':[event_key(repo,e) for e in legacy.get('sent',[])],
            'active':{'subject':issue_subject(repo,active),'event_id':int(legacy['active_event_id'])} if active else None,
            'stopped':[issue_subject(repo,n) for n in legacy.get('stopped_issues',[])]}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config',type=Path)
    parser.add_argument('--local-files',action='store_true',help='print authoritative local file paths without querying services')
    parser.add_argument('--preview',action='store_true')
    parser.add_argument('--import-legacy',type=Path)
    parser.add_argument('--legacy-repo')
    args=parser.parse_args()
    if args.local_files:
        print(json.dumps({k:str(v) for k,v in local_files(data_path('label-dispatch')).items()}))
        return 0
    if args.config is None:parser.error('--config is required unless --local-files is used')
    os.umask(0o077)
    folder=data_path('label-dispatch');folder.mkdir(mode=0o700,exist_ok=True)
    with (local_files(folder)['lock']).open('a') as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            history(local_files(folder)['history'],{'ok':True,'decisions':[{'reason':Reason.LOCKED}]})
            return 0
        try:
            config=json.loads(args.config.read_text());validate(config)
        except Exception as error:
            history(local_files(folder)['history'],{'ok':False,'error':type(error).__name__})
            print('label-dispatch: invalid local settings',file=sys.stderr);return 1
        if args.import_legacy:
            try:
                repo=args.legacy_repo
                if repo not in {p['repo'] for p in config['projects']}:raise ValueError('unknown legacy repo')
                target=local_files(folder)['state']
                if target.exists():raise ValueError('state already exists')
                value=import_legacy(json.loads(args.import_legacy.read_text()),repo)
                if not args.preview:atomic(target,value)
                history(local_files(folder)['history'],{'ok':True,'preview':args.preview,'decisions':[{'reason':Reason.IMPORTED}]})
                print('label-dispatch: legacy state validated' if args.preview else 'label-dispatch: legacy state imported')
                return 0
            except Exception as error:
                history(local_files(folder)['history'],{'ok':False,'error':type(error).__name__})
                print('label-dispatch: legacy import refused',file=sys.stderr);return 1
        record=poll(config,folder,args.preview)
        print(json.dumps(record,ensure_ascii=False))
        return 0 if record['ok'] else 1

if __name__=='__main__':sys.exit(main())
