# -*- coding: utf-8 -*-
"""代码变更影响分析：多语言适配层。

把 PHP / Java 源码解析成 analyzer 里统一的 ModuleInfo / FuncInfo / ClassInfo，
这样 build_impacts / build_suggestions / 报告生成完全不感知语言差异。

约定
----
* parse_module(src, path, ctx, known, lang) -> analyzer.ModuleInfo | None
* tree_dump / body_dump 用「去掉注释、压缩空白」的规范化文本，
  用于判定「仅注释格式变化」以及函数体是否被真改
* 非 Python 语言**不使用**调用方传入的 known_tables —— 那是 test_admin 自己的
  information_schema，与被分析仓库不是同一个库；改为从源码启发式提表名
* 路由映射（PHP 的 route/*.php -> controller）按 head 提交树构建，
  base 侧新增/删除的路由由路由文件自身的 diff 检出

支持：AUTO（按文件后缀自动识别）/ PYTHON / PHP / JAVA
"""
import re
import subprocess
from collections import defaultdict

AUTO, PYTHON, PHP, JAVA = 'AUTO', 'PYTHON', 'PHP', 'JAVA'
SUPPORTED = (AUTO, PYTHON, PHP, JAVA)
EXTENSIONS = {PYTHON: ('.py',), PHP: ('.php',), JAVA: ('.java',)}
ALL_EXT = ('.py', '.php', '.java')
SKIP_DIR_RE = re.compile(
    r'(?i)(^|/)(vendor|node_modules|target|build|dist|\.git|__pycache__)/')
MAX_INDEX_FILES = 2200

# 现阶段监听目标是「接口相关」的后端变更：前端页面与静态资源不纳入监听对象。
# 这些文件既不参与影响分析，也不写进变更文件列表（避免详情页出现大量「无 diff 内容」）。
FRONTEND_ASSET_EXT = (
    '.js', '.jsx', '.mjs', '.cjs', '.ts', '.tsx', '.vue', '.svelte',
    '.css', '.scss', '.sass', '.less', '.styl', '.html', '.htm',
    '.png', '.jpg', '.jpeg', '.gif', '.svg', '.ico', '.webp', '.bmp',
    '.woff', '.woff2', '.ttf', '.eot', '.map', '.mp3', '.mp4',
)


def is_frontend_asset(path):
    """前端页面 / 静态资源：不纳入代码变更监听（当前只关注接口相关后端变更）。"""
    return bool(path) and path.lower().endswith(FRONTEND_ASSET_EXT)

LABELS = {
    AUTO: '自动识别', PYTHON: 'PYTHON', PHP: 'PHP', JAVA: 'JAVA',
}


def normalize(value):
    v = str(value or '').strip().upper()
    return v if v in SUPPORTED else AUTO


def label(value):
    return LABELS.get(normalize(value), '自动识别')


def is_source(path, lang):
    """该路径是否属于指定语言、且不是依赖/测试目录。"""
    if not path or SKIP_DIR_RE.search(path):
        return False
    low = path.lower()
    exts = EXTENSIONS.get(lang)
    if exts:
        return low.endswith(exts)
    return low.endswith(ALL_EXT)


# ---------------------------------------------------------------------------
# git 批量读取（大仓库避免上千次 git show 子进程）
# ---------------------------------------------------------------------------
def _git(repo, *args, timeout=120):
    p = subprocess.run(['git', '-C', repo, '-c', 'core.quotepath=false'] + list(args),
                       capture_output=True, timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError('git %s 失败: %s' % (
            ' '.join(args), p.stderr.decode('utf-8', 'replace')[:300]))
    return p.stdout.decode('utf-8', 'replace')


def _tree(repo, ref):
    """返回 [(blob_oid, path)]，一次 ls-tree。"""
    out = []
    for line in _git(repo, 'ls-tree', '-r', ref, timeout=120).splitlines():
        if '\t' not in line:
            continue
        meta, path = line.split('\t', 1)
        parts = meta.split()
        if len(parts) == 3 and parts[1] == 'blob':
            out.append((parts[2], path))
    return out


def read_sources(repo, ref, entries, wanted):
    """用 git cat-file --batch 一次读取多个 blob，返回 {path: 文本}。"""
    wanted = [p for p in wanted if p]
    wanted_set = set(wanted)
    oid_by_path = {p: o for o, p in entries if p in wanted_set}
    ordered = [p for p in wanted if p in oid_by_path]
    if not ordered:
        return {}
    payload = ''.join(oid_by_path[p] + '\n' for p in ordered).encode('ascii')
    proc = subprocess.Popen(['git', '-C', repo, 'cat-file', '--batch'],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE)
    try:
        stdout, _ = proc.communicate(payload, timeout=300)
    except subprocess.TimeoutExpired:
        proc.kill()
        raise RuntimeError('git cat-file --batch 超时')
    res, pos = {}, 0
    for path in ordered:
        nl = stdout.find(b'\n', pos)
        if nl < 0:
            break
        header = stdout[pos:nl].decode('ascii', 'replace').split()
        pos = nl + 1
        if len(header) < 3 or header[1] != 'blob':
            continue
        size = int(header[2])
        res[path] = stdout[pos:pos + size].decode('utf-8', 'replace')
        pos += size + 1  # 每个对象后有一个分隔换行
    return res


def _show(repo, ref, path):
    p = subprocess.run(['git', '-C', repo, 'show', '%s:%s' % (ref, path)],
                       capture_output=True, timeout=30)
    return p.stdout.decode('utf-8', 'replace') if p.returncode == 0 else ''


# ---------------------------------------------------------------------------
# 语言识别 / 文件扫描 / 上下文
# ---------------------------------------------------------------------------
def detect(paths):
    counts = {PYTHON: 0, PHP: 0, JAVA: 0}
    for p in paths:
        if SKIP_DIR_RE.search(p):
            continue
        low = p.lower()
        for lang, exts in EXTENSIONS.items():
            if low.endswith(exts):
                counts[lang] += 1
                break
    if not any(counts.values()):
        return PYTHON, counts  # 保持旧行为
    return max(counts, key=lambda k: counts[k]), counts


def _priority(path, lang):
    low = '/' + path.lower()
    if lang == PHP:
        keys = ('/route/', '/controller/', '/validate/', '/services/', '/dao/', '/model/')
    elif lang == JAVA:
        keys = ('/controller/', '/service/', '/mapper/', '/dto/', '/entity/', '/model/')
    else:
        keys = ('/routers/', '/ai/', '/')
    for i, k in enumerate(keys):
        if k in low:
            return (i, path)
    return (len(keys), path)


def scan_paths(entries, lang):
    paths = [p for _, p in entries if is_source(p, lang)]
    if lang == PYTHON:
        src_only = [p for p in paths if p.startswith('src/')]
        if src_only:
            paths = src_only  # 与旧实现一致：FastAPI 只索引 src/
    paths = sorted(paths, key=lambda p: _priority(p, lang))
    return paths[:MAX_INDEX_FILES]


def build_context(repo, ref, project_type=AUTO):
    """一次扫描提交树，产出索引所需的全部上下文。"""
    requested = normalize(project_type)
    entries = _tree(repo, ref)
    all_paths = [p for _, p in entries]
    if requested == AUTO:
        lang, counts = detect(all_paths)
    else:
        lang, counts = requested, {}

    paths = scan_paths(entries, lang)
    sources = read_sources(repo, ref, entries, paths)
    ctx = {
        'lang': lang, 'requested': requested, 'detect_counts': counts,
        'paths': paths, 'sources': sources, 'entries': entries,
        'mounts': {}, 'php_routes': {}, 'controller_root': '',
    }

    if lang == PYTHON:
        from . import analyzer
        main_src = sources.get('src/main.py') or _show(repo, ref, 'src/main.py')
        ctx['mounts'] = analyzer.load_mounts(main_src or '')
    elif lang == PHP:
        route_paths = [p for p in all_paths if is_source(p, PHP) and _is_route_file(p)]
        route_sources = read_sources(repo, ref, entries, route_paths)
        ctx['controller_root'] = _controller_root(all_paths)
        ctx['php_routes'] = parse_php_routes(route_sources, ctx['controller_root'],
                                             set(all_paths))
        # 验证器索引按「命名空间路径」建，不能按类名建：
        # 不同目录下同名验证器（CreatorExtractValidate 在 api/tangmi 与 merchant
        # 各有一份）按类名索引会互相覆盖，取到错的那份字段集。
        ctx['validate_registry'] = _build_validate_registry(all_paths, sources)
    return ctx


# ---------------------------------------------------------------------------
# 词法：注释剥离 / 掩码（用于括号配平）
# ---------------------------------------------------------------------------
def _lex(src, php, mask_strings):
    """返回与 src 等长的文本。注释恒被抹成空格；字符串内容按需抹掉。

    引号本身保留，换行保留（保证行号与括号配平不受影响）。
    """
    out = list(src)
    i, n = 0, len(src)
    while i < n:
        c = src[i]
        if c in ("'", '"'):
            quote, i = c, i + 1
            while i < n:
                if src[i] == '\\' and i + 1 < n:
                    if mask_strings:
                        out[i] = out[i + 1] = ' '
                    i += 2
                    continue
                if src[i] == quote:
                    i += 1
                    break
                if mask_strings and src[i] != '\n':
                    out[i] = ' '
                i += 1
            continue
        if src.startswith('//', i) or (php and c == '#'):
            j = src.find('\n', i)
            j = n if j < 0 else j
            for k in range(i, j):
                if out[k] != '\n':
                    out[k] = ' '
            i = j
            continue
        if src.startswith('/*', i):
            j = src.find('*/', i + 2)
            j = n if j < 0 else j + 2
            for k in range(i, j):
                if out[k] != '\n':
                    out[k] = ' '
            i = j
            continue
        i += 1
    return ''.join(out)


def norm_text(src, php=True):
    """去注释 + 压缩空白，保留字符串内容（字符串改动仍然算「真改」）。"""
    return re.sub(r'\s+', ' ', _lex(src, php, False)).strip()


def _blocks(src, php, head_re):
    """按 head_re 找函数/方法头，用掩码括号配平切出函数体。

    返回 [{name, args, lineno, end_lineno, body, head}]
    """
    masked = _lex(src, php, True)
    out = []
    for m in head_re.finditer(masked):
        brace = masked.find('{', m.end())
        if brace < 0 or brace - m.end() > 300:
            continue
        depth, end = 0, None
        for i in range(brace, len(masked)):
            if masked[i] == '{':
                depth += 1
            elif masked[i] == '}':
                depth -= 1
                if depth == 0:
                    end = i
                    break
        if end is None:
            continue
        out.append({
            'name': m.group(1), 'args': (m.group(2) or '').strip(),
            'lineno': src.count('\n', 0, m.start()) + 1,
            'end_lineno': src.count('\n', 0, end) + 1,
            'body': src[m.start():end + 1], 'head': m.group(0),
        })
    return out


def _calls(text, php=True):
    """近似提取调用名，供 index.callers 反查调用链。"""
    out = set()
    for m in re.finditer(r'->\s*([A-Za-z_]\w*)\s*\(', text):
        out.add(m.group(1))
    for m in re.finditer(r'([A-Za-z_]\w*)::\s*([A-Za-z_]\w*)\s*\(', text):
        out.add(m.group(2))
    for m in re.finditer(r'(?<![\w$>:])([A-Za-z_]\w{2,})\s*\(', text):
        name = m.group(1)
        noise = {'if', 'for', 'foreach', 'while', 'switch', 'catch', 'isset', 'empty',
                 'array', 'count', 'strlen', 'intval', 'implode', 'explode', 'is_array',
                 'return', 'echo', 'print', 'function', 'new', 'class', 'public',
                 'private', 'protected', 'static', 'try', 'list', 'unset', 'sprintf',
                 'json_encode', 'json_decode', 'trim', 'in_array', 'strtolower'}
        if name not in noise:
            out.add(name)
    return out


def _strip_head(body):
    """切掉函数头（到第一个 `{` 为止），避免 `function apply(` 被 _calls 当成本函数调用。

    以前为了防止这类自环，ProjectIndex 直接按 `name == fi.name` 过滤整个调用名，
    结果把 `controller::apply()` 里真实的 `$this->services->apply()` 一起删掉（#14）。
    """
    i = body.find('{')
    return body[i + 1:] if i >= 0 else body


_PHP_VAR_PROP = re.compile(
    r'(?is)@var\s+([A-Za-z_\\]\w*)[^@]{0,160}?\$\s*([A-Za-z_]\w*)\s*;')
_PHP_CTOR = re.compile(r'(?i)function\s+__construct\s*\(([^)]*)\)')
_PHP_TYPED_VAR = re.compile(r'([A-Za-z_\\]\w*)\s+\$([A-Za-z_]\w*)')
_PHP_RECV_CALL = re.compile(r'\$this->([A-Za-z_]\w*)->\s*([A-Za-z_]\w*)\s*\(')
_PHP_STATIC_CALL = re.compile(r'\b([A-Za-z_]\w*)::\s*([A-Za-z_]\w*)\s*\(')
_JAVA_RECV_CALL = re.compile(r'\b([A-Za-z_]\w*)\.\s*([A-Za-z_]\w*)\s*\(')


def _php_receiver_types(src):
    """{属性名: 短类名}，依据 `@var` 注解与构造函数类型注入。"""
    out = {}
    for m in _PHP_VAR_PROP.finditer(src):
        out[m.group(2)] = m.group(1).split('\\')[-1]
    cm = _PHP_CTOR.search(src)
    if cm:
        for m in _PHP_TYPED_VAR.finditer(cm.group(1)):
            out.setdefault(m.group(2), m.group(1).split('\\')[-1])
    return out


def _php_receiver_decl(src):
    """把类型声明原文留作 AI 复核证据（@var / 构造注入行）。"""
    out = []
    for line in src.splitlines():
        s = line.strip()
        if '@var' in s or 'function __construct' in s:
            out.append(s[:160])
        if len(out) >= 2:
            break
    return ' | '.join(out)


def _typed_calls(text, receiver_types, php=True, owner_class=''):
    """产出 `Class::method` 形式的调用边；解析不出 receiver 类的调用不产出。

    这是区分「同名不同类」的关键：`$this->services->apply()` 在 CreatorExtract
    里是 CreatorExtractServices::apply，在 Creator 里才是 CreatorServices::apply。
    """
    out = set()
    if php:
        for m in _PHP_RECV_CALL.finditer(text):
            cls = (receiver_types or {}).get(m.group(1))
            if cls:
                out.add('%s::%s' % (cls, m.group(2)))
        for m in _PHP_STATIC_CALL.finditer(text):
            cls = m.group(1)
            if cls.lower() in ('self', 'static', 'parent'):
                cls = owner_class or cls
            out.add('%s::%s' % (cls, m.group(2)))
    else:
        for m in _JAVA_RECV_CALL.finditer(text):
            cls = (receiver_types or {}).get(m.group(1))
            if not cls and m.group(1)[:1].isupper():
                cls = m.group(1)
            if cls:
                out.add('%s::%s' % (cls, m.group(2)))
    return out


# ---------------------------------------------------------------------------
# PHP（ThinkPHP 6 风格）
# ---------------------------------------------------------------------------
PHP_VERBS = {
    'get': 'GET', 'post': 'POST', 'put': 'PUT', 'delete': 'DELETE',
    'patch': 'PATCH', 'options': 'OPTIONS', 'head': 'HEAD', 'any': 'ANY',
    'rule': 'ANY',
}
PHP_FUNC_HEAD = re.compile(
    r'(?im)^[ \t]*(?:(?:public|protected|private|static|final|abstract)\s+)*'
    r'function\s+([A-Za-z_]\w*)\s*\(([^)]*)\)')
PHP_TABLE_CALL = re.compile(
    r"(?i)\b(?:Db::(?:name|table)|->(?:name|table)|db)\s*\(\s*['\"]([A-Za-z_]\w*)['\"]\s*\)")
PHP_DB_CHAIN = re.compile(
    r"(?i)Db::(?:name|table)\s*\(\s*['\"]([A-Za-z_]\w*)['\"]\s*\)([^;]{0,400})")
PHP_SQL_LITERAL = re.compile(
    r"(?is)['\"]((?:select|insert\s+into|replace\s+into|update|delete\s+from)\b[^'\"]{6,})['\"]")
SQL_TABLE_FROM = re.compile(
    r'(?is)\b(?:insert\s+(?:ignore\s+)?into|replace\s+into|update|delete\s+from|from|join)'
    r'\s+[`"\[\]]?([A-Za-z_][A-Za-z0-9_]*)')


def _is_route_file(path):
    low = '/' + path.lower()
    if '/config/' in low:  # config/route.php 是框架配置，不是路由定义
        return False
    return '/route/' in low or low.endswith('/route.php')


def _controller_root(paths):
    roots = set()
    for p in paths:
        m = re.search(r'(?i)^(.*?/app/controller/)', p)
        if m:
            roots.add(m.group(1))
    return sorted(roots)[0] if roots else ''


_PHP_USE_RE = re.compile(
    r'(?im)^\s*use\s+(?!function\b|const\b)([A-Za-z_\\][\w\\]*)\s*'
    r'(?:as\s+([A-Za-z_]\w*))?\s*;')
# ThinkPHP 常见写法：Route::post('album/create_by_code', Album::class . '/createByCode')
# verb_re 的第三组会截出 `Album::class . '/createByCode'`，这里把它还原成
# 「完整类名 + 方法名」，再由 parse_php_routes 用提交树定位真实 controller 文件。
_PHP_CLASS_TARGET_RE = re.compile(
    r"^\s*([A-Za-z_]\w*)::class\s*\.\s*['\"]\s*[/@]?([^'\"]+?)\s*['\"]\s*$")


def _php_imports(src):
    """收集路由文件的 `use` 短类名 → 完整命名空间（支持 `use X as Y;`）。"""
    out = {}
    for line in (src or '').splitlines():
        m = _PHP_USE_RE.match(line)
        if m:
            full = m.group(1).lstrip('\\')
            out[m.group(2) or full.split('\\')[-1]] = full
    return out


def _class_to_file(full_ns, root, known_files=None):
    """把 `app\\controller\\api\\tangmi\\Album` 映射到提交树里真实存在的文件。

    只认 controller_root 之下的路径；映射不到就返回空串（宁可漏挂路由，
    也不要像旧实现那样把 `Album::class` 拼成不存在的垃圾文件，污染 by_controller）。
    """
    segs = [s for s in (full_ns or '').replace('\\', '/').split('/') if s]
    low = [s.lower() for s in segs]
    if 'controller' in low:
        segs = segs[low.index('controller') + 1:]
    if not segs or not root:
        return ''
    rel = '/'.join(segs) + '.php'
    cand = root.rstrip('/') + '/' + rel
    if not known_files:
        return cand
    if cand in known_files:
        return cand
    # 命名空间段与目录大小写不完全一致时，按路径后缀做一次兜底
    for p in known_files:
        if p.lower().endswith('/' + rel.lower()):
            return p
    return ''


def _parse_route_file(src, path):
    """解析 Route::group(...) 嵌套 + Route::get/post(...) 定义。"""
    stack, routes = [], []
    imports = _php_imports(src)
    group_open = re.compile(r"(?i)Route::group\s*\(\s*(?:['\"]([^'\"]*)['\"])?")
    verb_re = re.compile(
        r"(?i)Route::(get|post|put|delete|patch|any|rule|options|head)\s*\(\s*"
        r"['\"]([^'\"]+)['\"]\s*,\s*([^,)]*)")
    close_re = re.compile(r'^\s*\}\s*\)')
    prefix_re = re.compile(r"(?i)->prefix\s*\(\s*['\"]([^'\"]+)['\"]")
    for lineno, line in enumerate(src.splitlines(), 1):
        if 'Route::group' in line and 'function' in line:
            m = group_open.search(line)
            gp = (m.group(1) if m and m.group(1) else '').strip('/')
            stack.append({'path': gp, 'routes': []})
            continue
        vm = verb_re.search(line)
        if vm:
            parts = tuple(g['path'] for g in stack if g['path']) + (vm.group(2).strip('/'),)
            url = '/' + '/'.join(p for p in parts if p)
            url = re.sub(r':([A-Za-z_]\w*)', r'{\1}', url)
            raw = vm.group(3).strip()
            cm = _PHP_CLASS_TARGET_RE.match(raw)
            class_ref = None
            if cm:
                alias, action = cm.group(1), cm.group(2).lstrip('/@').strip()
                class_ref = {'full': imports.get(alias, ''), 'alias': alias,
                             'action': action}
                target = raw
            else:
                target = raw.strip("'\"")
            rec = {
                'url': url, 'method': PHP_VERBS.get(vm.group(1).lower(), 'ANY'),
                'target': target,
                'line': lineno, 'file': path, 'prefix': None, 'text': line.strip(),
            }
            if class_ref:
                rec['class_ref'] = class_ref
            (stack[-1]['routes'] if stack else routes).append(rec)
            continue
        if close_re.match(line):
            if not stack:
                continue
            group = stack.pop()
            pm = prefix_re.search(line)
            if pm:
                for r in group['routes']:
                    if not r.get('prefix'):
                        r['prefix'] = pm.group(1)
            (stack[-1]['routes'] if stack else routes).extend(group['routes'])
    return routes


def _resolve_target(target, prefix, root, known_files=None):
    """把 Route::get('list', '/list') + prefix 解析成 (控制器文件, 方法名)。

    ThinkPHP 的 group prefix 有两种写法：
    - 完整类名：`->prefix('admin.activity.ActivityType')` + target `/list`
    - 命名空间前缀：`->prefix('api.user.')` + target `UserCfca/startAuth`
      此时 target 里的 `UserCfca` 才是控制器类名，必须拼到 prefix 后面，
      否则会定位到不存在的 `app/controller/api/user.php`，调用链整条断掉。
    """
    t = (target or '').strip().strip("'\"")
    cls, action = prefix or '', 'index'
    ctrl_seg = ''
    if t.startswith('/'):
        action = t.lstrip('/').split('/')[-1] or 'index'
    elif '@' in t:
        cls, action = t.split('@', 1)
    elif '/' in t:
        left, action = t.rsplit('/', 1)
        if left and ('.' in left or not cls):
            cls = left
        elif left and cls.endswith('.'):
            ctrl_seg = left
    elif t:
        action = t

    def build(c):
        segs = [s for s in c.replace('.', '/').replace('\\', '/').split('/') if s]
        if not segs or not root:
            return ''
        return root + '/'.join(segs) + '.php'

    primary = build(cls)
    candidates = [build(cls + ctrl_seg), primary] if ctrl_seg else [primary]
    if known_files:
        for c in candidates:
            if c and c in known_files:
                return c, action
    return (candidates[0] or ''), action


def parse_php_routes(route_sources, controller_root, known_files=None):
    """返回 {'by_controller': {(file, action): [route]}, 'all': [route]}。

    known_files 是提交树里的真实文件路径集合，用来在多种候选写法里挑中实际存在的
    控制器文件；不传时按语法规则取首选候选（保持离线单文件测试可用）。
    """
    all_routes = []
    for path, src in (route_sources or {}).items():
        all_routes.extend(_parse_route_file(src, path))
    by_controller = defaultdict(list)
    for r in all_routes:
        cref = r.get('class_ref')
        if cref:
            # `Foo::class . '/action'` 由 use 语句还原成真实 controller；
            # 还原失败就跳过，绝不挂到 `Foo::class` 拼出来的垃圾 key 上。
            cfile = _class_to_file(cref['full'], controller_root, known_files)
            action = cref['action']
            r['controller_file'], r['action'] = cfile, action
            if cfile:
                by_controller[(cfile, action)].append(r)
            continue
        cfile, action = _resolve_target(r['target'], r.get('prefix'),
                                        controller_root, known_files)
        r['controller_file'], r['action'] = cfile, action
        if cfile:
            by_controller[(cfile, action)].append(r)
    return {'by_controller': dict(by_controller), 'all': all_routes}


def _php_sql_by_table(text):
    out = {}
    for m in PHP_DB_CHAIN.finditer(text):
        table, chain = m.group(1).lower(), m.group(2)
        verb = 'select'
        for op, pat in (('insert', r'->\s*insert'), ('update', r'->\s*update'),
                        ('delete', r'->\s*delete')):
            if re.search(pat, chain, re.I):
                verb = op
                break
        stmt = {
            'insert': 'insert into %s', 'update': 'update %s',
            'delete': 'delete from %s', 'select': 'select * from %s',
        }[verb] % table
        out.setdefault(table, []).append(stmt)
    for s in PHP_SQL_LITERAL.findall(text):
        flat = re.sub(r'\s+', ' ', s).strip()
        for tm in SQL_TABLE_FROM.finditer(flat):
            out.setdefault(tm.group(1).lower(), []).append(flat[:300])
    for tm in PHP_TABLE_CALL.finditer(text):
        out.setdefault(tm.group(1).lower(), ['select * from %s' % tm.group(1).lower()])
    return {t: sorted(set(v)) for t, v in out.items()}


def _php_params(args_text, body):
    """PHP 控制器方法没有类型化入参，主要从 request->param([...]) 取 Query 名。"""
    out, seen = [], set()

    def add(name, type_str=''):
        name = (name or '').strip()
        if not name or name in seen or not re.match(r'^\w+$', name):
            return
        seen.add(name)
        out.append({'name': name, 'type': type_str, 'default': ''})

    for m in re.finditer(r'\$\{?(\w+)', args_text or ''):
        name = m.group(1)
        if re.search(r'(?i)(Services?|Dao|Model|App|Request|Controller|Validate)$', name):
            continue
        add(name)
    # params([['task_id', 0], ['name', ''], ...]) / param(['a', 'b'])
    # 旧实现只认一层方括号，遇到嵌套数组（ThinkPHP 常见的 [name, default] 写法）
    # 会在第一个 ] 处截断；且 params 的 s 未被接受，整段漏掉。
    # 用 re.S 跨行 + 非贪婪匹配到最近的 ])，再分别取嵌套/平铺两种写法的字段名。
    # 允许 ] 后还有第二参数：params(['start', 'stop'], true) / params([...], true)
    for m in re.finditer(r"(?i)\bparams?\s*\(\s*\[(?P<list>.+?)\]\s*(?:,[^)]*)?\)",
                         body or '', re.S):
        chunk = m.group('list')
        for q in re.finditer(r"\[\s*['\"]([A-Za-z_]\w*)['\"]\s*,", chunk):
            add(q.group(1))
        for q in re.finditer(r"['\"]([A-Za-z_]\w*)['\"]", chunk):
            add(q.group(1))
    # param('task_id', 0) / param('task_id') / input('task_id', 'x')
    # 旧实现要求引号后紧跟 ')'，带默认值第二参数的写法（本项目最常见）全部漏掉，
    # 例如 accept() 的 $this->request->param('task_id', 0) 就因此解析不出 task_id。
    for m in re.finditer(r"(?i)\bparam\s*\(\s*['\"]([A-Za-z_]\w*)['\"]", body or ''):
        add(m.group(1))
    # 框架分页辅助方法：[$page, $limit] = $this->getPage();（仓库 400+ 处）
    # HTTP 参数名固定是 page / limit，与局部变量名无关（有的写成 $listRows），
    # 所以不能按变量名推断，必须固定写死这两个名字。
    if re.search(r'(?i)->\s*getPage\s*\(', body or ''):
        add('page', 'int')
        add('limit', 'int')
    return out[:12]


def _validate_meta(rule_text):
    rules = [x.strip() for x in (rule_text or '').split('|')]
    meta = {'type': 'str', 'required': False, 'default': '',
            'constraints': {}, 'enum': []}
    for r in rules:
        low = r.lower()
        if low in ('require', 'required', 'notblank', 'notnull'):
            meta['required'] = True
        elif low.startswith('max:'):
            meta['constraints']['max_length'] = r.split(':', 1)[1]
        elif low.startswith('min:') and re.match(r'^\d+$', r.split(':', 1)[1]):
            meta['constraints']['ge'] = r.split(':', 1)[1]
        elif low.startswith('in:'):
            meta['enum'] = [v for v in r.split(':', 1)[1].split(',') if v]
        elif low == 'float':
            meta['type'] = 'float'
        elif low in ('integer', 'number', 'int'):
            meta['type'] = 'int'
        elif low in ('array', 'list'):
            meta['type'] = 'list'
        elif low in ('boolean', 'bool'):
            meta['type'] = 'bool'
    return meta


def _php_class_rules(src, class_name):
    """解析 ThinkPHP 验证器的 $rule 全量规则与 $scene 场景分组。

    返回 (fields, field_meta, scenes)：
      scenes = {'album': ['task_id', 'name', ...], 'sign': [...], ...}

    ThinkPHP 同一个验证器类可用 scene('x') 切换不同字段集。只读 $rule 会把
    CocreateValidate 的资质字段（qual_type/...）当成 album_create 的入参——
    该方法实际调用 scene('album')，字段是 task_id/name/cover_code/...。
    """
    m = re.search(r'(?is)protected\s+\$rule\s*=\s*\[(.*?)\]\s*;', src)
    fields, field_meta = {}, {}
    if not m:
        return fields, field_meta, {}
    for fm in re.finditer(r"['\"]([^'\"]+)['\"]\s*=>\s*['\"]([^'\"]*)['\"]", m.group(1)):
        key, rule = fm.group(1), fm.group(2)
        name = key.split('|')[0].strip()
        if not re.match(r'^\w+$', name):
            continue
        fields[name] = (rule, '')
        field_meta[name] = _validate_meta(rule)

    scenes = {}
    sm = re.search(r'(?is)protected\s+\$scene\s*=\s*\[(.*?)\]\s*;', src)
    if sm:
        for one in re.finditer(r"['\"]([A-Za-z_]\w*)['\"]\s*=>\s*\[([^\]]*)\]",
                               sm.group(1), re.S):
            scenes[one.group(1)] = re.findall(r"['\"]([A-Za-z_]\w*)['\"]", one.group(2))
    return fields, field_meta, scenes


def _php_validate_scene(body):
    """从控制器方法体提取 $validate->scene('album') 的场景名。

    没有显式 scene() 调用（直接 check）时返回 ''，表示使用 $rule 全量字段。
    """
    m = re.search(r"->\s*scene\s*\(\s*['\"]([A-Za-z_]\w*)['\"]\s*\)", body or '')
    return m.group(1) if m else ''


# ---------------------------------------------------------------------------
# PHP 验证器归属：按证据链解析，不靠类名猜
# ---------------------------------------------------------------------------
# 旧实现：拿不到证据时退化成「控制器类名 + Validate」，只要全仓存在同名类就
# 挂上去。实测 66 次按名猜测里 61 次目录不符、53 个控制器全部跨目录误配
# （admin/activity/Order.php 被挂到 api/tangmi/OrderValidate.php，字段完全无关）。
# 正确做法是只认代码里能查到的归属证据，认不出就不挂（宁可少给字段，不给错字段）。
_PHP_USE_IMPORT = re.compile(
    r'(?im)^\s*use\s+(?P<fqcn>[A-Za-z_][\w\\]*(?:\\[A-Za-z_]\w*)*)\s*'
    r'(?:as\s+(?P<alias>[A-Za-z_]\w*))?\s*;')


def _php_validate_ns(file_path):
    """从验证器文件路径推出命名空间相对路径。

    server/app/validate/api/tangmi/OrderValidate.php -> api/tangmi/OrderValidate
    """
    p = (file_path or '').replace('\\', '/')
    i = p.lower().find('/validate/')
    if i < 0:
        return ''
    rest = p[i + len('/validate/'):]
    if rest.lower().endswith('.php'):
        rest = rest[:-4]
    return rest.replace('/', '\\')


def _build_validate_registry(all_paths, sources):
    """建立「验证器命名空间 -> 文件」与「类名 -> 命名空间列表」两张索引。

    返回：
      by_ns: {'api\\tangmi\\OrderValidate': 'server/app/validate/api/tangmi/OrderValidate.php'}
      by_class: {'OrderValidate': ['api\\tangmi\\OrderValidate', ...]}
      files:   {文件路径: 源码}   （仅验证器目录下的文件）
    """
    by_ns, by_class, files = {}, {}, {}
    for path in all_paths or []:
        ns = _php_validate_ns(path)
        if not ns:
            continue
        if path not in sources:
            continue  # 未进入索引范围（超出 MAX_INDEX_FILES）就不参与归属判定
        by_ns[ns] = path
        files[path] = sources.get(path) or ''
        stem = ns.rsplit('\\', 1)[-1]
        by_class.setdefault(stem, []).append(ns)
    return {'by_ns': by_ns, 'by_class': by_class, 'files': files}


def _php_use_map(src):
    """解析文件头部的 use 导入，返回 {短名: 完整命名空间}（只保留验证器相关）。

    use app\\validate\\api\\tangmi\\OrderValidate;  ->  {'OrderValidate': 'app\\validate\\api\\tangmi\\OrderValidate'}
    """
    out = {}
    for m in _PHP_USE_IMPORT.finditer(src or ''):
        fqcn = m.group('fqcn')
        if '\\validate\\' not in fqcn.lower() and not fqcn.lower().endswith('\\validate'):
            continue
        short = m.group('alias') or fqcn.rsplit('\\', 1)[-1]
        out[short] = fqcn
    return out


def _resolve_php_validate(body, args_text, class_name, ctx, use_map):
    """解析某个控制器方法实际使用的验证器。

    证据从强到弱：
      1. 方法签名类型标注   create(AlbumValidate $validate)
      2. 方法体 ::class      AlbumValidate::class
      3. 方法体 new          new AlbumValidate()
      4. validate('XxxValidate')
      5. 控制器 use 导入的唯一验证器（仅当该方法确实有 scene/check 校验动作）

    返回「验证器目录下的相对命名空间」（如 api\\tangmi\\OrderValidate），
    同一短类名在不同目录下有多份时靠它消歧；返回 '' 表示证据不足，不挂任何验证器。
    """
    reg = ctx.get('validate_registry') or {}
    by_class = reg.get('by_class') or {}

    def _pick(short):
        """短类名 -> 唯一命名空间（同名多份且无法消歧时返回 ''）。"""
        cands = by_class.get(short) or []
        if not cands:
            return ''
        if len(cands) == 1:
            return cands[0]
        # 同名多份：靠控制器 use 导入的命名空间消歧
        fqcn = (use_map or {}).get(short)
        if fqcn:
            tail = fqcn.split('validate\\')[-1] if 'validate\\' in fqcn.lower() else fqcn
            tail = tail.lower()
            hit = [ns for ns in cands if ns.lower() == tail]
            if len(hit) == 1:
                return hit[0]
        return ''  # 认不准就不认

    def _first(patterns, text):
        for pat in patterns:
            m = re.search(pat, text or '')
            if m:
                ns = _pick(m.group(1))
                if ns:
                    return ns
        return ''

    # 1) 方法签名类型标注：public function create(AlbumValidate $validate)
    ns = _first([r'([A-Za-z_]\w*Validate)\s+\$[A-Za-z_]\w*'], args_text)
    if ns:
        return ns
    # 2) ::class
    ns = _first([r'\b([A-Za-z_]\w*Validate)\s*::\s*class'], body)
    if ns:
        return ns
    # 3) new XxxValidate()
    ns = _first([r'\bnew\s+([A-Za-z_]\w*Validate)\s*\('], body)
    if ns:
        return ns
    # 4) validate('XxxValidate')
    ns = _first([r"(?i)validate\s*\(\s*['\"]([A-Za-z_]\w*Validate)['\"]"], body)
    if ns:
        return ns

    # 5) 只有 ->scene()/->check() 校验动作时，用控制器 use 导入里唯一的验证器。
    #    控制器导入了多个验证器说明本方法可能用其中任一个，认不准就不挂。
    if re.search(r'->\s*(scene|check|rule|message)\s*\(', body or ''):
        imported = list((use_map or {}).keys())
        if len(imported) == 1:
            return _pick(imported[0])

    return ''


def parse_php_module(src, path, ctx, known=None):
    from . import analyzer as A
    info = A.ModuleInfo(path=path)
    info.tree_dump = norm_text(src, php=True)
    routes_ctx = ctx.get('php_routes') or {}
    by_ctrl = routes_ctx.get('by_controller') or {}

    if _is_route_file(path):
        # 必须解析「当前这一版」源码：若复用 ctx 里按 head 构建的路由表，
        # base/head 两版会解析出相同结果，新增/删除的路由就检不出来了。
        for r in _parse_route_file(src, path):
            fi = A.FuncInfo(
                file=path, qual='route::' + r['url'], name=r.get('action') or r['url'],
                lineno=r['line'], end_lineno=r['line'], args='',
                body_dump=norm_text(r.get('text') or '', php=True),
                calls=set(), tables=set(), sql_by_table={}, params=[],
                is_route=True, methods=(r['method'],),
                path=r['url'], full_path=r['url'], router_var='',
                route_evidence={'file': path, 'line': r['line'],
                                'text': (r.get('text') or '')[:200]})
            info.routes.append(fi)
        # 路由文件里没解析出 Route::* 时，按普通函数记录，仍能被 diff 检出
        if not info.routes:
            for fi in _php_route_fallback(src, path):
                info.funcs[fi.qual] = fi
        return info

    cm = re.search(r'(?im)^\s*(?:final\s+|abstract\s+)?class\s+([A-Za-z_]\w*)', src)
    class_name = cm.group(1) if cm else ''
    recv_types = _php_receiver_types(src)
    recv_decl = _php_receiver_decl(src)
    use_map = _php_use_map(src)
    vreg = ctx.get('validate_registry') or {}
    for b in _blocks(src, True, PHP_FUNC_HEAD):
        body = b['body']
        body_calls = _strip_head(body)
        sql_map = _php_sql_by_table(body)
        fi = A.FuncInfo(
            file=path, qual=b['name'], name=b['name'],
            lineno=b['lineno'], end_lineno=b['end_lineno'],
            args=b['args'], body_dump=norm_text(body, php=True),
            calls=_calls(body_calls), tables=set(sql_map), sql_by_table=sql_map,
            params=[], owner_class=class_name,
            typed_calls=_typed_calls(body_calls, recv_types, True, class_name),
            receiver_types=recv_types, receiver_decl=recv_decl)
        hit = by_ctrl.get((path, b['name']))
        if hit:
            r = hit[0]
            fi.is_route = True
            fi.methods = (r['method'],)
            fi.path = r['url']
            fi.full_path = r['url']
            fi.params = _php_params(b['args'], body)
            # 请求体验证器：只认代码里查得到的归属证据，认不出就不挂
            # （旧实现按「控制器类名 + Validate」猜，实测 53 个控制器全部跨目录误配）。
            vns = _resolve_php_validate(body, b['args'], class_name, ctx, use_map)
            if vns:
                fi.body_model = vns.rsplit('\\', 1)[-1]
                fi.body_model_file = (vreg.get('by_ns') or {}).get(vns, '')
                # 同一验证器不同场景字段集不同，必须记下本方法用了哪个场景
                fi.body_scene = _php_validate_scene(body)
            # 保留「这条 URL 由哪个 controller 方法处理」的注册行原文，
            # 供 AI 复核层把近似调用链变成可核对的证据。
            fi.route_evidence = {
                'file': r.get('file') or '', 'line': r.get('line') or 0,
                'text': (r.get('text') or '')[:200],
            }
        if fi.is_route:
            info.routes.append(fi)
        else:
            info.funcs[fi.qual] = fi

    if class_name:
        fields, meta, scenes = _php_class_rules(src, class_name)
        if fields:
            info.classes[class_name] = A.ClassInfo(
                file=path, name=class_name, fields=fields,
                bases=['Validate'], field_meta=meta, scenes=scenes)
    return info


def _php_route_fallback(src, path):
    """路由文件里没解析出 Route::* 时的兜底：整行作为函数体，避免完全漏检。"""
    from . import analyzer as A
    out = []
    for i, line in enumerate(src.splitlines(), 1):
        if not re.search(r'(?i)\bRoute\b', line):
            continue
        out.append(A.FuncInfo(
            file=path, qual='route::L%d' % i, name='L%d' % i,
            lineno=i, end_lineno=i, args='', body_dump=norm_text(line, php=True),
            calls=set(), tables=set(), sql_by_table={}, params=[]))
    return out


# ---------------------------------------------------------------------------
# JAVA（Spring Boot 注解风格）
# ---------------------------------------------------------------------------
JAVA_MAPPING = {
    'getmapping': 'GET', 'postmapping': 'POST', 'putmapping': 'PUT',
    'deletemapping': 'DELETE', 'patchmapping': 'PATCH', 'requestmapping': 'ANY',
}
# 注意：正则不能消耗方法体的 `{`，否则 _blocks 会从下一个 `{` 开始配平，串到后面的方法
JAVA_FUNC_HEAD = re.compile(
    r'(?m)^[ \t]*(?:public|protected)[ \t]+[^\n;{}()]+?[ \t]+'
    r'([A-Za-z_]\w*)[ \t]*\(([^)]*)\)[ \t]*(?:throws[^\n{]+)?')
JAVA_ANNOTATION = re.compile(
    r'@(Get|Post|Put|Delete|Patch|Request)Mapping\s*\(([^)]*)\)', re.I)
JAVA_PARAM = re.compile(
    r'(?:@(?:PathVariable|RequestParam|RequestBody|ModelAttribute)\s*(?:\([^)]*\))?\s*)?'
    r'([\w<>\[\],.?]+)\s+(\w+)')
JAVA_FIELD = re.compile(
    r'(?m)^\s*(?:@[\w.]+(?:\([^)]*\))?\s*)*(?:private|protected|public)\s+'
    r'([\w<>\[\],.?]+)\s+(\w+)\s*(?:=[^;]*)?;')


def _java_field_meta(src, field_line):
    anns = ' '.join(m.group(0) for m in
                    re.finditer(r'@[\w.]+(?:\([^)]*\))?', field_line))
    meta = {'type': 'str', 'required': False, 'default': '',
            'constraints': {}, 'enum': []}
    if re.search(r'(?i)@(NotNull|NotBlank|NotEmpty)', anns):
        meta['required'] = True
    mm = re.search(r'(?i)@Size\s*\([^)]*max\s*=\s*(\d+)', anns)
    if mm:
        meta['constraints']['max_length'] = mm.group(1)
    mi = re.search(r'(?i)@Min\s*\(\s*(\d+)', anns)
    if mi:
        meta['constraints']['ge'] = mi.group(1)
    ma = re.search(r'(?i)@Max\s*\(\s*(\d+)', anns)
    if ma:
        meta['constraints']['le'] = ma.group(1)
    if re.search(r'(?i)\b(int|long|Integer|Long|double|float)\b', field_line):
        meta['type'] = 'int'
    if re.search(r'(?i)\b(boolean|Boolean)\b', field_line):
        meta['type'] = 'bool'
    if re.search(r'(?i)\b(List|Set|Collection)\b', field_line):
        meta['type'] = 'list'
    return meta


def _java_sql_by_table(text):
    out = {}
    for m in re.finditer(r'(?i)@(?:TableName|Table)\s*\(\s*(?:name\s*=\s*)?["\']([\w.]+)["\']', text):
        out.setdefault(m.group(1).lower(), []).append('select * from %s' % m.group(1).lower())
    for s in re.findall(r'"((?:select|insert\s+into|update|delete\s+from)\b[^"]{6,})"',
                        text, re.I | re.S):
        flat = re.sub(r'\s+', ' ', s).strip()
        for tm in SQL_TABLE_FROM.finditer(flat):
            out.setdefault(tm.group(1).lower(), []).append(flat[:300])
    return {t: sorted(set(v)) for t, v in out.items()}


def _java_params(args_text):
    out = []
    for part in (args_text or '').split(','):
        part = part.strip()
        if not part:
            continue
        m = JAVA_PARAM.search(part)
        if not m:
            continue
        type_str, name = m.group(1), m.group(2)
        if re.search(r'(?i)(Request|Response|Session|Principal|Model|BindingResult)$', type_str):
            continue
        out.append({'name': name, 'type': type_str, 'default': ''})
    return out[:12]


def parse_java_module(src, path, ctx, known=None):
    from . import analyzer as A
    info = A.ModuleInfo(path=path)
    info.tree_dump = norm_text(src, php=False)
    cm = re.search(r'(?m)^\s*(?:public\s+)?(?:final\s+)?class\s+([A-Za-z_]\w*)', src)
    class_name = cm.group(1) if cm else ''
    class_mapping = ''
    cmm = re.search(r'@RequestMapping\s*\(\s*["\']([^"\']+)["\']', src)
    if cmm and re.search(r'@(?:RestController|Controller|RequestMapping)', src[:cmm.start()]):
        class_mapping = cmm.group(1)
    is_controller = bool(re.search(r'@(?:RestController|Controller)\b', src))

    if not is_controller:
        fields, meta = {}, {}
        for fm in JAVA_FIELD.finditer(src):
            type_str, name = fm.group(1), fm.group(2)
            fields[name] = (type_str, '')
            meta[name] = _java_field_meta(src, fm.group(0))
        if class_name and fields:
            info.classes[class_name] = A.ClassInfo(
                file=path, name=class_name, fields=fields,
                bases=['BaseModel'], field_meta=meta)
        return info

    lines = src.splitlines()
    recv_types = {m.group(2): m.group(1).split('.')[-1].split('<')[0].strip()
                  for m in JAVA_FIELD.finditer(src)}
    recv_decl = ' | '.join(m.group(0).strip()[:160]
                           for m in list(JAVA_FIELD.finditer(src))[:3])
    for b in _blocks(src, False, JAVA_FUNC_HEAD):
        before = '\n'.join(lines[max(0, b['lineno'] - 12):b['lineno']])
        am = None
        for am in JAVA_ANNOTATION.finditer(before):
            pass  # 取方法上方最近的一个映射注解
        if not am:
            continue
        sub = re.search(r'["\']([^"\']*)["\']', am.group(2))
        sub = sub.group(1) if sub else ''
        method = JAVA_MAPPING.get(am.group(1).lower() + 'mapping', 'ANY') \
            if am.group(1).lower() + 'mapping' in JAVA_MAPPING else 'ANY'
        full = re.sub(r'/+', '/', (class_mapping + '/' + sub).strip()) or '/'
        if not full.startswith('/'):
            full = '/' + full
        full = re.sub(r'\{(\w+):[^}]+\}', r'{\1}', full)
        sql_map = _java_sql_by_table(b['body'])
        fi = A.FuncInfo(
            file=path, qual=b['name'], name=b['name'],
            lineno=b['lineno'], end_lineno=b['end_lineno'],
            args=b['args'], body_dump=norm_text(b['body'], php=False),
            calls=_calls(_strip_head(b['body']), php=False), tables=set(sql_map),
            sql_by_table=sql_map, params=_java_params(b['args']),
            is_route=True, methods=(method,), path=sub, full_path=full,
            router_var=class_name, owner_class=class_name,
            typed_calls=_typed_calls(_strip_head(b['body']), recv_types,
                                     False, class_name),
            receiver_types=recv_types, receiver_decl=recv_decl[:200])
        info.routes.append(fi)
    return info


# ---------------------------------------------------------------------------
# 统一入口
# ---------------------------------------------------------------------------
def parse_module(src, path, ctx, known, lang=None):
    if src is None:
        return None
    lang = normalize(lang or (ctx or {}).get('lang') or AUTO)
    if lang == AUTO:
        raise ValueError('parse_module 需要已解析出的具体语言')
    if lang == PHP:
        return parse_php_module(src, path, ctx or {}, known)
    if lang == JAVA:
        return parse_java_module(src, path, ctx or {}, known)
    from . import analyzer
    return analyzer.parse_module(src, path, (ctx or {}).get('mounts') or {}, known)


def lang_notes(lang):
    """写进 Markdown 报告的「口径与局限」。"""
    common = [
        '调用链：按函数名近似匹配（深度上限 3）；PHP/JAVA 依据 `@var` / 构造函数注入解析调用点 receiver 的类名，'
        '明确「同名不同类」的关联直接剔除、类型无法判定的保留并交由 AI 复核按「结论不可信」处理；'
        '非 PYTHON 语言对 `list/detail/create` 等通用方法名限流为最多 3 个路由并降级为「建议」，避免同名误连淹没报告。',
    ]
    if lang == PHP:
        return [
            '路由解析：ThinkPHP `Route::group(...)->prefix(...)` + `Route::get/post/...`；'
            '单行 group / 动态拼接路由不识别。',
            '控制器定位：按 `prefix` + 路由第二参数反查 `app/controller/` 下的类方法；'
            '闭包路由、资源路由(`Route::resource`)不识别。',
            '数据表：识别 `Db::name/table(...)` 链式 insert/update/delete/select 与原生 SQL；'
            '不使用本系统数据库的表名白名单（与被分析仓库不是同一个库）。',
            '字段约束：来自 `*Validate` 类的 `protected $rule`（require/max/min/in 等）。',
        ] + common
    if lang == JAVA:
        return [
            '路由解析：Spring `@RestController` + 类/方法级 `@RequestMapping` 与 `@GetMapping` 等；'
            'XML 配置路由、动态注册不识别。',
            '字段约束：来自 DTO/Entity 字段上的 `@NotNull/@Size/@Min/@Max`。',
            '数据表：识别 `@TableName/@Table` 与原生 SQL 字符串；MyBatis XML 未解析。',
        ] + common
    return [
        '路由解析：`@router.*` + `APIRouter(prefix=...)` + `main.py include_router(prefix=...)`；'
        '动态拼接路径不识别。',
    ]
