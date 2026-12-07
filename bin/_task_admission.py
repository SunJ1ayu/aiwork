"""Task declarations and protected-role admission; no task text is executable."""
import json
from pathlib import Path
import re


class AdmissionError(ValueError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


def require(value, reason):
    if not value:
        raise AdmissionError(reason)


def task_type(config, name, version):
    require(type(version) is int and type(config['version']) is int
            and version == config['version'], 'task_version_mismatch')
    require(name in config['types'], 'task_type_unknown')
    selected = config['types'][name]
    participants = selected.get('participants')
    require(isinstance(participants, dict), 'task_roles_missing')
    require(set(participants) == {'executor', 'subject'}
            and participants['executor'] in ('builder', 'evaluator', 'writer')
            and participants['subject'] in ('none', 'candidate'), 'task_roles_invalid')
    if participants['subject'] == 'candidate':
        # Candidate execution uses the deployed built-in contract, never a project
        # override of its stages or instructions. The JSON is the sole definition.
        builtin = json.loads((Path(__file__).resolve().parents[1] / 'workflow/task-types.json').read_text())
        expected = builtin['types']['model-evaluation']
        require(name == 'model-evaluation' and config['version'] == builtin['version']
                and selected == expected
                and all(config['stages'].get(stage) == builtin['stages'][stage]
                        for stage in expected['stages']),
                'candidate_requires_tool_free_evaluation')
    require(name != 'model-evaluation' or participants == {
        'executor': 'evaluator', 'subject': 'candidate'}, 'task_roles_invalid')
    return selected


def unfenced(body):
    lines = []
    fence = None
    for line in body.splitlines():
        marker = re.match(r'^ {0,3}(`{3,}|~{3,})(.*)$', line)
        if fence is None:
            if marker:
                fence = marker[1]
            else:
                lines.append(line)
        elif marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence) and not marker[2].strip():
            fence = None
            lines.append('')
    return '\n'.join(lines)


def editors(node):
    """Verified editor logins of one content body, or None when unknown.

    node is a GitHub GraphQL content node (issue, comment, PR or review) carrying
    createdAt, lastEditedAt and userContentEdits{totalCount, pageInfo?, nodes}
    with every page already merged into nodes; each record carries editedAt,
    deletedAt and editor{login __typename}. Untouched content yields []. An edit
    record whose editedAt equals the content createdAt reaches back to creation
    and proves the list complete; records that stop short of creation, still
    paginate, lost an editor or were deleted cannot be attributed and are
    unknown. Logins come back in the REST spelling — App bots as `slug[bot]`,
    like the entry author — so a bot and a user of the same name stay distinct.
    """
    edits = node.get('userContentEdits') or {}
    records = edits.get('nodes') or []
    if type(edits.get('totalCount')) is not int or edits['totalCount'] != len(records):
        return None
    if (edits.get('pageInfo') or {}).get('hasNextPage'):
        return None
    if node.get('lastEditedAt') is None:
        return [] if not records else None
    created = node.get('createdAt')
    if not created or not any(record.get('editedAt') == created for record in records):
        return None
    logins = []
    for record in records:
        editor = record.get('editor') or {}
        kind = editor.get('__typename')
        login = (editor.get('login') or '').lower()
        if record.get('deletedAt') or not login or not kind:
            return None
        if kind == 'Bot':
            login = (login[:-5] if login.endswith('[bot]') else login) + '[bot]'
        logins.append(login)
    return logins


def declaration(carriers, policy):
    """Machine declaration contract (also the writing format for delegate).

    Use a Markdown heading 任务单 or 修改单 and exactly one paragraph such as:
    类型 `pull-request`（任务类型定义 `version` 1）
    The paragraph may wrap and may link to the definition. Fenced records/examples
    are not tickets. Each carrier is an issue or an associated open PR, including
    its comments and published COMMENT reviews. Only policy owner and optional
    modification_rounds.summary_account author tickets. Select the newest ticket
    per carrier by publication time (IDs break ties only within the same channel);
    require all carriers' declarations to agree. Missing, malformed or conflicting
    declarations fail closed; legacy tickets have no implicit default.

    Entries also carry 'editors': the verified list of body-edit editor logins
    from editors(), [] when untouched, None or absent when the edit history
    cannot be attributed. Only the trusted accounts' own content counts as
    instruction, and only while its body is untouched or every recorded editor
    is that entry's own author; an edit by any other account, or an edit record
    that cannot be attributed, fails closed for the whole admission
    (task_edited_by_other / task_edits_unreadable). Content posted by anyone
    else is reference data in any case, edited or not.
    """
    trusted = {policy['owner'].lower()}
    summary = policy.get('modification_rounds', {}).get('summary_account')
    if summary:
        trusted.add(summary.lower())
    for entries in carriers:
        for entry in entries:
            login = (entry.get('user') or {}).get('login', '').lower()
            if login not in trusted:
                continue
            attribution = entry.get('editors')
            require(isinstance(attribution, list), 'task_edits_unreadable')
            require(all(editor == login for editor in attribution), 'task_edited_by_other')
    declarations = []
    for entries in carriers:
        # Ignore fenced summary records and examples before locating the ticket.
        entries = [dict(e, body=unfenced(e.get('body') or '')) for e in entries]
        tickets = [e for e in entries if (e.get('user') or {}).get('login', '').lower() in trusted
                   and re.search(r'(?m)^#{1,6}\s*(?:任务单|修改单)', e.get('body') or '')]
        if not tickets:
            continue
        publication = lambda e: e.get('submitted_at') or e.get('created_at') or ''
        newest = max(map(publication, tickets))
        latest = [ticket for ticket in tickets if publication(ticket) == newest]
        # IDs from reviews and issue comments are unrelated counters. If different
        # channels share a timestamp, require agreement instead of guessing order.
        if len({bool(ticket.get('submitted_at')) for ticket in latest}) == 1:
            latest = [max(latest, key=lambda e: int(e['id']))]
        for ticket in latest:
            heading = re.search(r'(?m)^#{1,6}\s*(?:任务单|修改单)', ticket['body'])
            body = ticket['body'][heading.start():]
            paragraphs = re.split(r'\n[ \t]*\n|\n(?=#{1,6}\s)', body)
            matches = [match for paragraph in paragraphs for match in re.findall(
                r'类型\s*`([a-z][a-z0-9-]*)`(?:(?!类型\s*`).)*?`version`\s*(\d+)',
                paragraph, re.S)]
            require(len(matches) == 1, 'task_declaration_invalid')
            declarations.append((matches[0][0], int(matches[0][1])))
    require(declarations, 'task_declaration_missing')
    require(len(set(declarations)) == 1, 'task_declaration_conflict')
    return declarations[0]


def installation_safe(report, login, vault_id):
    require(type(vault_id) is int and vault_id > 0, 'vault_setting_missing')
    require(report['login'].lower() == login.lower(), 'installation_identity_mismatch')
    require(report['repository_selection'] == 'selected', 'installation_all_repositories')
    ids = report['repository_ids']
    require(isinstance(ids, list) and all(type(i) is int and i > 0 for i in ids)
            and len(set(ids)) == len(ids) and type(report['total_count']) is int
            and len(ids) == report['total_count'], 'installation_list_incomplete')
    require(vault_id not in ids, 'installation_has_vault_access')
