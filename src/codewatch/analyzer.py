# -*- coding: utf-8 -*-
"""代码变更影响分析（只读静态分析，不执行用例）。

输入：git 仓库本地缓存目录 + base/head 两个提交 + 项目类型
输出：结构化影响面（接口/模型/表/共享函数）+ 每个接口的具体回归建议

依赖：git 可执行文件、Python 标准库 ast。不依赖数据库；覆盖信息由调用方通过 assets 传入。
多语言解析在 languages.py，按仓库的 project_type 分派（AUTO/PYTHON/PHP/JAVA）。
"""
import ast
import copy
import json
import re
import subprocess
from collections import defaultdict, deque
from dataclasses import dataclass, field

from . import languages

HTTP_METHODS = {'get', 'post', 'put', 'delete', 'patch', 'head', 'options'}
WRITE_METHODS = {'POST', 'PUT', 'DELETE', 'PATCH'}
BUILTIN_CALL_NAMES = {
    'str', 'int', 'float', 'bool', 'list', 'dict', 'set', 'tuple', 'len', 'range',
    'print', 'super', 'getattr', 'setattr', 'hasattr', 'isinstance', 'issubclass',
    'open', 'enumerate', 'zip', 'sorted', 'min', 'max', 'sum', 'any', 'all', 'type',
    'repr', 'format', 'map', 'filter', 'next', 'iter', 'id', 'hash', 'abs', 'round',
}
SQL_TABLE_RE = re.compile(
    r'(?is)\b(?:insert\s+(?:ignore\s+)?into|replace\s+into|update|delete\s+from|from|join)'
    r'\s+[`"\[\]]?([A-Za-z_][A-Za-z0-9_]*)'
)
WRITE_TABLE_RE = re.compile(
    r'(?is)\b(?:insert\s+(?:ignore\s+)?into|replace\s+into|update|delete\s+from)'
    r'\s+[`"\[\]]?([A-Za-z_][A-Za-z0-9_]*)'
)
MODULE_BLACKLIST = {
    'routers', 'src', 'fastapi', 'pydantic', 'typing', 'datetime', 'collections',
    'json', 'os', 'sys', 're', 'time', 'logging', 'pathlib', 'copy', 'math',
    'mysql', 'pymysql', 'yaml', 'httpx', 'openai', 'base', 'request',
}
# 非 Python 语言（尤其 ThinkPHP）里这些方法名在几百个类中重复，
# 按函数名反查调用链会把全仓路由都连上，需要限流 + 降级为「建议」
GENERIC_FUNC_NAMES = {
    'list', 'create', 'update', 'delete', 'detail', 'info', 'index', 'get', 'set',
    'save', 'add', 'edit', 'show', 'count', 'find', 'select', 'insert', 'search',
    'read', 'write', 'handle', 'run', 'execute', 'build', 'format', 'check', 'data',
}
MAX_CALLER_ROUTES = 8
# 调用方名字在全仓的调用点超过这个数就视为「同名歧义」，不再向上回溯。
# PHP 里 create()/index() 有几百处，继续扩散会把所有路由都串成调用链。
MAX_CALLER_FANOUT = 8

MODULE_KEYWORDS = {
    'testcases': '用例',
    'product-function-points': '功能点',
    'automation': '接口',
    'ai': 'AI',
    'tasks': '任务',
    'devprocess': '流程',
    'travel': '行程',
    'users': '用户',
    'menus': '菜单',
    'upload': '导入',
}


# ---------------------------------------------------------------------------
# git
# ---------------------------------------------------------------------------
def git(repo, *args, timeout=60):
    p = subprocess.run(['git', '-C', repo, '-c', 'core.quotepath=false'] + list(args),
                       capture_output=True, timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError('git %s 失败: %s' % (' '.join(args), p.stderr.decode('utf-8', 'replace')[:500]))
    return p.stdout.decode('utf-8', 'replace')


def git_show(repo, ref, path):
    p = subprocess.run(['git', '-C', repo, 'show', '%s:%s' % (ref, path)], capture_output=True)
    return p.stdout.decode('utf-8', 'replace') if p.returncode == 0 else None


# ---------------------------------------------------------------------------
# AST 工具
# ---------------------------------------------------------------------------
class _StripDoc(ast.NodeTransformer):
    @staticmethod
    def _strip(node):
        body = getattr(node, 'body', None)
        if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
                and isinstance(body[0].value.value, str):
            node.body = body[1:] or [ast.Pass()]

    def visit_Module(self, node):
        self._strip(node)
        self.generic_visit(node)
        return node

    def visit_FunctionDef(self, node):
        self._strip(node)
        self.generic_visit(node)
        return node

    def visit_AsyncFunctionDef(self, node):
        self._strip(node)
        self.generic_visit(node)
        return node

    def visit_ClassDef(self, node):
        self._strip(node)
        self.generic_visit(node)
        return node


def node_dump(node):
    return ast.dump(_StripDoc().visit(copy.deepcopy(node)),
                    annotate_fields=False, include_attributes=False)


def const_str(node):
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def call_names(node):
    out = set()
    for sub in ast.walk(node):
        if not isinstance(sub, ast.Call):
            continue
        f = sub.func
        if isinstance(f, ast.Name) and f.id not in BUILTIN_CALL_NAMES:
            out.add(f.id)
        elif isinstance(f, ast.Attribute):
            out.add(f.attr)
    return out


def extract_tables(text, known):
    tables = set()
    for m in SQL_TABLE_RE.finditer(text):
        name = m.group(1).lower()
        if known:
            if name in known:
                tables.add(name)
        elif '_' in name and name not in MODULE_BLACKLIST:
            tables.add(name)
    return tables


def sql_strings(node):
    for sub in ast.walk(node):
        if isinstance(sub, ast.Constant) and isinstance(sub.value, str) \
                and re.search(r'(?i)\b(select|insert|update|delete)\b', sub.value):
            yield sub.value


def sql_by_table(node, known):
    out = {}
    for s in sql_strings(node):
        for t in extract_tables(s, known):
            out.setdefault(t, []).append(re.sub(r'\s+', ' ', s).strip())
    for t in out:
        out[t] = sorted(set(out[t]))
    return out


def ops_of_table(text, table):
    ops = set()
    for op, pattern in (
        ('insert', r'(?is)\binsert\s+(?:ignore\s+)?into\s+[`"\[\]]?%s\b'),
        ('update', r'(?is)\bupdate\s+[`"\[\]]?%s\b'),
        ('delete', r'(?is)\bdelete\s+from\s+[`"\[\]]?%s\b'),
        ('select', r'(?is)\b(?:from|join)\s+[`"\[\]]?%s\b'),
    ):
        if re.search(pattern % re.escape(table), text):
            ops.add(op)
    return ops


def parse_params(fn):
    out = []
    args = fn.args
    positional = list(args.posonlyargs) + list(args.args)
    defaults = [None] * (len(positional) - len(args.defaults)) + list(args.defaults)
    for arg, default in zip(positional, defaults):
        out.append({'name': arg.arg,
                    'type': ast.unparse(arg.annotation) if arg.annotation else '',
                    'default': ast.unparse(default) if default is not None else ''})
    for arg, default in zip(args.kwonlyargs, args.kw_defaults):
        out.append({'name': arg.arg,
                    'type': ast.unparse(arg.annotation) if arg.annotation else '',
                    'default': ast.unparse(default) if default is not None else ''})
    return out


def literal_values(ann_node):
    if isinstance(ann_node, ast.Subscript) and isinstance(ann_node.value, ast.Name) \
            and ann_node.value.id == 'Literal' and isinstance(ann_node.slice, ast.Tuple):
        return [const_str(e) for e in ann_node.slice.elts if const_str(e) is not None]
    return []


def parse_field_meta(ann_node, value_node):
    meta = {
        'type': ast.unparse(ann_node),
        'required': value_node is None,
        'default': ast.unparse(value_node) if value_node is not None else '',
        'constraints': {},
        'enum': literal_values(ann_node),
    }
    if isinstance(value_node, ast.Call) and isinstance(value_node.func, ast.Name) \
            and value_node.func.id == 'Field':
        if value_node.args and isinstance(value_node.args[0], ast.Constant) \
                and value_node.args[0].value is Ellipsis:
            meta['required'] = True
        for kw in value_node.keywords:
            if not kw.arg:
                continue
            meta['constraints'][kw.arg] = (
                kw.value.value if isinstance(kw.value, ast.Constant) else ast.unparse(kw.value))
    return meta


# ---------------------------------------------------------------------------
# 模块解析
# ---------------------------------------------------------------------------
@dataclass
class FuncInfo:
    file: str
    qual: str
    name: str
    lineno: int
    end_lineno: int
    args: str
    body_dump: str
    calls: set
    tables: set
    sql_by_table: dict = field(default_factory=dict)
    params: list = field(default_factory=list)
    hints: list = field(default_factory=list)
    is_route: bool = False
    methods: tuple = ()
    path: str = ''
    full_path: str = ''
    router_var: str = ''
    body_model: str = ''  # PHP/Java：关联的验证器/DTO 类名，供回归建议取字段约束
    # 验证器归属文件（PHP）。同一短类名可能存在于多个目录
    # （api/tangmi 与 merchant 各有一份 CreatorExtractValidate），
    # 只按类名索引会互相覆盖，必须靠文件精确定位。
    body_model_file: str = ''
    # PHP 验证器场景名（$validate->scene('album')->check(...)）。同一个验证器类
    # 的不同场景字段集完全不同（CocreateValidate.album vs .qualification），
    # 不带场景名就会把资质字段错当成纪念册入参。
    body_scene: str = ''
    route_evidence: dict = field(default_factory=dict)  # 路由注册行证据，供 AI 复核层判定调用链
    # 类归属（PHP/Java）：被改函数所属类、调用点 receiver 的类，以及「Class::method」形式的调用边。
    # 只用纯函数名做反向索引会把「同名不同类」的两个方法当成同一个（#14 的
    # CreatorServices::apply 与 CreatorExtractServices::apply 即由此误连）。
    owner_class: str = ''
    typed_calls: set = field(default_factory=set)
    receiver_types: dict = field(default_factory=dict)
    receiver_decl: str = ''


@dataclass
class ClassInfo:
    file: str
    name: str
    fields: dict
    bases: list = field(default_factory=list)
    field_meta: dict = field(default_factory=dict)
    # ThinkPHP 验证器场景表：{场景名: [字段名]}，用于按 scene 过滤请求体字段
    scenes: dict = field(default_factory=dict)


@dataclass
class ModuleInfo:
    path: str
    routers: dict = field(default_factory=dict)
    routes: list = field(default_factory=list)
    funcs: dict = field(default_factory=dict)
    classes: dict = field(default_factory=dict)
    tree_dump: str = ''


def parse_module(src, path, mounts, known_tables):
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return None
    info = ModuleInfo(path=path)
    info.tree_dump = node_dump(tree)
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call) \
                and isinstance(node.value.func, ast.Name) and node.value.func.id == 'APIRouter':
            prefix = ''
            for kw in node.value.keywords:
                if kw.arg == 'prefix' and const_str(kw.value) is not None:
                    prefix = const_str(kw.value)
            for t in node.targets:
                if isinstance(t, ast.Name):
                    info.routers[t.id] = prefix

    module_stem = path.rsplit('/', 1)[-1].replace('.py', '')
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            body_dump = node_dump(node)
            text = ast.unparse(node)
            fi = FuncInfo(
                file=path, qual=node.name, name=node.name,
                lineno=node.lineno, end_lineno=getattr(node, 'end_lineno', node.lineno),
                args=ast.unparse(node.args), body_dump=body_dump,
                calls=call_names(node), tables=extract_tables(text, known_tables),
                sql_by_table=sql_by_table(node, known_tables), params=parse_params(node),
            )
            for dec in node.decorator_list:
                if not isinstance(dec, ast.Call) or not isinstance(dec.func, ast.Attribute):
                    continue
                attr = dec.func.attr
                var = dec.func.value.id if isinstance(dec.func.value, ast.Name) else ''
                path_val = const_str(dec.args[0]) if dec.args else None
                methods = []
                if attr in HTTP_METHODS:
                    methods = [attr.upper()]
                elif attr == 'api_route':
                    for kw in dec.keywords:
                        if kw.arg == 'methods' and isinstance(kw.value, (ast.List, ast.Tuple)):
                            methods = [const_str(x).upper() for x in kw.value.elts if const_str(x)]
                if methods and path_val is not None:
                    prefix = mounts.get((module_stem, var), info.routers.get(var, ''))
                    full = re.sub(r'/+', '/', prefix + info.routers.get(var, '') + path_val) or '/'
                    fi.is_route = True
                    fi.methods = tuple(sorted(set(methods)))
                    fi.path = path_val
                    fi.full_path = full
                    fi.router_var = var
            if fi.is_route:
                info.routes.append(fi)
            else:
                info.funcs[fi.qual] = fi
        elif isinstance(node, ast.ClassDef):
            fields, field_meta = {}, {}
            for stmt in node.body:
                if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                    fields[stmt.target.id] = (
                        ast.unparse(stmt.annotation),
                        ast.unparse(stmt.value) if stmt.value is not None else '')
                    field_meta[stmt.target.id] = parse_field_meta(stmt.annotation, stmt.value)
            info.classes[node.name] = ClassInfo(
                file=path, name=node.name, fields=fields,
                bases=[ast.unparse(b) for b in node.bases], field_meta=field_meta)
    return info


def load_mounts(src):
    mounts = {}
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return mounts
    aliases = {}
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module == 'routers':
            for a in node.names:
                aliases[a.asname or a.name] = a.name
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute) \
                or node.func.attr != 'include_router' or not node.args:
            continue
        arg = node.args[0]
        if not isinstance(arg, ast.Attribute) or not isinstance(arg.value, ast.Name):
            continue
        mod = aliases.get(arg.value.id, arg.value.id)
        prefix = ''
        for kw in node.keywords:
            if kw.arg == 'prefix' and const_str(kw.value):
                prefix = const_str(kw.value)
        mounts[(mod, arg.attr)] = prefix
    return mounts


class ProjectIndex:
    def __init__(self, repo, ref, known_tables, project_type='AUTO'):
        self.repo, self.ref, self.known = repo, ref, known_tables
        self.funcs, self.routes, self.classes = {}, [], {}
        # 类名 -> ClassInfo 之外，再建一份「文件 -> ClassInfo」索引：
        # 不同目录下的同名类（同名验证器）只按类名索引会互相覆盖。
        self.classes_by_file = {}
        self.file_text, self.func_lines = {}, {}
        self.reverse = defaultdict(list)
        # 调用点无法判定 receiver 类的调用方（证据不足，A 号位须按 unknown 处理）
        self.ambiguous_callers = set()
        self.ctx = languages.build_context(repo, ref, project_type)
        self.lang = self.ctx['lang']
        self._build()
        self.route_map = {}
        for r in self.routes:
            for m in r.methods:
                k = (r.full_path, m)
                old = self.route_map.get(k)
                # PHP 里同一路由可能同时出现在 route/*.php 与 controller 中，
                # 优先保留信息更全的那个（控制器带参数 / 验证器）
                score = len(r.params) + bool(getattr(r, 'body_model', ''))
                if not old or score > len(old.params) + bool(getattr(old, 'body_model', '')):
                    self.route_map[k] = r

    def _build(self):
        # 注意：缓存仓是 --no-checkout，索引为空，不能用 git ls-files；
        # 必须从提交树列文件，并由 languages 批量读 blob（大仓库避免上千次 git show）。
        for path, src in (self.ctx.get('sources') or {}).items():
            if not src:
                continue
            self.file_text[path] = src
            mi = languages.parse_module(src, path, self.ctx, self.known, self.lang)
            if not mi:
                continue
            lines = src.splitlines()
            for fi in list(mi.funcs.values()) + mi.routes:
                key = '%s::%s' % (path, fi.qual)
                self.funcs[key] = fi
                for name in fi.calls:
                    # 函数头自环已在 languages._strip_head() 里剥掉，这里不能再按
                    # `name == fi.name` 过滤：PHP 常见写法是 controller 的 apply()
                    # 调 `$this->services->apply()`，两者同名但都是真实调用边，
                    # 一刀切会把真正的入口接口从 reverse 里删掉（#14 的教训）。
                    self.reverse[name].append(fi)
                self.func_lines[key] = '\n'.join(lines[fi.lineno - 1:fi.end_lineno])
            self.routes.extend(mi.routes)
            for c in mi.classes.values():
                self.classes[c.name] = c
                if c.file:
                    self.classes_by_file.setdefault(c.file, {})[c.name] = c

    @staticmethod
    def _class_verdict(fi, name, owner_class):
        """判断调用点是否真的调用了 owner_class 的方法。

        True  = typed_calls 里有 `owner_class::name`（明确匹配）
        False = typed_calls 里有同名方法但类不同（明确误连，#14 场景）
        None  = 解析不出 receiver 类型（证据不足，交给 A 号位按 unknown 处理）
        """
        classes = set()
        for t in (getattr(fi, 'typed_calls', ()) or ()):
            cls, _, method = str(t).partition('::')
            if method == name and cls:
                classes.add(cls)
        if not classes:
            return None
        return owner_class in classes

    def callers(self, name, depth=3, owner_class=None):
        """按调用名反查调用方；只沿名字基本唯一的调用边向上回溯。

        旧实现把每个调用方自己的名字无脑入队，PHP 大仓里 `create`/`index`
        这类同名方法一入队，reverse['create'] 就会把全仓路由都串成调用链
        （change #12 的 145 个误连入口即由此而来）。

        owner_class 非空时（被改函数所属类已知）对第一层调用方做类归属过滤：
        明确不同类的同名方法直接剔除，类型未知的标 ambiguous 保留。
        BFS 上层是间接调用，没有可核对的 receiver，不做类过滤。
        """
        seen, out = set(), []
        dq = deque([(name, 0)])
        while dq:
            cur, d = dq.popleft()
            if d >= depth:
                continue
            for fi in self.reverse.get(cur, []):
                key = '%s::%s' % (fi.file, fi.qual)
                if key in seen:
                    continue
                seen.add(key)
                if owner_class and d == 0:
                    verdict = self._class_verdict(fi, name, owner_class)
                    if verdict is False:
                        continue
                    if verdict is None:
                        self.ambiguous_callers.add(key)
                out.append(fi)
                nxt = fi.name
                if (nxt.lower() in GENERIC_FUNC_NAMES
                        or len(self.reverse.get(nxt, ())) > MAX_CALLER_FANOUT):
                    continue
                dq.append((nxt, d + 1))
        return out


# ---------------------------------------------------------------------------
# 变更解析
# ---------------------------------------------------------------------------
def changed_files(repo, base, head):
    raw = git(repo, 'diff', '--name-status', '-w', base, head)
    out = []
    for line in raw.splitlines():
        parts = line.split('\t')
        if len(parts) < 2:
            continue
        status = parts[0][:1]
        if status == 'R' and len(parts) >= 3:
            out.append(('D', parts[1]))
            out.append(('A', parts[2]))
        else:
            out.append((status, parts[-1]))
    return out


def diff_added_lines(repo, base, head, path):
    diff = git(repo, 'diff', '-U0', base, head, '--', path, timeout=30)
    out, new_line = [], 0
    for line in diff.splitlines():
        m = re.match(r'^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@', line)
        if m:
            new_line = int(m.group(1))
            continue
        if line.startswith('+') and not line.startswith('+++'):
            out.append((new_line, line[1:]))
            new_line += 1
        elif line.startswith(' '):
            new_line += 1
    return out


def analyze_file_changes(repo, base, head, path, status, ctx, known, lang=None):
    lang = lang or (ctx or {}).get('lang') or 'PYTHON'
    res = {
        'path': path, 'status': status,
        'routes_added': [], 'routes_removed': [], 'routes_changed': [],
        'funcs_added': [], 'funcs_removed': [], 'funcs_changed': [],
        'classes_changed': [], 'tables_changed': {}, 'noise': False,
    }
    old_src = git_show(repo, base, path) if status != 'A' else None
    new_src = git_show(repo, head, path) if status != 'D' else None
    old_mi = languages.parse_module(old_src, path, ctx, known, lang) if old_src is not None else None
    new_mi = languages.parse_module(new_src, path, ctx, known, lang) if new_src is not None else None
    if old_mi and new_mi and old_mi.tree_dump == new_mi.tree_dump:
        res['noise'] = True
        return res

    def key(r):
        return (r.methods, r.full_path)

    old_routes = {key(r): r for r in (old_mi.routes if old_mi else [])}
    new_routes = {key(r): r for r in (new_mi.routes if new_mi else [])}
    for k, r in new_routes.items():
        if k not in old_routes:
            res['routes_added'].append(r)
        elif r.body_dump != old_routes[k].body_dump or r.args != old_routes[k].args:
            res['routes_changed'].append((r, old_routes[k]))
    for k, r in old_routes.items():
        if k not in new_routes:
            res['routes_removed'].append(r)

    old_funcs = old_mi.funcs if old_mi else {}
    new_funcs = new_mi.funcs if new_mi else {}
    for q, f in new_funcs.items():
        if q not in old_funcs:
            res['funcs_added'].append((q, f))
        elif f.body_dump != old_funcs[q].body_dump or f.args != old_funcs[q].args:
            res['funcs_changed'].append((f, old_funcs[q]))
    for q, f in old_funcs.items():
        if q not in new_funcs:
            res['funcs_removed'].append((q, f))

    added = diff_added_lines(repo, base, head, path)
    for r, _ in res['routes_changed']:
        r.hints = [t.strip() for ln, t in added if r.lineno <= ln <= r.end_lineno and t.strip()][:10]
    for f, _ in res['funcs_changed']:
        f.hints = [t.strip() for ln, t in added if f.lineno <= ln <= f.end_lineno and t.strip()][:10]

    for new, old in list(res['funcs_changed']) + list(res['routes_changed']):
        for t in set(old.sql_by_table) | set(new.sql_by_table):
            old_s, new_s = set(old.sql_by_table.get(t, [])), set(new.sql_by_table.get(t, []))
            if old_s == new_s:
                continue
            changed = ' '.join((new_s - old_s) | (old_s - new_s))
            ops = ops_of_table(changed, t)
            # 新增的只读查询（如新查一张权限表）不算「改变了这张表的既有用法」，不计入影响面
            if not old_s and ops and ops <= {'select'}:
                continue
            res['tables_changed'].setdefault(t, set()).update(ops)

    old_cls, new_cls = (old_mi.classes if old_mi else {}), (new_mi.classes if new_mi else {})
    for name, c in new_cls.items():
        o = old_cls.get(name)
        if o and o.fields != c.fields:
            added_f = [k for k in c.fields if k not in o.fields]
            removed_f = [k for k in o.fields if k not in c.fields]
            changed_f = [k for k in c.fields if k in o.fields and c.fields[k] != o.fields[k]]
            res['classes_changed'].append({
                'name': name, 'added': added_f, 'removed': removed_f, 'changed': changed_f,
                'added_required': [k for k in added_f if not c.fields[k][1]],
            })
    return res


# ---------------------------------------------------------------------------
# 影响汇总
# ---------------------------------------------------------------------------
RELATION_ORDER = ['direct', 'new', 'removed', 'caller', 'table', 'model']


def merge_impacts(items):
    api, others = {}, []
    for i in items:
        if i['kind'] != 'api':
            others.append(i)
            continue
        k = (i['target_key'], i['method'])
        if k not in api:
            api[k] = dict(i, relations=[i['relation']])
        else:
            cur = api[k]
            if i['level'] == 'must':
                cur['level'] = 'must'
            cur['relations'].append(i['relation'])
            for r in i['reasons']:
                if r not in cur['reasons']:
                    cur['reasons'].append(r)
            if not cur.get('file') and i.get('file'):
                cur['file'], cur['line'] = i['file'], i['line']
    out = []
    for v in api.values():
        rels = list(dict.fromkeys(v['relations']))
        # 路由本体被改（direct/new/removed）时，调用链近似关联只是同一接口的冗余标签。
        # 文件解析顺序可能让 caller 先入表（#14 里 service 文件排在 controller 前面），
        # 否则关联类型会显示成「caller+direct」。
        if 'caller' in rels and any(r in ('direct', 'new', 'removed') for r in rels):
            rels = [r for r in rels if r != 'caller']
        v['relations'] = rels
        v['relation'] = sorted(rels,
                               key=lambda r: RELATION_ORDER.index(r) if r in RELATION_ORDER else 99)[0]
        v['relation_label'] = '+'.join(rels)
        out.append(v)
    return out + others


# 取「实际调用行」时排除框架通用方法，避免把 ->request->post() 当成业务调用
_NOISE_CALLEE = {
    'post', 'get', 'uid', 'userinfo', 'success', 'fail', 'app', 'request',
    'make', 'compact', 'config', 'param', 'params', 'isset', 'empty',
    'count', 'date', 'where', 'find', 'select', 'json', 'header', 'file',
}


def _call_site(index, caller, func_name):
    """返回 (命中被改函数的调用行, 该函数体内另一条业务调用行)。

    只给模型一句「按函数名近似匹配」时它必然判 unknown（证据不足）：
    这里从缓存仓源码里取出实际调用行，把近似推断变成可核对的事实。
    第二项用于揭示「这个 controller 实际调用的是别的方法」——
    同名 startAuth 之类的误连靠它才能被有据地否定。
    """
    src = (getattr(index, 'file_text', None) or {}).get(caller.file) or ''
    if not src or not func_name:
        return {}, {}
    hit_pat = re.compile(r'\b%s\s*\(' % re.escape(func_name))
    call_pat = re.compile(r'(?:->|::)\s*([A-Za-z_]\w*)\s*\(')
    lines = src.splitlines()
    lo = max(0, (getattr(caller, 'lineno', 0) or 1) - 1)
    hi = min(len(lines), getattr(caller, 'end_lineno', 0) or (lo + 1))
    hit, other = {}, {}
    for n in range(lo, max(lo, hi)):
        line = lines[n]
        if not hit and hit_pat.search(line):
            hit = {'file': caller.file, 'line': n + 1,
                   'text': line.strip()[:200]}
        if not other:
            m = call_pat.search(line)
            if m and m.group(1).lower() not in _NOISE_CALLEE:
                other = {'file': caller.file, 'line': n + 1,
                         'text': line.strip()[:200], 'callee': m.group(1)}
        if hit and other:
            break
    return hit, other


def _caller_evidence(index, changed, caller):
    """把 caller 关联的链路证据裁到字段级，供 AI 复核层判断关联是否成立。

    三段证据：路由注册行（URL → controller 方法）、controller 里真实调用行、
    被改函数定位。被改文件的 diff 片段由复核层从 result['files'] 里补。
    """
    reg = getattr(caller, 'route_evidence', None) or {}
    site, other = _call_site(index, caller, changed.name)
    kinds = []
    if reg:
        kinds.append('route_reg')
    if site:
        kinds.append('call_site')
    elif other:
        kinds.append('call_site_other')

    # #14 的关键补证：调用点 `$this->services->apply()` 里的 services 到底是什么类。
    # 以前证据里只有 `apply()` 这个名字 + changed_func 的文件路径，模型只能把
    # CreatorExtractServices::apply 脑补成被改的 CreatorServices::apply。
    owner = getattr(changed, 'owner_class', '') or ''
    recv_classes = set()
    for t in (getattr(caller, 'typed_calls', ()) or ()):
        cls, _, method = str(t).partition('::')
        if method == changed.name and cls:
            recv_classes.add(cls)
    recv = '|'.join(sorted(recv_classes))
    decl = getattr(caller, 'receiver_decl', '') or ''
    ambiguous = (('%s::%s' % (caller.file, caller.qual))
                 in getattr(index, 'ambiguous_callers', ()))
    kind = '+'.join(kinds) or 'name_only'
    if recv and owner and owner not in recv_classes:
        kind = 'class_mismatch'
    elif ambiguous or (owner and not recv):
        # 类型信息不足时不能把「同名调用」当成链路齐备的正证，交给 A 走 unknown
        kind = 'ambiguous'
    return {
        'evidence_kind': kind,
        'receiver_type': recv,
        'changed_class': owner,
        'receiver_decl': decl[:200],
        'route_reg': ('%s:%s  %s' % (reg.get('file') or '', reg.get('line') or 0,
                                     reg.get('text') or '')).strip()[:240],
        'call_site': ('%s:%s  %s' % (site.get('file') or '', site.get('line') or 0,
                                     site.get('text') or '')).strip()[:240],
        # 已命中目标函数时不要再给「另一条调用」，避免模型把反证和正证混淆
        'call_site_other': ('%s:%s  %s' % (other.get('file') or '', other.get('line') or 0,
                                           other.get('text') or '')).strip()[:240]
                           if (other and not site) else '',
        'other_callee': (other.get('callee') or '') if not site else '',
        'changed_func': ('%s()  @ %s:%s' % (changed.name, changed.file,
                                            changed.lineno))[:200],
        'changed_file': changed.file or '',
        # #15 的关键补证：调用方 controller 方法体。回归场景生成需要它来识别接口
        # 在调用被改函数之前的拦截逻辑（如 `empty($x)` 抛校验异常、前置 `if` 提前
        # return），否则两个调用同一函数的接口会被生成完全一样的场景。
        'controller_body': (getattr(caller, 'body_dump', '') or '')[:600],
    }


def build_impacts(index, changes):
    impacts, changed_tables, models = {}, {}, []
    logic_hints = {}

    def add(kind, key, relation, level, reason, method='', file='', line=0,
            evidence=None):
        # 同一个接口已是 direct/new/removed（路由本体被改）时，不再重复列一条
        # caller 项。修好函数头自环后 controller::apply() 也会回到 reverse，
        # 否则 #14 会出现 /creator/apply 一条 must(direct) + 一条 suggest(caller)。
        if kind == 'api' and relation == 'caller':
            for (k_kind, k_key, k_rel, _), cur in impacts.items():
                if k_kind == kind and k_key == key and k_rel in ('direct', 'new', 'removed'):
                    if evidence and not cur.get('evidence'):
                        cur['evidence'] = evidence
                    return
        k = (kind, key, relation, method)
        if k in impacts:
            if level == 'must':
                impacts[k]['level'] = 'must'
            impacts[k]['reasons'].append(reason)
            # 同一接口可能先因 table/model 入表、后因 caller 入表，
            # 后到的链路证据要补上，否则 A 号位拿不到证据。
            if evidence and not impacts[k].get('evidence'):
                impacts[k]['evidence'] = evidence
            return
        rec = {'kind': kind, 'target_key': key, 'relation': relation, 'level': level,
               'method': method, 'file': file, 'line': line, 'reasons': [reason]}
        if evidence:
            rec['evidence'] = evidence
        impacts[k] = rec

    for ch in changes:
        for r, o in ch['routes_changed']:
            write = bool(set(r.methods) & WRITE_METHODS)
            why = []
            if write:
                why.append('%s 写接口' % '/'.join(r.methods))
            if r.args != o.args:
                why.append('函数签名变化')
            why.append('路由函数体修改')
            add('api', r.full_path, 'direct', 'must' if (write or r.args != o.args) else 'suggest',
                '；'.join(why), '/'.join(r.methods), r.file, r.lineno)
        for r in ch['routes_added']:
            add('api', r.full_path, 'new', 'must',
                '新增接口（%s），接口库无对应用例' % '/'.join(r.methods),
                '/'.join(r.methods), r.file, r.lineno)
        for r in ch['routes_removed']:
            add('api', r.full_path, 'removed', 'must',
                '删除接口（%s），破坏性变更' % '/'.join(r.methods),
                '/'.join(r.methods), r.file, r.lineno)

        for f, o in ch['funcs_changed']:
            lang = getattr(index, 'lang', 'PYTHON')
            generic = lang != 'PYTHON' and f.name.lower() in GENERIC_FUNC_NAMES
            shared = f.file.startswith('src/ai/') or f.file.startswith('src/comment/')
            # 被改函数若在类里（PHP/Java），只用「receiver 类匹配」的调用边；
            # Python 项目 owner_class 为空，完全走原来的纯名字回溯，零回归。
            owner_class = getattr(f, 'owner_class', '') or ''
            callers = index.callers(f.name, owner_class=owner_class or None)
            route_callers = [c for c in callers if c.is_route]
            if len(route_callers) >= 5 and not generic:
                shared = True
            # 非 Python 大仓里通用方法名会命中几百个同名调用方，截断 + 降级
            limit = 3 if generic else MAX_CALLER_ROUTES
            shown, hidden = route_callers[:limit], len(route_callers) - limit
            for c in shown:
                level = 'must' if (shared and not generic) else 'suggest'
                why = '调用链（近似匹配）：%s() 被修改' % f.name
                if shared:
                    why += '（共享模块/高扇出）'
                if generic:
                    why += '（通用方法名，同名函数多，仅供参考）'
                add('api', c.full_path, 'caller', level, why,
                    '/'.join(c.methods), c.file, c.lineno,
                    evidence=_caller_evidence(index, f, c))
            if hidden > 0 and not generic:
                add('symbol', f.name, 'caller_overflow', 'suggest',
                    '另有 %d 个疑似调用路由未展开（按函数名近似匹配）' % hidden,
                    file=f.file, line=f.lineno)
            if shared:
                add('symbol', f.name, 'shared', 'must',
                    '共享函数被修改，间接影响 %d 个路由' % len(route_callers),
                    file=f.file, line=f.lineno)
            # 兜底：只改 service / 逻辑层时，即使完全回溯不到入口接口，
            # 也留下可追溯的验证目标，避免整份报告没有任何建议。
            hints = [str(x)[:120] for x in (getattr(f, 'hints', None) or [])
                     if str(x).strip()][:10]
            why = '逻辑层函数改动：%s()（%s:%d）' % (f.name, f.file, f.lineno)
            if route_callers:
                why += '；已回溯 %d 个入口接口' % len(route_callers)
            else:
                why += '；未识别到入口接口，需人工映射到 URL/用例'
            # 去重键必须带 文件:行号 —— 同名函数（两个 controller 各有一个
            # createByCode）以前会被合并成一条，第二条的文件/行号/hints 全丢。
            # target_key 仍保留纯函数名供展示，定位信息在 file/line 两列。
            logic_key = '%s@%s:%d' % (f.name, f.file, f.lineno)
            k = ('logic', logic_key, 'logic_change', '')
            add('logic', logic_key, 'logic_change', 'suggest', why,
                file=f.file, line=f.lineno)
            impacts[k]['target_key'] = f.name
            if route_callers:
                # 供 review 层把「改动单元」生成的业务场景投影回入口接口，
                # 避免每个接口各调一次模型、也不必靠接口自己猜改了什么。
                impacts[k]['entry_apis'] = [
                    {'path': c.full_path, 'method': '/'.join(c.methods)}
                    for c in route_callers[:MAX_CALLER_ROUTES]]
            if hints:
                logic_hints.setdefault(k, []).extend(hints[:10])
        for q, f in ch['funcs_removed']:
            add('symbol', f.name, 'removed', 'must', '删除函数，检查调用方', file=f.file, line=f.lineno)

        for c in ch['classes_changed']:
            models.append(c)
            level = 'must' if (c['added_required'] or c['removed'] or c['changed']) else 'suggest'
            for key, fi in index.funcs.items():
                if not fi.is_route:
                    continue
                if re.search(r'\b%s\b' % re.escape(c['name']), index.func_lines.get(key, '')):
                    add('api', fi.full_path, 'model', level,
                        '模型 %s 字段变化（+%s / -%s / ~%s）' % (
                            c['name'], ','.join(c['added']) or '无',
                            ','.join(c['removed']) or '无', ','.join(c['changed']) or '无'),
                        '/'.join(fi.methods), fi.file, fi.lineno)
            add('model', c['name'], 'changed', level,
                '模型字段变化：新增 %s / 删除 %s / 修改 %s' % (
                    c['added'], c['removed'], c['changed']), file=ch['path'])

        for t, ops in ch.get('tables_changed', {}).items():
            changed_tables.setdefault(t, set()).update(ops)

    for table in sorted(changed_tables):
        ops = changed_tables[table]
        add('table', table, 'changed', 'must',
            '表的 SQL 用法变化（%s）' % ('/'.join(sorted(ops)) or '未知'))
        if not (ops & {'update', 'delete'}):
            continue
        for r in index.routes:
            if table not in r.tables:
                continue
            write = any(m.group(1).lower() == table for m in WRITE_TABLE_RE.finditer(
                index.func_lines.get('%s::%s' % (r.file, r.qual), '')))
            add('api', r.full_path, 'table', 'must' if write else 'suggest',
                '同表%s影响：%s（变更操作：%s）' % (
                    '写' if write else '读', table, '/'.join(sorted(ops))),
                '/'.join(r.methods), r.file, r.lineno)

    for k, hints in logic_hints.items():
        if k in impacts:
            impacts[k]['hints'] = list(dict.fromkeys(hints))[:10]
    return merge_impacts(list(impacts.values())), changed_tables, models


def logic_suggestions(imp):
    """逻辑层函数改动的验证建议：本地确定性拼装，不依赖接口路径。

    入口接口能被静态回溯时由 caller 影响项承担；这里保证「完全回溯不到」
    时仍给出可执行的验证目标，模板覆盖不到的业务场景交给 B 号位 AI 补。
    """
    out = ['定位改动 `%s:%d`，构造覆盖 `%s()` 本次改动的调用场景' % (
        imp.get('file') or '', imp.get('line') or 0, imp.get('target_key') or '')]
    hints = imp.get('hints') or []
    if hints:
        out.append('重点覆盖新增/修改的代码分支：%s' % '；'.join(h[:70] for h in hints[:3]))
    out.append('同一入参做改动前后对比：返回值、异常与数据库副作用是否只在预期分支变化')
    if any('未识别到入口接口' in str(r) for r in (imp.get('reasons') or [])):
        out.append('未识别到入口接口，请人工确认触达该函数的 URL/用例后再补回归')
    return out


# ---------------------------------------------------------------------------
# 覆盖匹配 + 建议
# ---------------------------------------------------------------------------
def norm_path(p):
    p = re.sub(r'\{[^}]+\}', '*', p or '')
    p = re.sub(r':[A-Za-z_][A-Za-z0-9_]*', '*', p)
    p = re.sub(r'/+$', '', p.strip())
    if p.lower().startswith('/api/'):
        p = p[4:]
    return p.lower()


def match_interfaces(full_path, method, interfaces):
    target = norm_path(full_path)
    exact = [i for i in interfaces
             if norm_path(i.get('url')) == target and (i.get('method') or 'GET').upper() == method]
    if exact:
        return exact
    tail = '/'.join(target.split('/')[-2:])
    return [i for i in interfaces
            if '/'.join(norm_path(i.get('url')).split('/')[-2:]) == tail]


def module_of(path):
    seg = norm_path(path).strip('/').split('/')[0]
    return MODULE_KEYWORDS.get(seg, seg or '未分类')


def base_type_name(t):
    t = (t or '').strip()
    while True:
        m = re.match(r'^(?:Optional|List|list|Dict|dict|Sequence|Set|set)\[(.+)\]$', t)
        if not m:
            return t
        t = m.group(1).strip()


def is_model(index, name, seen=None):
    seen = seen or set()
    if not name or name in seen:
        return False
    seen.add(name)
    cls = index.classes.get(name)
    if not cls:
        return False
    if any('BaseModel' in b for b in cls.bases):
        return True
    return any(is_model(index, base_type_name(b), seen) for b in cls.bases)


def sample_value(type_str, meta=None):
    if meta and meta.get('enum'):
        return '"%s"' % meta['enum'][0]
    t = base_type_name(type_str).lower()
    if 'bool' in t:
        return 'true'
    if 'int' in t:
        return '1'
    if 'float' in t or 'decimal' in t:
        return '1.0'
    if 'list' in t:
        return '[]'
    if 'dict' in t:
        return '{}'
    if 'datetime' in t or 'date' in t:
        return '"2026-01-01 00:00:00"'
    return '"测试"'


def hint_message(hints):
    for h in hints:
        for m in re.findall(r"['\"]([^'\"]*[\u4e00-\u9fff][^'\"]*)['\"]", h):
            if len(m) <= 30:
                return m
    return ''


def _literal_value(text):
    """把一段「像 JSON 的字面量」转成原生 Python 值。

    sample_value 返回的是 '1' / '"测试"' / 'true' 这类 JSON 片段，直接塞进
    json.dumps 会变成字符串；这里统一还原成 int / bool / str 等真实类型，
    新增接口时预填的 body 才是合法 JSON 而不是一堆带引号的文本。
    解析不了就原样当字符串用。
    """
    s = (text or '').strip()
    if not s:
        return ''
    try:
        return json.loads(s)
    except Exception:
        return s


def locate_route(index, target_key, method):
    """按 (接口路径, 方法) 定位路由对象。

    影响项里的 method 可能是多个方法拼起来的 'GET/POST'（见 build_impacts 的
    '/'.join(r.methods)），而 route_map 是按单个方法建键的，这里拆开逐个试，
    避免多方法路由因为 key 对不上而查不到。
    """
    key = target_key or ''
    methods = [m.strip().upper() for m in re.split(r'[/,\s]+', method or '') if m.strip()]
    for m in methods:
        r = index.route_map.get((key, m))
        if r:
            return r
    return None


def resolve_body_model(route, index):
    """定位该路由的请求体模型（验证器 / DTO）。

    返回 (模型类名, 字段元信息 dict, 承载它的参数名, 场景名)，可能都为空。

    判定顺序：
      1. Python：函数签名里类型是 BaseModel 子类的参数
      2. PHP/Java：解析器标注的验证器 / DTO（body_model）
         —— PHP 侧优先按 body_model_file 精确定位文件，
            不同目录的同名验证器不会互相覆盖
      3. PHP 验证器场景：方法体 scene('album') 时只取该场景声明的字段，
         CocreateValidate 的 album / sign / invitation 字段集完全不同

    extract_request_spec 与 build_suggestions 共用本函数，
    避免两处判定漂移（建议说必填 3 个、弹窗列不出这 3 个字段）。
    """
    if not route:
        return '', {}, '', ''
    body, body_param = None, ''
    for p in route.params:
        bt = base_type_name(p['type'])
        if bt in index.classes and is_model(index, bt):
            body, body_param = bt, p['name']
            break
    if body:
        return body, (index.classes[body].field_meta or {}), body_param, ''

    # PHP/Java：请求体模型由解析器按验证器 / DTO 标注，不走函数参数类型推断
    candidate = getattr(route, 'body_model', '') or ''
    if not candidate:
        return '', {}, '', ''
    bm_file = getattr(route, 'body_model_file', '') or ''
    cls = None
    if bm_file:
        cls = (index.classes_by_file.get(bm_file) or {}).get(candidate)
    if cls is None:
        cls = index.classes.get(candidate)
    if cls is None:
        return '', {}, '', ''

    scene = getattr(route, 'body_scene', '') or ''
    meta = cls.field_meta or {}
    scenes = getattr(cls, 'scenes', {}) or {}
    if scene and scene in scenes:
        # 只取场景声明的字段，顺序也按场景定义（与接口文档一致）
        names = [n for n in scenes[scene] if n in meta]
        meta = {n: meta[n] for n in names}
    elif scene and scenes:
        # 类里定义了场景但方法用的这个找不到：宁可少给字段，不回退到全量错字段
        meta = {}
    return candidate, meta, '', scene


# 请求参数解析结构版本。解析规则变化时递增：v2 支持 PHP 验证器 scene、
# 修复空类型参数被误过滤；v3 补上 getPage() 分页参数（page/limit）与
# params([...], true) 写法。端点读分析快照时据此判定快照是否过期，
# 过期的存量快照自动回退到实时解析，避免修复后仍读到旧的错误字段。
REQUEST_SPEC_VERSION = 3


def extract_request_spec(route, index, target_key):
    """把路由对象解析成结构化的请求参数字段。

    返回：
      {
        'body_model': 请求体模型/验证器类名（无则空串）,
        'body_fields': [{name, type, required, default, constraints, enum}],
        'path_params': [{name, type}],
        'query_params': [{name, type, default}],
        'body_sample': {字段名: 示例值}   # 供新增接口时直接预填 body
      }

    与 build_suggestions 用同一套「找 body / 找 query」的判定口径，避免两处
    逻辑漂移：建议里说必填 3 个，弹窗里却列不出这 3 个字段。
    """
    out = {'spec_version': REQUEST_SPEC_VERSION,
           'body_model': '', 'body_scene': '', 'body_fields': [], 'path_params': [],
           'query_params': [], 'body_sample': {}}
    if not route:
        return out
    body, meta, body_param, scene = resolve_body_model(route, index)
    out['body_model'] = body or ''
    out['body_scene'] = scene or ''

    path_names = re.findall(r'\{(\w+)\}', target_key or '')
    param_type = {p['name']: p.get('type') or '' for p in route.params}
    for n in path_names:
        out['path_params'].append({'name': n, 'type': param_type.get(n, '')})

    body_names = set(meta)
    for p in route.params:
        if p['name'] == body_param or p['name'] in path_names:
            continue
        # PHP 的 request->params([...]) 取的是请求体，字段名会同时出现在验证器
        # 规则里；已在 body_fields 展示的就别再当成 Query 参数重复列一遍。
        if p['name'] in body_names:
            continue
        ptype = base_type_name(p['type'])
        if ptype in index.classes:
            continue
        # 只过滤真正的框架注入参数（Python 的 Request / 无类型的 request）。
        # PHP 控制器从 request->param() 提取的参数 type 本来就是空串，
        # 旧判断把空串一并当 Request 过滤，导致 accept 的 task_id 被静默丢掉。
        if ptype == 'Request' or (not ptype and
                                  (p.get('name') or '').lower() in
                                  ('request', 'response', 'app', 'self', 'cls')):
            continue
        out['query_params'].append({'name': p['name'], 'type': p.get('type') or '',
                                    'default': p.get('default') or ''})

    for k, v in meta.items():
        out['body_fields'].append({
            'name': k,
            'type': v.get('type') or '',
            'required': bool(v.get('required')),
            'default': v.get('default') or '',
            'constraints': v.get('constraints') or {},
            'enum': v.get('enum') or [],
        })
        # 示例值：有 default 用 default，否则按类型生成；有枚举取第一个枚举值
        if v.get('default'):
            out['body_sample'][k] = _literal_value(v['default'])
        else:
            out['body_sample'][k] = _literal_value(sample_value(v.get('type') or '', v))
    return out


def build_suggestions(api, index, models):
    route = locate_route(index, api['target_key'], api['method'])
    if not route:
        return ['未能定位路由函数：按 正常 / 参数缺失 / 类型错误 / 无 token 回归']
    body, meta, body_param, scene = resolve_body_model(route, index)
    required = [k for k, v in meta.items() if v['required']]
    optional = [k for k, v in meta.items() if not v['required']]
    path_params = re.findall(r'\{(\w+)\}', api['target_key'])
    query = []
    for p in route.params:
        ptype = base_type_name(p['type'])
        if p['name'] == body_param or p['name'] in meta or p['name'] in path_params:
            continue
        if ptype in index.classes or ptype == 'Request':
            continue
        if not ptype and (p.get('name') or '').lower() in (
                'request', 'response', 'app', 'self', 'cls'):
            continue
        query.append(p)

    out = []
    if body:
        out.append('请求体 `%s%s`：必填 %d（%s）/ 可选 %d%s' % (
            body, ('·' + scene) if scene else '',
            len(required), '、'.join(required[:8]) or '无', len(optional),
            '（%s）' % '、'.join(optional[:5]) if optional else ''))
    if path_params:
        out.append('路径参数：%s' % '、'.join('`%s`' % p for p in path_params))
    if query:
        out.append('Query 参数：%s' % '、'.join(
            '`%s=%s`' % (p['name'], p['default'] or '必填') for p in query[:8]))
    hints = route.hints or []
    if hints:
        out.append('本次改动：%s' % '；'.join(
            '`%s`' % ((h[:60] + '…') if len(h) > 60 else h) for h in hints[:2]))

    cases = []
    if body:
        sample = ', '.join('%s: %s' % (k, sample_value(meta[k]['type'], meta[k]))
                           for k in required[:5])
        cases.append('正常路径：`{%s}%s` → 200 且 code ∈ {0,200}' % (
            sample, '，…' if len(required) > 5 else ''))
    else:
        cases.append('正常路径：合法参数 → 200 且 code ∈ {0,200}')
    for f in required[:3]:
        cases.append('缺 `%s` → 422（校验失败），提示需指向该字段' % f)
    int_field = next((k for k, v in meta.items() if 'int' in v['type'].lower()), None)
    if int_field:
        cases.append('`%s` 传字符串 `"abc"` → 422（类型转换失败）' % int_field)
    if 'id' in meta or 'id' in path_params:
        cases.append('`id=999999999`（不存在）→ 明确业务错误/空结果，不能 500')
    for f in [k for k in meta if k.endswith('_id') and k != 'id'][:2]:
        cases.append('`%s=999999999`（外键不存在）→ 业务错误或空结果，不能 500' % f)
    for f, m in meta.items():
        if 'list' in m['type'].lower():
            cases.append('`%s` 取 `[]` / 重复 id / 不存在的 id → 幂等或明确报错' % f)
            break
    for f, m in meta.items():
        if 'bool' in m['type'].lower():
            cases.append('`%s` 取 true / false → 两分支都覆盖（false 不调外部模型）' % f)
    empty_target = next((f for f in required
                         if 'str' in meta[f]['type'].lower() and any(f in h for h in hints)), None)
    if empty_target:
        msg = hint_message(hints)
        cases.append('`%s` 传 `""` 或全空格 → 400%s（本次新增校验）' % (
            empty_target, '「%s」' % msg if msg else ''))
    blob = ' '.join(hints)
    if 'create_by' in blob:
        cases.append('数据权限：admin 角色应返回全部数据（含他人创建）')
        cases.append('数据权限：普通角色只返回 create_by=当前用户 的数据')
        cases.append('越权校验：A 用户 token 查不到 B 用户创建的数据')
        if 'accessToken' in blob or 'if token' in blob:
            cases.append('无 token / token 解析失败：确认是否应返回全部'
                         '（当前实现不追加过滤条件，需与设计确认）')
    for f, m in meta.items():
        c = m['constraints']
        if 'max_length' in c:
            cases.append('`%s` 长度取 %s+1 → 422 或明确截断策略' % (f, c['max_length']))
        if 'ge' in c or 'le' in c:
            cases.append('`%s` 取边界值与越界值（ge=%s / le=%s）' % (
                f, c.get('ge', '-'), c.get('le', '-')))
        if m['enum']:
            cases.append('`%s` 枚举：%s 逐个通过，非法值 → 422' % (
                f, '/'.join('`%s`' % v for v in m['enum'][:4])))
    for q in query:
        name = q['name']
        if name.lower() in ('pageno', 'pagesize'):
            cases.append('`%s` 取 0 / 1 / 100000 → 分页边界不能 500' % name)
        elif 'int' in q['type'].lower():
            cases.append('`%s` 传 0 / 负数 / 字符串 → 类型与边界校验' % name)
        elif 'str' in q['type'].lower():
            cases.append('`%s` 传空串 / 不存在值 / 超长 → 空列表而非 500' % name)
    changed = next((m for m in models if m['name'] == body), None)
    if changed:
        if changed['added']:
            cases.append('模型新增字段 `%s`：传值 / 不传，验证默认值与兼容性' % '、'.join(changed['added']))
        if changed['removed']:
            cases.append('模型删除字段 `%s`：旧调用方继续传 → 忽略或明确报错' % '、'.join(changed['removed']))
        if changed['changed']:
            cases.append('模型字段 `%s` 类型/默认值变化：用旧类型入参验证' % '、'.join(changed['changed']))
    if 'new' in api.get('relations', []):
        cases.append('新增接口：先补最小合法入参的冒烟用例')
    if 'removed' in api.get('relations', []):
        cases.append('删除接口：确认调用方已下线，旧用例从接口库清理')
    seen, uniq = set(), []
    for c in cases:
        if c not in seen:
            seen.add(c)
            uniq.append(c)
    out.append('建议用例：')
    for i, c in enumerate(uniq[:8], 1):
        out.append('%d. %s' % (i, c))
    if len(uniq) > 8:
        out.append('… 其余 %d 条同类边界' % (len(uniq) - 8))
    out.append('鉴权：无 token / 错误 token → 401/403')
    if api['method'] in WRITE_METHODS:
        out.append('执行后清理：删除或复原本次写入的数据')
    out.append('断言：HTTP 200 且 body.code ∈ {0,200}；写接口另断读回一致')
    return out


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------
def analyze_range(repo_path, base, head, known_tables, assets=None, project_type='AUTO'):
    assets = assets or {}
    commits = []
    for line in git(repo_path, 'log', '--format=%H%x1f%an%x1f%s', '%s..%s' % (base, head)).splitlines():
        parts = line.split('\x1f')
        if len(parts) == 3:
            commits.append({'sha': parts[0][:8], 'author': parts[1], 'subject': parts[2]})

    stats = {}
    for line in git(repo_path, 'diff', '--numstat', '-w', base, head).splitlines():
        parts = line.split('\t')
        if len(parts) >= 3:
            stats[parts[2]] = (int(parts[0]) if parts[0].isdigit() else 0,
                               int(parts[1]) if parts[1].isdigit() else 0)

    index = ProjectIndex(repo_path, head, known_tables, project_type)
    lang, ctx = index.lang, index.ctx
    files, changes = [], []
    kept_add, kept_del = 0, 0
    for status, path in changed_files(repo_path, base, head):
        if languages.is_frontend_asset(path):
            continue
        if not languages.is_source(path, lang):
            files.append({'path': path, 'status': status, 'additions': 0, 'deletions': 0,
                          'patch': '', 'is_noise': 0})
            continue
        ch = analyze_file_changes(repo_path, base, head, path, status, ctx,
                                  known_tables, lang)
        changes.append(ch)
        patch = git(repo_path, 'diff', '-U3', base, head, '--', path, timeout=30)
        if len(patch) > 150000:
            patch = patch[:150000] + '\n...[patch 已截断]'
        add, dele = stats.get(path, (0, 0))
        kept_add += add
        kept_del += dele
        files.append({'path': path, 'status': status, 'additions': add, 'deletions': dele,
                      'patch': patch, 'is_noise': 1 if ch['noise'] else 0})

    for ch in changes:
        for r, _ in ch['routes_changed']:
            for ir in index.routes:
                if ir.file == r.file and ir.full_path == r.full_path:
                    ir.hints = r.hints

    impacts, tables, models = build_impacts(index, changes)

    interfaces = assets.get('interfaces') or []
    exec_map = assets.get('exec') or {}
    for i in impacts:
        if not i.get('relation_label'):
            i['relation_label'] = i.get('relation') or ''
        if i['kind'] == 'logic':
            # 模板项归到 generic_checks（页面置底折叠区），suggestions 只承载业务回归场景
            i['generic_checks'] = logic_suggestions(i)
            i['suggestions'] = []
            continue
        if i['kind'] != 'api':
            continue
        hit = match_interfaces(i['target_key'], i['method'], interfaces)
        cases = []
        for h in hit:
            ex = exec_map.get(h['id']) or {}
            n, s = ex.get('n') or 0, ex.get('s') or 0
            cases.append({'id': h['id'], 'name': h.get('name') or ('#%s' % h['id']),
                          'group': h.get('group'),
                          'pass_rate': round(float(s) * 100.0 / n, 1) if n else None})
        i['cases'] = cases
        i['module'] = module_of(i['target_key'])
        i['generic_checks'] = build_suggestions(i, index, models)
        i['suggestions'] = []
        # 结构化请求参数（路径参数 / Query / 请求体字段）：供「新增接口」按代码
        # 反推参数时直接读取，不必再解析一遍源码。
        route = locate_route(index, i['target_key'], i['method'])
        i['request_params'] = extract_request_spec(route, index, i['target_key'])

    must = [i for i in impacts if i['kind'] == 'api' and i['level'] == 'must']
    suggest = [i for i in impacts if i['kind'] == 'api' and i['level'] == 'suggest']
    new = [i for i in must if 'new' in i.get('relations', [])]
    risk = '高' if len(must) >= 5 else ('中' if must else '低')
    return {
        'base_sha': base,
        'head_sha': head,
        'commit_count': len(commits),
        'commits': commits,
        'files': files,
        'impacts': impacts,
        'tables': sorted(tables),
        'models': models,
        'noise': [f['path'] for f in files if f['is_noise']],
        'db_available': bool(interfaces),
        'counts': {'must': len(must), 'suggest': len(suggest), 'new': len(new),
                   'insertions': kept_add,
                   'deletions': kept_del},
        'risk_level': risk,
        'project_type': lang,
        'project_type_label': languages.label(lang),
        'detect_counts': ctx.get('detect_counts') or {},
        'lang_notes': languages.lang_notes(lang),
    }
