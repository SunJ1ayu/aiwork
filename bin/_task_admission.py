"""Task declarations and protected-role admission; no task text is executable."""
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
    participants = selected['participants']
    require(set(participants) == {'executor', 'subject'}
            and participants['executor'] in ('builder', 'evaluator', 'writer')
            and participants['subject'] in ('none', 'candidate'), 'task_roles_invalid')
    if participants['subject'] == 'candidate':
        # Only the implemented text-only evaluator can carry the candidate role.
        require(name == 'model-evaluation'
                and selected['stages'] == ['dispatch', 'inspect', 'evaluate', 'compare', 'summary', 'record']
                and selected['review'] is None
                and config['stages']['evaluate'].startswith('bin/task-run evaluate；'),
                'candidate_requires_tool_free_evaluation')
    require(name != 'model-evaluation' or participants == {
        'executor': 'evaluator', 'subject': 'candidate'}, 'task_roles_invalid')
    return selected


def declaration(carriers, policy):
    trusted = {policy['owner'].lower(), policy['modification_rounds']['summary_account'].lower()}
    declarations = []
    for entries in carriers:
        tickets = [e for e in entries if (e.get('user') or {}).get('login', '').lower() in trusted
                   and re.search(r'(?m)^#{1,6}\s*(?:任务单|修改单)', e.get('body') or '')]
        if not tickets:
            continue
        latest = max(tickets, key=lambda e: int(e['id']))
        body = latest['body']
        # Match one paragraph, including existing Markdown links to the type definition.
        matches = re.findall(r'类型\s*`([a-z][a-z0-9-]*)`[^\n]*?`version`\s*(\d+)', body)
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
