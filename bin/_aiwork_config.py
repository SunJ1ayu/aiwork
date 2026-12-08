"""One reader for machine settings; env files are data, never shell programs."""
from __future__ import annotations

import os
from contextlib import closing, contextmanager
import errno
from pathlib import Path
import re
import stat
import sys
import time


# Persistent provider state allowed into an ordinary-account review. Runtime
# settings and executable installations are deliberately outside this registry.
MODEL_LOGINS = {'codex': '.codex', 'cursor': '.config/cursor', 'kimi': '.kimi-code/credentials'}


def model_login_path(provider):
    if provider == 'cursor' and os.environ.get('XDG_CONFIG_HOME'):
        return Path(os.environ['XDG_CONFIG_HOME']) / 'cursor'
    return Path.home() / MODEL_LOGINS[provider]


class ConfigError(ValueError):
    pass


def config_dir() -> Path:
    import subprocess
    helper = Path(__file__).resolve().with_name('_programs.sh')
    try:
        result = subprocess.run(['/bin/sh', '-c', '. "$1"; aiwork_config_dir',
                                 'aiwork-config-dir', str(helper)], capture_output=True, text=True)
    except OSError as exc:
        raise ConfigError(f'设置目录读取入口不可用: {exc}') from exc
    if result.returncode:
        raise ConfigError(result.stderr.strip())
    return Path(result.stdout.rstrip('\n'))


def _program_query(option: str, value: str) -> str:
    import subprocess
    try:
        result = subprocess.run([str(Path(__file__).resolve().with_name('_python')), option, value],
                                capture_output=True, text=True)
    except OSError as exc:
        raise ConfigError(f'程序路径读取入口不可用: {exc}') from exc
    if result.returncode:
        raise ConfigError(result.stderr.strip())
    return result.stdout.strip()


def program(name: str) -> Path:
    return Path(_program_query('--path', name))


def check_programs(entry: str) -> None:
    _program_query('--check', entry)


def data_dir() -> Path:
    # Provider wrappers override XDG_* for their own isolation. Keep aiwork's
    # machine data stable across those child environments.
    # The directory itself must already exist. Creating it here would turn a
    # missing external disk into a same-named directory on the internal disk.
    configured = Path(os.environ.get('AIWORK_DATA_DIR') or Path.home() / '.local/share/aiwork').expanduser()
    try:
        path = configured.resolve()
    except (OSError, RuntimeError) as exc:
        raise ConfigError(_missing_data_dir(configured)) from exc
    if not path.is_dir():
        raise ConfigError(_missing_data_dir(path))
    return path


def _missing_data_dir(path: Path) -> str:
    return (f'{path}: 数据目录不存在或不是目录。'
            '新机器第一次用时自己手动建一次;如果它在外接盘上，先确认盘已经挂好')


def data_path(name: str = '') -> Path:
    # 不查 DATA_ENTRIES。没登记的名字也返回路径，运行时不因为名字报错。
    return data_dir() / name


# 数据目录里应该有哪些东西。只在这里登记。
# kind 只取 工作产物 / 运行目录 / 其他。数据目录不放凭证。
# 每次运行的产物各占登记项下第一层的一个单位，只由创建它的那次运行写入；不共用多次运行的容器。
DATA_ENTRIES = (
    {
        'name': 'review-handoffs',
        'purpose': '派评审轮次共用的容量锁、按仓库和 PR 分开、按 head 去重的派发及恢复记录，不按天数删除。',
        'kind': '运行目录',
        'keep_days': None,
    },
    {
        'name': 'review-account',
        'purpose': '普通评审账号的私有运行区和不重复使用的运行组计数器。',
        'kind': '运行目录',
        'keep_days': None,
    },
    {
        'name': 'label-dispatch',
        'purpose': '派活来源的占位、去重、待交付事件与查询记录。',
        'kind': '运行目录',
        'keep_days': None,
    },
    {
        'name': 'review-labels',
        'purpose': '评审标签触发的游标、按事件去重与不派原因记录（评审机），不按天数删除。',
        'kind': '运行目录',
        'keep_days': None,
    },
    {
        'name': 'family-availability',
        'purpose': '各家族暂不可用的固定字段登记（含预计恢复时间），派活前先查，不按天数删除。',
        'kind': '运行目录',
        'keep_days': None,
    },
    {
        'name': 'logs',
        'purpose': '任务和评审留下的日志。',
        'kind': '工作产物',
        'keep_days': 60,
    },
    {
        'name': 'review-failures',
        'purpose': '每次评审失败的独立诊断档案。',
        'kind': '工作产物',
        'keep_days': 60,
    },
    {
        'name': 'worktrees',
        'purpose': '执行方开 PR 时保留改动的独立工作树。',
        'kind': '工作产物',
        'keep_days': None,  # 按 workflow/CLAUDE.md 的工作树流程清理，不按天数。
    },
    {
        'name': 'explore',
        'purpose': '发散时每条腿的最后一条消息。',
        'kind': '工作产物',
        'keep_days': 60,
    },
    {
        'name': 'tasks',
        'purpose': '交给评审的任务书；测评、写作等任务产出的本轮独立目录。',
        'kind': '工作产物',
        'keep_days': 60,
    },
)


@contextmanager
def _data_directory(name, parent_fd=None):
    """Pin a directory without traversing a symlink, including during deletion."""
    try:
        fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
    except FileNotFoundError:
        yield None
        return
    try:
        yield fd
    finally:
        os.close(fd)


def _data_identity(info, device, expected=None):
    identity = (info.st_dev, info.st_ino)
    if info.st_dev != device:
        raise OSError(errno.EXDEV, 'different filesystem')
    if expected is not None and identity != expected:
        raise OSError(errno.ESTALE, 'item changed during cleanup')
    return identity


@contextmanager
def _reopen_data_directory(anchor_fd, components):
    """Reopen single components, rejecting links and closing each previous fd."""
    if not components:
        yield anchor_fd
        return
    device = os.fstat(anchor_fd).st_dev
    fd = os.dup(anchor_fd)
    try:
        for name, expected in components:
            next_fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = next_fd
            _data_identity(os.fstat(fd), device, expected)
        yield fd
    finally:
        os.close(fd)


def _walk_data_item(parent_fd, name, expected_identity=None):
    """Postorder traversal anchored at one unit, with a constant fd budget."""
    device = os.fstat(parent_fd).st_dev
    try:
        info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        identity = _data_identity(info, device, expected_identity)
        if not stat.S_ISDIR(info.st_mode):
            yield parent_fd, name, info
            return
        with _reopen_data_directory(parent_fd, ((name, identity),)) as unit_fd:
            stack = [((), True, False)]
            while stack:
                components, directory, visited = stack.pop()
                try:
                    if directory and not visited:
                        with _reopen_data_directory(unit_fd, components) as fd:
                            pending = []
                            with os.scandir(fd) as children:
                                for child in children:
                                    try:
                                        info = os.stat(child.name, dir_fd=fd, follow_symlinks=False)
                                    except FileNotFoundError:
                                        continue
                                    child_identity = _data_identity(info, device)
                                    pending.append((components + ((child.name, child_identity),),
                                                    stat.S_ISDIR(info.st_mode), False))
                        stack.append((components, True, True))
                        stack.extend(pending)
                        continue
                    anchor = unit_fd if components else parent_fd
                    child, expected = components[-1] if components else (name, identity)
                    with _reopen_data_directory(anchor, components[:-1]) as parent:
                        info = os.stat(child, dir_fd=parent, follow_symlinks=False)
                        _data_identity(info, device, expected)
                        yield parent, child, info
                except FileNotFoundError:
                    pass  # Another cleaner already removed it.
    except FileNotFoundError:
        pass


def _data_item_stats(parent_fd, name):
    """Logical bytes, newest file/link time, empty-tree fallback, and identity."""
    size, newest_file, newest_directory, identity = 0, None, 0, None
    with closing(_walk_data_item(parent_fd, name)) as items:
        for parent, child, info in items:
            if parent == parent_fd and child == name:
                identity = (info.st_dev, info.st_ino)
            if stat.S_ISDIR(info.st_mode):
                newest_directory = max(newest_directory, info.st_mtime)
            else:
                size += info.st_size
                newest_file = info.st_mtime if newest_file is None else max(newest_file, info.st_mtime)
    return (size, newest_file, newest_directory, identity) if identity is not None else None


def _remove_data_item(parent_fd, name, expected_identity=None):
    removed = False
    with closing(_walk_data_item(parent_fd, name, expected_identity)) as items:
        for parent, child, info in items:
            try:
                if stat.S_ISDIR(info.st_mode):
                    os.rmdir(child, dir_fd=parent)
                else:
                    os.unlink(child, dir_fd=parent)
                if parent == parent_fd and child == name:
                    removed = True
            except FileNotFoundError:
                pass
    return removed


def _prune_warning(path, exc):
    print(f'data cleanup: skipping {path}: {exc.strerror or str(exc)}', file=sys.stderr)


def prune_data(*, dry_run: bool = False) -> list[dict]:
    """Prune expired first-level artifacts using DATA_ENTRIES, or list them only.

    Directories age by their newest contained file/link. Empty trees use their
    newest directory time. Sizes are logical file/link bytes; contents are never read.
    """
    root = data_dir()
    now = time.time()
    records = []
    try:
        with _data_directory(root) as root_fd:
            if root_fd is None:
                raise ConfigError(_missing_data_dir(root))
            for entry in DATA_ENTRIES:
                if entry['keep_days'] is None:
                    continue
                name = entry['name']
                if not name or '/' in name or name in ('.', '..'):
                    raise ConfigError('invalid data registry child name')
                cutoff = now - entry['keep_days'] * 24 * 60 * 60
                try:
                    with _data_directory(name, root_fd) as entry_fd:
                        if entry_fd is None:
                            continue
                        if os.fstat(entry_fd).st_dev != os.fstat(root_fd).st_dev:
                            raise OSError(errno.EXDEV, 'different filesystem')
                        with os.scandir(entry_fd) as children:
                            names = sorted(child.name for child in children)
                        for child in names:
                            path = root / name / child
                            try:
                                measured = _data_item_stats(entry_fd, child)
                                if measured is None:
                                    continue
                                size, file_time, directory_time, identity = measured
                                modified = file_time if file_time is not None else directory_time
                                if modified >= cutoff:
                                    continue
                                if not dry_run:
                                    checked = _data_item_stats(entry_fd, child)
                                    if checked is None:
                                        continue
                                    if checked[3] != identity:
                                        raise OSError(errno.ESTALE, 'item changed during cleanup')
                                    size, file_time, directory_time, _identity = checked
                                    modified = file_time if file_time is not None else directory_time
                                    if modified >= cutoff or not _remove_data_item(entry_fd, child, identity):
                                        continue
                                records.append({'path': str(path), 'size_bytes': size,
                                                'last_modified': modified})
                            except OSError as exc:
                                _prune_warning(path, exc)
                except OSError as exc:
                    _prune_warning(root / name, exc)
    except OSError as exc:
        _prune_warning(root, exc)
    return records


def setting_path(name: str) -> Path:
    return config_dir() / name


_LINE = re.compile(r'(?:export[ \t]+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)\Z')
_TOKEN = re.compile(r'''[^"'#\s]+''')


def _exact_value(token: str) -> str | None:
    """Return the value, '' when it is empty, or None when the token is not exact."""
    if token == '':
        return ''
    if len(token) >= 2 and token[0] == token[-1] and token[0] in {'"', "'"}:
        inner = token[1:-1]
        if inner == '':
            return ''
        return inner if _TOKEN.fullmatch(inner) else None
    return token if _TOKEN.fullmatch(token) else None


def _assignments(filename: str, *, optional: bool = False) -> tuple[Path, list[tuple[int, str, str]]]:
    """Every non-comment line is one exact assignment. Nothing is stripped or sourced."""
    path = setting_path(filename)
    try:
        raw = path.read_bytes()
    except FileNotFoundError as exc:
        if optional and not path.is_symlink():
            return path, []
        raise ConfigError(f'{path}: cannot read') from exc
    except OSError as exc:
        raise ConfigError(f'{path}: cannot read') from exc
    try:
        text = raw.decode('utf-8')
    except UnicodeDecodeError as exc:
        line = raw[:exc.start].count(b'\n') + 1
        raise ConfigError(f'{path}:{line}: file is not UTF-8') from exc
    rows: list[tuple[int, str, str]] = []
    seen: dict[str, int] = {}
    for number, raw_line in enumerate(text.splitlines(), 1):
        line = raw_line.lstrip(' \t')
        if not line or line.startswith('#'):
            continue
        match = _LINE.fullmatch(line)
        if match is None:
            name = re.match(r'[A-Za-z_][A-Za-z0-9_]*(?=[ \t]*=)', line)
            item = ' ' + name.group(0) if name else ''
            raise ConfigError(f'{path}:{number}: invalid setting{item}')
        name, token = match.group(1), match.group(2)
        value = _exact_value(token)
        if value is None:
            raise ConfigError(f'{path}:{number}: invalid setting {name}')
        if value == '':
            raise ConfigError(f'{path}:{number}: empty {name}')
        if name in seen:
            raise ConfigError(f'{path}:{number}: duplicate {name}')
        seen[name] = number
        rows.append((number, name, value))
    return path, rows


def setting_value(filename: str, variable: str) -> str:
    """Read one assignment from a settings file. Lines are data, never sourced."""
    path = setting_path(filename)
    try:
        _, rows = _assignments(filename)
    except ConfigError as exc:
        if str(exc) == f'{path}: cannot read':
            raise ConfigError(f'{path}: cannot read {variable}') from exc
        raise
    for _, name, value in rows:
        if name == variable:
            return value
    raise ConfigError(f'{path}: missing {variable}')


def _model_rows(leg: str) -> tuple[Path, dict[str, str]]:
    path = setting_path('models.env')
    try:
        _, rows_list = _assignments('models.env')
    except ConfigError as exc:
        if str(exc) == f'{path}: cannot read':
            raise ConfigError(f'{path}: cannot read model settings for leg {leg}') from exc
        raise
    rows = {}
    for number, name, value in rows_list:
        if not re.fullmatch(r'[a-z][a-z0-9_]*', name):
            raise ConfigError(f'{path}:{number}: invalid setting for leg {leg}')
        rows[name] = value
    return path, rows


def _selected_model(path: Path, rows: dict[str, str], leg: str, override: str | None) -> str:
    if not rows.get(leg):
        raise ConfigError(f'{path}: missing model for leg {leg}')
    selected = override or rows[leg]
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._/-]*', selected):
        raise ConfigError(f'{path}: invalid model for leg {leg}')
    return selected


def model(leg: str, override: str | None = None) -> str:
    path, rows = _model_rows(leg)
    return _selected_model(path, rows, leg, override)


KIMI_CAPABILITIES = frozenset(('thinking', 'always_thinking', 'image_in', 'video_in', 'tool_use'))
KIMI_EFFORTS = frozenset(('low', 'medium', 'high', 'xhigh', 'max'))


def kimi_settings(override: str | None = None) -> dict:
    """Read one complete model profile; no model-specific fallbacks in the seed."""
    path, rows = _model_rows('kimi')
    selected = _selected_model(path, rows, 'kimi', override)
    model_family('subkimi', selected)
    names = ('max_context_size', 'capabilities', 'support_efforts', 'default_effort', 'thinking')
    for key in rows:
        if key.startswith('kimi_') and key.removeprefix('kimi_') not in names:
            raise ConfigError(f'{path}: unknown setting {key}')
    for name in names:
        if 'kimi_' + name not in rows:
            raise ConfigError(f'{path}: missing kimi_{name}')

    def invalid(name, reason):
        raise ConfigError(f'{path}: kimi_{name}: {reason}')

    def choices(name, allowed):
        values = rows['kimi_' + name].split(',')
        if len(values) != len(set(values)) or not set(values) <= allowed:
            invalid(name, 'expected unique comma-separated values from ' + ','.join(sorted(allowed)))
        return values

    context = rows['kimi_max_context_size']
    # TOML is consumed by a JavaScript CLI: reject numbers it cannot represent exactly.
    if (not re.fullmatch(r'[1-9][0-9]*', context) or len(context) > 16
            or int(context) > 2**53 - 1):
        invalid('max_context_size', 'expected an integer in 1..9007199254740991')
    capabilities = choices('capabilities', KIMI_CAPABILITIES)
    if 'tool_use' not in capabilities:
        invalid('capabilities', 'review requires tool_use')
    efforts = choices('support_efforts', KIMI_EFFORTS)
    effort = rows['kimi_default_effort']
    if effort not in efforts:
        invalid('default_effort', 'must belong to kimi_support_efforts')
    thinking = rows['kimi_thinking']
    if thinking not in ('true', 'false'):
        invalid('thinking', 'expected true or false')
    if thinking == 'true' and not set(capabilities) & {'thinking', 'always_thinking'}:
        invalid('thinking', 'requires a thinking capability')
    if thinking == 'false' and 'always_thinking' in capabilities:
        invalid('thinking', 'cannot disable always_thinking')
    return dict(model=selected, max_context_size=int(context), capabilities=capabilities,
                support_efforts=efforts, default_effort=effort, thinking=thinking == 'true')


_READER_TIMEOUT = '2400'
_AGENT_MAX_TURNS = '200'
# (environment/file key, direct fallback, reader fallback or None for the direct fallback).
# Runtime files use the existing override names, so one name has one meaning.
RUNTIME_OPTIONS = {
    'subcodex': {'timeout': ('SUBCODEX_TIMEOUT', '1500', _READER_TIMEOUT),
                 'effort': ('SUBCODEX_EFFORT', 'high', None)},
    'subcursor': {'timeout': ('CURSOR_TIMEOUT', '900', _READER_TIMEOUT)},
    'subdeepseek-agent': {'timeout': ('DEEPSEEK_TIMEOUT', '900', _READER_TIMEOUT),
                         'max_turns': ('DEEPSEEK_MAX_TURNS', _AGENT_MAX_TURNS, None)},
    'subkimi': {'timeout': ('KIMI_TIMEOUT', '1500', _READER_TIMEOUT)},
    'submimo': {'timeout': ('MIMO_TIMEOUT', '5400', None),
                'max_turns': ('MIMO_MAX_TURNS', _AGENT_MAX_TURNS, None)},
}
CODEX_EFFORTS = frozenset(('none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra'))


def _validate_runtime(option: str, value: str, location: str) -> None:
    if option == 'effort':
        if value not in CODEX_EFFORTS:
            raise ConfigError(f'{location}: expected one of {", ".join(sorted(CODEX_EFFORTS))}')
    elif not re.fullmatch(r'[1-9][0-9]*', value):
        raise ConfigError(f'{location}: expected a positive integer')


def runtime_settings(adapter: str, *, context: str = 'direct',
                     environ: dict[str, str] | None = None) -> dict[str, str]:
    """Resolve one leg's parameters without writing settings or sourcing shell data."""
    if adapter not in RUNTIME_OPTIONS or context not in ('direct', 'reader'):
        raise ConfigError('unsupported runtime adapter or context')
    path, rows = _assignments('runtime.env', optional=True)
    options = {spec[0]: option for settings in RUNTIME_OPTIONS.values()
               for option, spec in settings.items()}
    configured = {}
    for number, name, value in rows:
        if name not in options:
            raise ConfigError(f'{path}:{number}: unknown runtime setting {name}')
        _validate_runtime(options[name], value, f'{path}:{number}: {name}')
        configured[name] = value
    env = os.environ if environ is None else environ
    selected = {}
    for option, (variable, direct, reader) in RUNTIME_OPTIONS[adapter].items():
        fallback = reader if context == 'reader' and reader is not None else direct
        value = env.get(variable) or configured.get(variable, fallback)
        _validate_runtime(option, value, f'environment {variable}')
        selected[variable] = value
    return selected


def runtime_value(adapter: str, option: str, *, context: str = 'direct') -> str:
    if adapter not in RUNTIME_OPTIONS or option not in RUNTIME_OPTIONS[adapter]:
        raise ConfigError('unsupported runtime option')
    return runtime_settings(adapter, context=context)[RUNTIME_OPTIONS[adapter][option][0]]


def apps_dir() -> Path:
    return Path(os.environ['AIWORK_APPS_DIR']).expanduser() if os.environ.get('AIWORK_APPS_DIR') else setting_path('apps')


def app_key(configured: str) -> Path:
    """Relative keys live under the selected apps directory; absolute keys stay absolute."""
    path = Path(configured)
    return path if path.is_absolute() else apps_dir() / path


def model_family(adapter: str, selected: str) -> str:
    from _review_result import leg_identity
    identity = leg_identity(adapter, selected)
    if identity is None or not selected.startswith(identity[1]):
        raise ConfigError(f'model does not belong to adapter {adapter}')
    return identity[0]


def review_location() -> str:
    """One machine's review role. Missing file preserves owner-approved legacy use."""
    path, rows = _assignments('review.env', optional=True)
    if not rows and not path.exists() and not path.is_symlink():
        return 'unisolated'
    if len(rows) != 1 or rows[0][1] != 'location' or rows[0][2] not in (
            'local', 'external', 'unisolated'):
        raise ConfigError('review.env: expected location=local, external or unisolated')
    return rows[0][2]


def _validate_builder_schema(value, schema):
    """Interpret the shared schema subset, rejecting unsupported constraints."""
    keywords = {'type', 'pattern', 'properties', 'required',
                'additionalProperties', 'propertyNames', 'x-caseInsensitiveKeys', 'x-uniqueValues'}
    def fail():
        raise ConfigError('policy builders: invalid or ambiguous registration')
    if not isinstance(schema, dict) or set(schema) - keywords:
        fail()
    if schema.get('type') == 'string':
        if not isinstance(value, str) or ('pattern' in schema and re.fullmatch(schema['pattern'], value) is None):
            fail()
        return
    if schema.get('type') != 'object' or not isinstance(value, dict):
        fail()
    if not set(schema.get('required', [])) <= value.keys():
        fail()
    properties = schema.get('properties', {})
    for key, item in value.items():
        if 'propertyNames' in schema:
            _validate_builder_schema(key, schema['propertyNames'])
        rule = properties.get(key, schema.get('additionalProperties', True))
        if rule is False:
            fail()
        if isinstance(rule, dict):
            _validate_builder_schema(item, rule)
    if schema.get('x-caseInsensitiveKeys') and len({key.lower() for key in value}) != len(value):
        fail()
    for field in schema.get('x-uniqueValues', []):
        if len({item[field] for item in value.values()}) != len(value):
            fail()


def _builder_entries(policy, *, require_roles=False):
    builders = policy.get('builders') if isinstance(policy, dict) else None
    if not isinstance(builders, dict) or not builders:
        raise ConfigError('policy builders: nonempty object required')
    # Existing projects' string registrations keep their pre-migration values.
    if all(isinstance(value, str) for value in builders.values()):
        if require_roles:
            raise ConfigError('policy builders: local registration requires roles')
        return {login: {'family': family} for login, family in builders.items()}
    try:
        import json
        schema_path = Path(__file__).resolve().parents[1] / '.aiwork/builder-schema.json'
        schema = json.loads(schema_path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise ConfigError('policy builders: cannot read registration schema') from exc
    _validate_builder_schema(builders, schema)
    return builders


def builder_families(policy):
    return {login: entry['family'] for login, entry in _builder_entries(policy).items()}


def builder_roles():
    # Deployed aiwork main is the source, never the caller's cwd or an env override.
    path = Path(__file__).resolve().parents[1] / '.aiwork/policy.json'
    try:
        import json
        def unique_object(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ConfigError('policy builders: duplicate JSON key')
                result[key] = value
            return result
        policy = json.loads(path.read_text(encoding='utf-8'), object_pairs_hook=unique_object)
    except (OSError, ValueError) as exc:
        raise ConfigError('cannot read deployed aiwork .aiwork/policy.json builder registration') from exc
    return {entry['family']: entry['role']
            for entry in _builder_entries(policy, require_roles=True).values()}


def check_app_role(role: str) -> str:
    roles = builder_roles()
    family = os.environ.get('AIWORK_BUILDER_FAMILY')
    if (role == 'build' or role in roles.values()) and family is not None:
        if family not in roles:
            raise ConfigError('AIWORK_BUILDER_FAMILY: unknown builder family')
        selected = roles[family]
        if role != 'build' and role != selected:
            raise ConfigError('构建角色与派活执行家族不一致')
        role = selected

    if role in roles.values() and family is None:
        raise ConfigError('独立构建角色需要派活执行家族')
    location = review_location()
    if location == 'unisolated':
        return role
    allowed = {'review'} if location == 'local' else {'build', *roles.values()}
    if role not in allowed:
        raise ConfigError('本机角色不允许使用这把机器人钥匙；评审由派活方交给评审机器')
    try:
        if any(path.stem not in allowed for path in apps_dir().iterdir() if path.name.endswith('.env')):
            raise ConfigError('隔离机器存在其他角色配置；先核实凭证部署，不读取钥匙')
    except OSError as exc:
        raise ConfigError('无法检查本机机器人角色配置') from exc
    return role
