# -*- coding: utf-8 -*-
"""代码变更影响分析接口（分析 + 影响接口批量回归执行）。

前端对应 src/api/codewatch.js：
    GET  /api/code-watch/repos                 仓库列表
    POST /api/code-watch/repos                 新增仓库
    PUT  /api/code-watch/repos                 编辑仓库
    POST /api/code-watch/repos/delete          删除仓库
    POST /api/code-watch/repos/test            连通性测试
    POST /api/code-watch/repos/{id}/sync       拉取 dev 最新并分析
    POST /api/code-watch/changes               指定 base..head 分析（补历史）
    GET  /api/code-watch/changes               变更列表
    GET  /api/code-watch/changes/{id}          变更详情
    POST /api/code-watch/changes/{id}/analyze  重新分析
    GET  /api/code-watch/changes/{id}/report   Markdown 报告
"""
import base64
import json
import logging
import os
import re
import subprocess
import threading

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel
from typing import Optional

from src.comment import MySqlconection, yaml_data
from src.codewatch import analyzer, languages, review
from src.routers.auth import parse_token

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

router = APIRouter(prefix='/code-watch', tags=['code-watch'])

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CONFIG_PATH = os.path.join(PROJECT_ROOT, 'src', 'config', 'config.yml')
REPO_ROOT = os.environ.get('CODEWATCH_REPO_DIR') or os.path.join(
    PROJECT_ROOT, 'uploads', 'codewatch', 'repos')

_LOCKS = {}
_LOCKS_GUARD = threading.Lock()

# 全局 AI 分析并发信号量：限制「同时进行的分析任务数」，避免多个分析 / 多个仓库
# 同时调模型中心 key 触顶上游「并发超限」429——上游对该 key 的并发限制是全局共享的，
# 跨仓库、跨入口（sync / create_change / reanalyze）都会累加，仓库级 _repo_lock 只防
# 同仓库并发同步，挡不住这种跨来源叠加。三个分析入口都经 _analyze，在此统一把关。
# 上限取 1~2：若上游并发上限为 1，把此值改为 1（分析为低频任务，通常无需更高并发）。
MAX_CONCURRENT_ANALYSES = 2
_ANALYZE_SEM = threading.Semaphore(MAX_CONCURRENT_ANALYSES)


def get_db_handler():
    data = yaml_data.BaseYamlData(CONFIG_PATH).read_yaml()
    return MySqlconection.DatabaseHandler(
        data['mysql']['host'], data['mysql']['user'],
        data['mysql']['password'], data['mysql']['database'])


def _uid(request: Request) -> int:
    token = request.headers.get('accessToken')
    if not token:
        return 0
    try:
        return parse_token(token) or 0
    except Exception:
        return 0


def _ok(data=None, msg='success', total=None):
    out = {'code': 200, 'msg': msg, 'data': data}
    if total is not None:
        out['totalCount'] = total
    return out


def _repo_lock(repo_id):
    with _LOCKS_GUARD:
        if repo_id not in _LOCKS:
            _LOCKS[repo_id] = threading.Lock()
        return _LOCKS[repo_id]


# ---------------------------------------------------------------------------
# git 操作
# ---------------------------------------------------------------------------
def _decode_token(repo):
    enc = (repo.get('token_enc') or '').strip()
    if not enc:
        return ''
    try:
        from src.ai import crypto
        return crypto.decrypt(enc)
    except Exception as e:
        raise HTTPException(status_code=400, detail='仓库令牌解密失败：%s' % e)


def _git_prefix(token):
    if not token:
        return []
    auth = base64.b64encode(('x-access-token:' + token).encode('utf-8')).decode('ascii')
    return ['-c', 'http.extraheader=AUTHORIZATION: basic ' + auth]


def _git(repo_path, args, token='', timeout=120):
    prefix = _git_prefix(token)
    proxy = (os.environ.get('CODEWATCH_GIT_PROXY')
             or os.environ.get('HTTPS_PROXY') or os.environ.get('https_proxy') or '')
    if proxy:
        prefix += ['-c', 'http.proxy=' + proxy, '-c', 'https.proxy=' + proxy]
    cmd = ['git'] + (['-C', repo_path] if repo_path else []) + prefix + list(args)
    env = os.environ.copy()
    env['GIT_TERMINAL_PROMPT'] = '0'
    # GitHub 的 22 端口常被网络屏蔽：允许走 ssh.github.com:443；首次连接自动接受主机指纹
    env.setdefault('GIT_SSH_COMMAND',
                   'ssh -o StrictHostKeyChecking=accept-new -o ConnectTimeout=15')
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=500, detail='git 操作超时（%ss）：%s' % (timeout, ' '.join(args)))
    if p.returncode != 0:
        err = p.stderr.decode('utf-8', 'replace')[:800]
        if any(k in err for k in ('Could not connect', 'Failed to connect',
                                  'Connection timed out', 'Connection refused')):
            err += ('\n提示：当前网络无法直连 GitHub。可把仓库地址改成 SSH over 443：'
                    'ssh://git@ssh.github.com:443/owner/repo.git（需本机已配置 GitHub SSH key）')
        raise HTTPException(status_code=500, detail='git 失败：%s' % err)
    return p.stdout.decode('utf-8', 'replace')


def _repo_dir(repo_id):
    return os.path.join(REPO_ROOT, str(repo_id))


def _partial_clone(path):
    """判断缓存仓是否为早期用 --filter=blob:none 创建的部分克隆。"""
    try:
        return bool(_git(path, ['config', '--get',
                                'remote.origin.partialclonefilter']).strip())
    except HTTPException:
        return False


def _fill_blobs(path, token):
    """把部分克隆补全成完整仓：去掉 filter 标记后重新拉取全部对象。

    分析阶段需要 base/head 两版文件内容，部分克隆会在 git diff 时由 git 内部
    子进程按需向 promisor remote 拉 blob；该请求拿不到本模块注入的认证头，
    在需要认证的 HTTP 仓库上会失败（analyzer.git 抛 RuntimeError → 500）。
    补全后分析阶段完全离线，不再依赖网络与令牌传递。
    """
    for key in ('remote.origin.partialclonefilter', 'remote.origin.promisor',
                'extensions.partialclone'):
        try:
            _git(path, ['config', '--unset-all', key], timeout=30)
        except HTTPException:
            pass  # 配置本来就不存在
    _git(path, ['fetch', '--refetch', '--prune', 'origin'], token=token, timeout=600)


def _ensure_repo(repo):
    path = _repo_dir(repo['id'])
    token = _decode_token(repo)
    url = (repo.get('repo_url') or '').strip()
    if not url:
        raise HTTPException(status_code=400, detail='仓库地址为空')
    if not os.path.isdir(os.path.join(path, '.git')):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if os.path.isdir(path):
            import shutil
            shutil.rmtree(path)
        # 完整克隆（--no-checkout 仍不产生工作区文件），避免分析时按需拉取 blob
        _git(None, ['clone', '--no-checkout', url, path],
             token=token, timeout=600)
    elif _partial_clone(path):
        # 兼容早期创建的缓存仓：一次性补全，之后分析完全离线
        _fill_blobs(path, token)
    branches = [b for b in (repo.get('dev_branch'), repo.get('base_branch')) if b]
    try:
        _git(path, ['fetch', '--prune', 'origin'] + branches, token=token, timeout=180)
    except HTTPException:
        # 分支名在远端不存在时退回全量 fetch，至少保证 dev 分支可用
        _git(path, ['fetch', '--prune', 'origin'], token=token, timeout=180)
    return path


def _rev(path, ref):
    try:
        return _git(path, ['rev-parse', '--verify', ref], timeout=20).strip()
    except HTTPException:
        return ''


def _is_ancestor(path, base, head):
    try:
        _git(path, ['merge-base', '--is-ancestor', base, head], timeout=20)
        return True
    except HTTPException:
        return False


def _remote_branches(path):
    try:
        out = _git(path, ['for-each-ref', '--format=%(refname:short)',
                          'refs/remotes/origin'], timeout=20)
    except HTTPException:
        return []
    branches = []
    for line in out.splitlines():
        b = line.strip()
        if not b or b.endswith('/HEAD'):
            continue
        branches.append(b[len('origin/'):] if b.startswith('origin/') else b)
    return branches


def _fallback_base(path, head):
    for ref in ('%s~20' % head, '%s~1' % head):
        sha = _rev(path, ref)
        if sha:
            return sha
    return head


def _check_range(path, base, head):
    if not _rev(path, base):
        raise HTTPException(status_code=400, detail='base 提交不存在：%s' % base)
    if not _rev(path, head):
        raise HTTPException(status_code=400, detail='head 提交不存在：%s' % head)
    if base == head:
        raise HTTPException(status_code=400, detail='base 与 head 相同，没有可分析的变更')


# ---------------------------------------------------------------------------
# 分析 / 落库
# ---------------------------------------------------------------------------
def _load_assets(db):
    known, interfaces, exec_map, manual = set(), [], {}, []
    try:
        known = {r['TABLE_NAME'].lower() for r in db.execute_query(
            'SELECT TABLE_NAME FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE()')}
        interfaces = db.execute_query(
            'SELECT id, name, method, url, `group`, enabled FROM api_interfaces')
        rows = db.execute_query(
            'SELECT interface_id, COUNT(*) n, SUM(success) s FROM api_executions '
            'WHERE run_time >= DATE_SUB(NOW(), INTERVAL 30 DAY) GROUP BY interface_id')
        exec_map = {r['interface_id']: r for r in rows}
        manual = db.execute_query(
            'SELECT COUNT(*) n, module FROM test_cases WHERE is_del=0 GROUP BY module')
    except Exception as e:
        logger.warning('加载接口库覆盖信息失败（降级为无覆盖信息）：%s', e)
    return known, {'interfaces': interfaces, 'exec': exec_map, 'manual': manual}


def _analyze(repo, path, base, head, db, uid=0):
    # 全局并发闸门：同一时刻最多 MAX_CONCURRENT_ANALYSES 个分析在跑，防止并发调模型
    # 打爆上游 key 的并发上限（429）。非阻塞获取：满了立即回明确提示，不长时间阻塞
    # （前端全局 15s 超时，阻塞等待会无谓超时）。释放放在 finally，异常路径也不漏。
    if not _ANALYZE_SEM.acquire(blocking=False):
        raise HTTPException(
            status_code=429,
            detail='当前 AI 分析任务过多（并发超限），请稍候片刻再发起分析')
    try:
        known, assets = _load_assets(db)
        result = analyzer.analyze_range(
            path, base, head, known, assets,
            project_type=repo.get('project_type') or 'AUTO')
        result['manual'] = assets.get('manual') or []
        # AI 复核层（A 关联判定 + B 场景补充）：仓库开关默认关闭，不开启时零模型调用。
        # analyzer.py 保持纯函数，db / uid 只在这一层使用。
        review.review(result, db, uid,
                      enabled=int(repo.get('ai_review_enabled') or 0) == 1)
        return result
    finally:
        _ANALYZE_SEM.release()


def _build_md(result, repo):
    lines = ['# 代码变更影响分析报告', '']
    lines.append('- 仓库：`%s`（%s）' % (repo.get('name') or '', repo.get('repo_url') or ''))
    lines.append('- 项目类型：`%s`' % (result.get('project_type_label') or 'PYTHON'))
    lines.append('- 区间：`%s..%s`（%d 个提交，%d 个文件，+%d / -%d 行）' % (
        result['base_sha'][:8], result['head_sha'][:8], result['commit_count'],
        len(result['files']), result['counts']['insertions'], result['counts']['deletions']))
    lines.append('')
    if result.get('commits'):
        lines.append('## 提交')
        lines.append('')
        for c in result['commits'][:20]:
            lines.append('- `%s` %s — %s' % (c['sha'], c['author'], c['subject']))
        lines.append('')

    apis = [i for i in result['impacts'] if i['kind'] == 'api']
    logic = [i for i in result['impacts'] if i.get('kind') == 'logic']
    must = [i for i in apis if i['level'] == 'must']
    suggest = [i for i in apis if i['level'] == 'suggest']
    lines.append('## 一、结论')
    lines.append('')
    lines.append('影响接口 **%d** 个：必须回归 **%d** / 建议回归 **%d**；逻辑层变更 **%d** 个；'
                 '涉及表 %d 张、模型 %d 个。%s' % (
                     len(apis), len(must), len(suggest), len(logic),
                     len(result['tables']), len(result['models']),
                     '' if result['db_available'] else '（数据库覆盖信息不可用，标为「未知」）'))
    lines.append('')

    ar = result.get('ai_review') or {}
    if ar.get('enabled'):
        lines.append('> AI 复核（A 关联判定 + B 业务回归场景）：状态 `%s`；近似关联 %d 条，已复核 %d 条'
                     '（成立 %d / 误连剔除 %d / 结论不可信 %d）；生成回归场景 %d 条'
                     '（接口各自独立生成 %d 条，逻辑层候选 %d 个）。' % (
                         ar.get('status') or '', ar.get('candidates') or 0,
                         ar.get('reviewed') or 0, ar.get('relevant') or 0,
                         ar.get('irrelevant') or 0, ar.get('unknown') or 0,
                         ar.get('scenes') or 0, ar.get('action_refined') or 0,
                         ar.get('scene_logics') or 0))
        if ar.get('dropped_count'):
            names = '、'.join('`%s %s`' % (d.get('method') or '', d.get('path') or '')
                             for d in (ar.get('dropped') or [])[:5])
            why = (ar.get('dropped') or [{}])[0].get('reason') or ''
            lines.append('> 已从「影响接口」中剔除 %d 条误连（%s）%s' % (
                ar['dropped_count'], names or '-',
                '；例：' + why[:120] if why else ''))
        if ar.get('entry_apis_cleaned') or ar.get('action_refined'):
            lines.append('> 回归场景按接口分别独立生成：清理误连入口引用 %d 处、'
                         '其中 %d 条场景针对各接口自身 controller 逻辑生成（含前置拦截差异）。' % (
                             ar.get('entry_apis_cleaned') or 0,
                             ar.get('action_refined') or 0))
        if ar.get('unknown'):
            lines.append('> 注意：%d 条结论不可信，已保留原级别并标记「请重试」，未按不受影响处理。'
                         % ar['unknown'])
        for e in (ar.get('errors') or [])[:3]:
            lines.append('> - 复核异常：%s' % e)
        lines.append('')

    modules = {}
    for i in apis:
        d = modules.setdefault(i.get('module') or '未分类', {'must': 0, 'suggest': 0})
        d['must' if i['level'] == 'must' else 'suggest'] += 1
    if modules:
        lines += ['| 模块 | 必须回归 | 建议回归 |', '|---|---|---|']
        for m, d in sorted(modules.items(), key=lambda kv: -kv[1]['must']):
            lines.append('| %s | %d | %d |' % (m, d['must'], d['suggest']))
        lines.append('')

    def table(items, title):
        if not items:
            return
        lines.append('### %s' % title)
        lines.append('')
        lines.append('| 方法 | 路径 | 影响方式 | 模块 | 已有用例 | 说明 |')
        lines.append('|---|---|---|---|---|---|')
        for i in items:
            cases = i.get('cases') or []
            cov = ('%d 条' % len(cases)) if cases else ('未知' if not result['db_available'] else '无')
            lines.append('| %s | `%s` | %s | %s | %s | %s |' % (
                i.get('method') or '', i['target_key'], i.get('relation_label') or '',
                i.get('module') or '', cov, '；'.join(i.get('reasons') or [])[:120]))
        lines.append('')

    table([i for i in must if 'new' not in i.get('relations', [])], '必须回归')
    table([i for i in must if 'new' in i.get('relations', [])], '新增接口（需新增用例）')
    table([i for i in apis if 'removed' in i.get('relations', [])], '删除接口（破坏性）')
    table(suggest, '建议回归')

    lines.append('## 二、涉及的表 / 模型 / 共享函数')
    lines.append('')
    if result['tables']:
        lines.append('- 表：' + '、'.join('`%s`' % t for t in result['tables']))
    for m in result['models']:
        lines.append('- 模型：`%s`（新增 %s / 删除 %s / 修改 %s）' % (
            m['name'], m['added'] or '无', m['removed'] or '无', m['changed'] or '无'))
    for i in result['impacts']:
        if i['kind'] == 'symbol':
            lines.append('- 函数：`%s()` — %s' % (i['target_key'], '；'.join(i.get('reasons') or [])))
    lines.append('')

    if result['noise']:
        lines.append('## 三、被忽略的文件')
        lines.append('')
        for n in result['noise']:
            lines.append('- `%s`：仅注释/格式变化（AST 等价）' % n)
        lines.append('')

    lines.append('## 四、回归建议')
    lines.append('')
    # 与详情页口径一致：所有带回归场景的接口都纳入，必须回归排在前面
    reg_apis = [i for i in apis if i.get('scenes') or i.get('suggestions')]
    reg_apis.sort(key=lambda i: 0 if i.get('level') == 'must' else 1)
    if not reg_apis:
        lines.append('> 本次未识别出带有回归建议的接口。')
        lines.append('')
    for i in reg_apis:
        tag = '必须回归' if i.get('level') == 'must' else '建议回归'
        lines.append('### `%s %s`（%s · %s）' % (
            i.get('method'), i['target_key'], i.get('module'), tag))
        lines.append('')
        scenes = i.get('scenes') or []
        if scenes:
            for n, s in enumerate(scenes, 1):
                lines.append('%d. **前置数据**：%s' % (n, s.get('precondition') or '-'))
                lines.append('   - 操作：%s' % (s.get('action') or '-'))
                lines.append('   - 预期结果：%s' % (s.get('expected') or '-'))
                if s.get('basis'):
                    lines.append('   - 依据：`%s`' % s['basis'])
                if s.get('source') == 'local':
                    lines.append('   - 注：本地推断，未经 AI 复核')
        else:
            for s in i.get('suggestions') or []:
                lines.append('- %s' % s)
        lines.append('')

    # 通用检查项与本次改动无关，单独置底，不再混在回归建议里
    generic = []
    for i in apis + logic:
        for g in i.get('generic_checks') or []:
            if g not in generic:
                generic.append(g)
    if generic:
        lines.append('### 通用检查项（与本次改动无关，仅作兜底）')
        lines.append('')
        for g in generic[:20]:
            lines.append('- %s' % g)
        lines.append('')
    if logic:
        lines.append('## 五、逻辑层变更与验证建议')
        lines.append('')
        lines.append('> 函数体真改但可能回溯不到入口接口的逻辑单元；验证建议为静态推断，'
                     '需人工映射到实际 URL / 用例后执行。')
        lines.append('')
        for i in logic:
            lines.append('### `%s()` — `%s:%s`' % (
                i['target_key'], i.get('file') or '', i.get('line') or 0))
            lines.append('')
            for r in i.get('reasons') or []:
                lines.append('- 判定：%s' % r)
            hints = i.get('hints') or []
            if hints:
                lines.append('- 本次改动代码：%s' % '；'.join(str(h)[:100] for h in hints[:5]))
            scenes = i.get('scenes') or []
            if scenes:
                for n, s in enumerate(scenes, 1):
                    lines.append('%d. **前置数据**：%s' % (n, s.get('precondition') or '-'))
                    lines.append('   - 操作：%s' % (s.get('action') or '-'))
                    lines.append('   - 预期结果：%s' % (s.get('expected') or '-'))
                    if s.get('basis'):
                        lines.append('   - 依据：`%s`' % s['basis'])
                    if s.get('source') == 'local':
                        lines.append('   - 注：本地推断，未经 AI 复核')
            else:
                for s in i.get('suggestions') or []:
                    lines.append('- %s' % s)
            lines.append('')
    lines.append('## 六、口径与局限')
    lines.append('')
    for note in (result.get('lang_notes') or languages.lang_notes('PYTHON')):
        lines.append('- ' + note)
    lines.append('- 调用链：按函数名近似匹配，深度上限 3；同名函数可能误连。')
    lines.append('- 表影响：只认同一已有函数里该表 SQL 的变化；仅 INSERT 变化不外溢，UPDATE/DELETE 才向同表接口扩散。')
    lines.append('- 逻辑层变更：验证建议基于函数体差异与新增代码行推导，不代表真实调用关系；'
                 '未识别到入口接口时需人工映射。')
    if (result.get('ai_review') or {}).get('enabled'):
        lines.append('- AI 复核只产字段级判定，报告与用例建议仍由本地拼装；'
                     '判定为误连的近似关联已从影响接口中剔除（明细见 AI 复核小结），'
                     '标为「结论不可信」的条目保留静态规则原级别，需人工确认或重试。')
    lines.append('- 本报告为静态分析，不代表运行时一定出问题；分级用于排优先级。')
    return '\n'.join(lines)


def _snapshot(result):
    """report_json 里不带 patch（patch 单独存 cw_files，避免 JSON 过大）。"""
    snap = dict(result)
    snap['files'] = [{k: v for k, v in f.items() if k != 'patch'} for f in result['files']]
    return json.dumps(snap, ensure_ascii=False)


def _insert_id(db, sql, params):
    db.execute_update(sql, params)
    row = db.execute_single_query('SELECT LAST_INSERT_ID() AS id')
    return int(row['id']) if row else 0


def _save_change(db, repo, base, head, result, uid, branch=''):
    md = _build_md(result, repo)
    cid = _insert_id(
        db,
        'INSERT INTO cw_changes (repo_id, branch, base_sha, head_sha, commit_count, file_count, '
        'insertions, deletions, must_count, suggest_count, new_count, risk_level, status, '
        'report_json, report_md, create_by, create_time, analyze_time) '
        'VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,1,%s,%s,%s,NOW(),NOW())',
        (repo['id'], branch or repo.get('dev_branch') or '', base, head,
         result['commit_count'], len(result['files']), result['counts']['insertions'],
         result['counts']['deletions'], result['counts']['must'], result['counts']['suggest'],
         result['counts']['new'], result['risk_level'], _snapshot(result), md, uid))
    try:
        for f in result['files']:
            db.execute_update(
                'INSERT INTO cw_files (change_id, path, status, additions, deletions, patch, is_noise) '
                'VALUES (%s,%s,%s,%s,%s,%s,%s)',
                (cid, f['path'], f['status'], f['additions'], f['deletions'],
                 f.get('patch') or '', f['is_noise']))
        for idx, i in enumerate(result['impacts']):
            db.execute_update(
                'INSERT INTO cw_impacts (change_id, kind, target_key, method, module, '
                'relation_label, level, file, line, reasons, sort) '
                'VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)',
                (cid, i['kind'], i['target_key'][:300], i.get('method') or '',
                 (i.get('module') or '')[:100], i.get('relation_label') or '',
                 i['level'], (i.get('file') or '')[:300], i.get('line') or 0,
                 '；'.join(i.get('reasons') or []), idx))
    except Exception:
        # 子表写入失败时清掉主表，避免留下半截记录
        db.execute_update('DELETE FROM cw_files WHERE change_id=%s', (cid,))
        db.execute_update('DELETE FROM cw_impacts WHERE change_id=%s', (cid,))
        db.execute_update('DELETE FROM cw_changes WHERE id=%s', (cid,))
        raise
    return cid


# ---------------------------------------------------------------------------
# 仓库 CRUD
# ---------------------------------------------------------------------------
class RepoIn(BaseModel):
    id: Optional[int] = None
    name: str = ''
    repo_url: str = ''
    dev_branch: str = 'feature/dev'
    base_branch: str = 'master'
    project_type: str = 'AUTO'
    ai_review_enabled: int = 0
    token: str = ''
    enabled: int = 1


class RepoTestIn(BaseModel):
    id: Optional[int] = None
    repo_url: str = ''
    token: str = ''


class RangeIn(BaseModel):
    repo_id: int
    base: str = ''
    head: str = ''


def _repo_row(db, repo_id):
    row = db.execute_single_query(
        'SELECT * FROM cw_repos WHERE id=%s AND is_del=0', (repo_id,))
    if not row:
        raise HTTPException(status_code=404, detail='仓库不存在')
    return row


def _repo_out(row):
    return {
        'id': row['id'], 'name': row['name'], 'repo_url': row['repo_url'],
        'dev_branch': row['dev_branch'], 'base_branch': row['base_branch'],
        'project_type': languages.normalize(row.get('project_type')),
        'project_type_label': languages.label(row.get('project_type')),
        'ai_review_enabled': int(row.get('ai_review_enabled') or 0),
        'enabled': row['enabled'], 'last_sha': row['last_sha'],
        'last_sync_time': str(row['last_sync_time']) if row.get('last_sync_time') else '',
        'has_token': bool(row.get('token_enc')),
        'create_time': str(row['create_time']) if row.get('create_time') else '',
    }


def _encrypt_token(db, plain):
    from src.ai import crypto
    return crypto.encrypt(plain)


@router.get('/repos')
def list_repos():
    with get_db_handler() as db:
        rows = db.execute_query(
            'SELECT * FROM cw_repos WHERE is_del=0 ORDER BY id DESC')
    return _ok([_repo_out(r) for r in rows], total=len(rows))


@router.post('/repos')
def save_repo(data: RepoIn, request: Request):
    uid = _uid(request)
    url = (data.repo_url or '').strip()
    if not (url.startswith(('http://', 'https://', 'ssh://', 'file://'))
            or url.startswith('git@')):
        raise HTTPException(status_code=400,
                            detail='仓库地址需以 http(s)://、ssh://、file:// 或 git@ 开头')
    if not (data.dev_branch or '').strip():
        raise HTTPException(status_code=400, detail='开发分支不能为空')
    ptype = languages.normalize(data.project_type)
    with get_db_handler() as db:
        if data.id:
            row = _repo_row(db, data.id)
            token_enc = row.get('token_enc') or ''
            if data.token and not data.token.startswith('****'):
                token_enc = _encrypt_token(db, data.token)
            db.execute_update(
                'UPDATE cw_repos SET name=%s, repo_url=%s, dev_branch=%s, base_branch=%s, '
                'project_type=%s, ai_review_enabled=%s, token_enc=%s, enabled=%s, '
                'update_time=NOW() WHERE id=%s',
                (data.name.strip(), url, data.dev_branch.strip(), data.base_branch.strip(),
                 ptype, int(bool(data.ai_review_enabled)), token_enc, data.enabled, data.id))
            return _ok({'id': data.id}, '已保存')
        token_enc = _encrypt_token(db, data.token) if data.token else ''
        rid = _insert_id(
            db,
            'INSERT INTO cw_repos (name, repo_url, dev_branch, base_branch, project_type, '
            'ai_review_enabled, token_enc, enabled, create_by, create_time, update_time) '
            'VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,NOW(),NOW())',
            (data.name.strip() or url.rsplit('/', 1)[-1], url, data.dev_branch.strip(),
             data.base_branch.strip(), ptype, int(bool(data.ai_review_enabled)),
             token_enc, data.enabled, uid))
    return _ok({'id': rid}, '已新增')


@router.post('/repos/delete')
def delete_repo(data: dict):
    rid = data.get('id')
    if not rid:
        raise HTTPException(status_code=400, detail='缺少 id')
    with get_db_handler() as db:
        db.execute_update('UPDATE cw_repos SET is_del=1, update_time=NOW() WHERE id=%s', (rid,))
    return _ok(None, '已删除')


@router.post('/repos/test')
def test_repo(data: RepoTestIn):
    url = (data.repo_url or '').strip()
    token = data.token or ''
    if data.id and not token:
        with get_db_handler() as db:
            row = _repo_row(db, data.id)
            url = url or row['repo_url']
            token = _decode_token(row)
    if not url:
        raise HTTPException(status_code=400, detail='仓库地址为空')
    out = _git(None, ['ls-remote', '--heads', url], token=token, timeout=60)
    heads = [line.split('refs/heads/')[-1] for line in out.splitlines() if 'refs/heads/' in line]
    return _ok({'branches': heads[:50], 'count': len(heads)}, '连接成功')


# ---------------------------------------------------------------------------
# 同步 / 分析
# ---------------------------------------------------------------------------
@router.post('/repos/{repo_id}/sync')
def sync_repo(repo_id: int, request: Request):
    uid = _uid(request)
    with get_db_handler() as db:
        repo = _repo_row(db, repo_id)
    lock = _repo_lock(repo_id)
    if not lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail='该仓库正在同步，请稍候')
    try:
        path = _ensure_repo(repo)
        head = _rev(path, 'origin/' + repo['dev_branch']) or _rev(path, repo['dev_branch'])
        if not head:
            branches = _remote_branches(path)
            raise HTTPException(
                status_code=400,
                detail='开发分支不存在：%s；远端可用分支：%s。'
                       '如果这是本地新建的 dev 分支，请先在开发仓库执行 '
                       'git push -u origin %s' % (
                           repo['dev_branch'], '、'.join(branches) or '（读取失败）',
                           repo['dev_branch']))
        if repo['last_sha'] and repo['last_sha'] == head:
            return _ok({'unchanged': True, 'head_sha': head}, '代码无变化')

        if not repo['last_sha']:
            with get_db_handler() as db:
                db.execute_update(
                    'UPDATE cw_repos SET last_sha=%s, last_sync_time=NOW(), update_time=NOW() '
                    'WHERE id=%s', (head, repo_id))
            return _ok({'baseline': True, 'head_sha': head},
                       '已建立基线（%s）；下一次提交起开始分析' % head[:8])

        base = repo['last_sha']
        if not _is_ancestor(path, base, head):
            base = _fallback_base(path, head)
        _check_range(path, base, head)
        with get_db_handler() as db:
            result = _analyze(repo, path, base, head, db, uid)
            cid = _save_change(db, repo, base, head, result, uid)
            db.execute_update(
                'UPDATE cw_repos SET last_sha=%s, last_sync_time=NOW(), update_time=NOW() '
                'WHERE id=%s', (head, repo_id))
        return _ok({'change_id': cid, 'base_sha': base, 'head_sha': head,
                    'counts': result['counts'], 'risk_level': result['risk_level']},
                   '分析完成')
    finally:
        lock.release()


@router.post('/changes')
def create_change(data: RangeIn, request: Request):
    uid = _uid(request)
    if not data.base or not data.head:
        raise HTTPException(status_code=400, detail='请填写 base 和 head 提交')
    with get_db_handler() as db:
        repo = _repo_row(db, data.repo_id)
        exists = db.execute_single_query(
            'SELECT id FROM cw_changes WHERE repo_id=%s AND head_sha=%s',
            (data.repo_id, data.head))
        if exists:
            return _ok({'change_id': exists['id'], 'exists': True}, '该提交已分析过')
    path = _ensure_repo(repo)
    _check_range(path, data.base, data.head)
    with get_db_handler() as db:
        result = _analyze(repo, path, data.base, data.head, db, uid)
        cid = _save_change(db, repo, data.base, data.head, result, uid)
    return _ok({'change_id': cid, 'counts': result['counts'],
                'risk_level': result['risk_level']}, '分析完成')


@router.get('/changes')
def list_changes(pageNo: int = 1, pageSize: int = 20, repo_id: int = 0):
    pageNo = max(1, pageNo)
    pageSize = min(100, max(1, pageSize))
    where, params = 'c.status IN (1,3)', []
    if repo_id:
        where += ' AND c.repo_id=%s'
        params.append(repo_id)
    with get_db_handler() as db:
        total = db.execute_single_query(
            'SELECT COUNT(*) n FROM cw_changes c WHERE ' + where, tuple(params))['n']
        rows = db.execute_query(
            'SELECT c.*, r.name repo_name, r.repo_url FROM cw_changes c '
            'LEFT JOIN cw_repos r ON r.id=c.repo_id WHERE ' + where +
            ' ORDER BY c.id DESC LIMIT %s OFFSET %s',
            tuple(params) + (pageSize, (pageNo - 1) * pageSize))
    data = []
    for r in rows:
        data.append({
            'id': r['id'], 'repo_id': r['repo_id'], 'repo_name': r.get('repo_name') or '',
            'branch': r['branch'], 'base_sha': r['base_sha'], 'head_sha': r['head_sha'],
            'commit_count': r['commit_count'], 'file_count': r['file_count'],
            'insertions': r['insertions'], 'deletions': r['deletions'],
            'must_count': r['must_count'], 'suggest_count': r['suggest_count'],
            'new_count': r['new_count'], 'risk_level': r['risk_level'],
            'status': r['status'],
            'create_time': str(r['create_time']) if r.get('create_time') else '',
        })
    return _ok(data, total=total)


@router.get('/changes/{change_id}')
def get_change(change_id: int):
    with get_db_handler() as db:
        row = db.execute_single_query(
            'SELECT c.*, r.name repo_name, r.repo_url FROM cw_changes c '
            'LEFT JOIN cw_repos r ON r.id=c.repo_id WHERE c.id=%s', (change_id,))
        if not row:
            raise HTTPException(status_code=404, detail='变更记录不存在')
        files = db.execute_query(
            'SELECT path, status, additions, deletions, is_noise, patch FROM cw_files '
            'WHERE change_id=%s ORDER BY id', (change_id,))
        # 报告是快照，cases 组装时未带 enabled；读取时实时补一次接口启用状态，
        # 让「已禁用接口」不再作为回归目标（对存量报告同样生效）。
        try:
            iface_enabled = {
                r['id']: int(r.get('enabled') or 0)
                for r in db.execute_query('SELECT id, enabled FROM api_interfaces')
            }
        except Exception as e:
            logger.warning('补充接口启用状态失败: %s', e)
            iface_enabled = {}
    try:
        report = json.loads(row.get('report_json') or '{}')
    except Exception:
        report = {}
    for _imp in (report.get('impacts') or []):
        for _case in (_imp.get('cases') or []):
            # 查不到（接口已删除）默认视为启用，避免误伤
            _case['enabled'] = iface_enabled.get(_case.get('id'), 1)
    return _ok({
        'change': {
            'id': row['id'], 'repo_id': row['repo_id'],
            'repo_name': row.get('repo_name') or '', 'repo_url': row.get('repo_url') or '',
            'branch': row['branch'], 'base_sha': row['base_sha'], 'head_sha': row['head_sha'],
            'commit_count': row['commit_count'], 'file_count': row['file_count'],
            'insertions': row['insertions'], 'deletions': row['deletions'],
            'must_count': row['must_count'], 'suggest_count': row['suggest_count'],
            'new_count': row['new_count'], 'risk_level': row['risk_level'],
            'status': row['status'], 'error_msg': row.get('error_msg') or '',
            'create_time': str(row['create_time']) if row.get('create_time') else '',
            'analyze_time': str(row['analyze_time']) if row.get('analyze_time') else '',
        },
        'files': files,
        'report': report,
    })


@router.post('/changes/{change_id}/analyze')
def reanalyze(change_id: int, request: Request):
    uid = _uid(request)
    with get_db_handler() as db:
        row = db.execute_single_query('SELECT * FROM cw_changes WHERE id=%s', (change_id,))
        if not row:
            raise HTTPException(status_code=404, detail='变更记录不存在')
        repo = _repo_row(db, row['repo_id'])
    path = _ensure_repo(repo)
    _check_range(path, row['base_sha'], row['head_sha'])
    with get_db_handler() as db:
        result = _analyze(repo, path, row['base_sha'], row['head_sha'], db, uid)
        db.execute_update('DELETE FROM cw_files WHERE change_id=%s', (change_id,))
        db.execute_update('DELETE FROM cw_impacts WHERE change_id=%s', (change_id,))
        db.execute_update(
            'UPDATE cw_changes SET commit_count=%s, file_count=%s, insertions=%s, deletions=%s, '
            'must_count=%s, suggest_count=%s, new_count=%s, risk_level=%s, status=1, error_msg=NULL, '
            'report_json=%s, report_md=%s, analyze_time=NOW() WHERE id=%s',
            (result['commit_count'], len(result['files']), result['counts']['insertions'],
             result['counts']['deletions'], result['counts']['must'], result['counts']['suggest'],
             result['counts']['new'], result['risk_level'], _snapshot(result),
             _build_md(result, repo), change_id))
        for f in result['files']:
            db.execute_update(
                'INSERT INTO cw_files (change_id, path, status, additions, deletions, patch, is_noise) '
                'VALUES (%s,%s,%s,%s,%s,%s,%s)',
                (change_id, f['path'], f['status'], f['additions'], f['deletions'],
                 f.get('patch') or '', f['is_noise']))
        for idx, i in enumerate(result['impacts']):
            db.execute_update(
                'INSERT INTO cw_impacts (change_id, kind, target_key, method, module, '
                'relation_label, level, file, line, reasons, sort) '
                'VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)',
                (change_id, i['kind'], i['target_key'][:300], i.get('method') or '',
                 (i.get('module') or '')[:100], i.get('relation_label') or '', i['level'],
                 (i.get('file') or '')[:300], i.get('line') or 0,
                 '；'.join(i.get('reasons') or []), idx))
    return _ok({'counts': result['counts'], 'risk_level': result['risk_level']}, '重新分析完成')


@router.get('/changes/{change_id}/report')
def get_report(change_id: int):
    with get_db_handler() as db:
        row = db.execute_single_query(
            'SELECT report_md FROM cw_changes WHERE id=%s', (change_id,))
    if not row or not row.get('report_md'):
        raise HTTPException(status_code=404, detail='报告不存在')
    return PlainTextResponse(row['report_md'], media_type='text/markdown; charset=utf-8')


class InterfaceAssetCreate(BaseModel):
    """codewatch「影响接口」里接口库查不到的接口，直接补建到接口资产库。"""
    name: Optional[str] = None
    method: Optional[str] = 'GET'
    url: str
    group: Optional[str] = None
    remark: Optional[str] = None
    params: Optional[str] = None         # 查询参数（JSON 字符串），可由代码解析预填
    body: Optional[str] = None           # 请求体（JSON 字符串），可由代码解析预填
    change_id: Optional[int] = None      # 来源变更记录，仅作追溯，不入库


class InterfaceParamsReq(BaseModel):
    """按代码解析某接口的请求参数字段。"""
    change_id: Optional[int] = None      # 来源变更记录，用于定位仓库与版本
    repo_id: Optional[int] = None        # 直接指定仓库（与 change_id 二选一）
    ref: Optional[str] = None            # 解析的版本，默认取变更记录的 head_sha
    target_key: str                      # 接口路径
    method: Optional[str] = 'GET'


# 解析索引缓存：ProjectIndex 构建一次要全仓 AST 解析（PHP 大仓实测 20s+），
# 同一仓库同一版本反复解析参数时复用，避免每次都重建。
_INDEX_CACHE = {}
_INDEX_CACHE_GUARD = threading.Lock()
_INDEX_CACHE_MAX = 3


def _get_index(repo, path, ref):
    """取（并缓存）指定仓库指定版本的解析索引。"""
    key = (repo['id'], ref, repo.get('project_type') or 'AUTO')
    with _INDEX_CACHE_GUARD:
        hit = _INDEX_CACHE.get(key)
    if hit is not None:
        return hit
    known = set()
    try:
        with get_db_handler() as db:
            known = {r['TABLE_NAME'].lower() for r in db.execute_query(
                'SELECT TABLE_NAME FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE()')}
    except Exception as e:
        logger.warning('读取表清单失败（参数解析不依赖它，可忽略）：%s', e)
    index = analyzer.ProjectIndex(path, ref, known, repo.get('project_type') or 'AUTO')
    with _INDEX_CACHE_GUARD:
        if len(_INDEX_CACHE) >= _INDEX_CACHE_MAX:
            _INDEX_CACHE.pop(next(iter(_INDEX_CACHE)))
        _INDEX_CACHE[key] = index
    return index


def _norm_json_field(value, label):
    """校验并归一化要写进 api_interfaces.params / body 的 JSON 文本。

    这两列是 TEXT，存的是 JSON 字符串。写坏 JSON 会让接口执行期
    json.loads 抛错、整个接口跑不起来，所以这里先校验再落库；
    空值统一存 NULL 而不是空串。
    """
    if value is None:
        return None
    if isinstance(value, (dict, list)):
        text = json.dumps(value, ensure_ascii=False)
    else:
        text = str(value).strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
    except Exception:
        raise HTTPException(status_code=400, detail='%s不是合法 JSON' % label)
    if not isinstance(parsed, (dict, list)):
        raise HTTPException(status_code=400, detail='%s必须是 JSON 对象或数组' % label)
    if len(text.encode('utf-8')) > 60000:
        raise HTTPException(status_code=400, detail='%s过长，请精简后再提交' % label)
    return text


@router.post('/interfaces/params')
def parse_interface_params(data: InterfaceParamsReq, request: Request):
    """按代码解析接口的请求参数字段（路径参数 / Query / 请求体字段）。

    优先复用分析快照里已解析好的 request_params（零成本）；老快照没有时，
    回退到「基于缓存仓重新静态解析」——纯 AST 解析，不调模型、不烧 AI 额度。
    """
    uid = _uid(request)
    repo_id = data.repo_id
    ref = (data.ref or '').strip()
    if data.change_id:
        with get_db_handler() as db:
            row = db.execute_single_query(
                'SELECT repo_id, head_sha, report_json FROM cw_changes WHERE id=%s',
                (data.change_id,))
            if not row:
                raise HTTPException(status_code=404, detail='变更记录不存在')
            repo_id = repo_id or row['repo_id']
            ref = ref or row['head_sha']
            report = {}
            try:
                report = json.loads(row.get('report_json') or '{}')
            except Exception:
                report = {}
        # 快照里已有结构化参数，直接返回
        for imp in (report.get('impacts') or []):
            if imp.get('kind') != 'api':
                continue
            if imp.get('target_key') != data.target_key:
                continue
            if (imp.get('method') or '').upper() != (data.method or 'GET').upper():
                continue
            rp = imp.get('request_params')
            # 只认同版本快照。修复解析规则（如支持验证器 scene）后，存量快照里
            # 的旧字段集必须失效并回退实时解析，否则用户重启后端仍看到错参数。
            if rp and rp.get('spec_version') == analyzer.REQUEST_SPEC_VERSION:
                return _ok({'request_params': rp, 'source': 'snapshot'})
    if not repo_id:
        raise HTTPException(status_code=400, detail='缺少仓库信息')
    with get_db_handler() as db:
        repo = _repo_row(db, repo_id)
    path = _ensure_repo(repo)
    if not ref:
        ref = repo.get('last_sha') or 'HEAD'
    index = _get_index(repo, path, ref)
    route = analyzer.locate_route(index, data.target_key, data.method)
    if not route:
        return _ok({'request_params': analyzer.extract_request_spec(None, index, data.target_key),
                    'source': 'repo'},
                   msg='未在代码中定位到该接口，可能路径已变更或方法不匹配')
    spec = analyzer.extract_request_spec(route, index, data.target_key)
    return _ok({'request_params': spec, 'source': 'repo'})


@router.post('/interfaces')
def create_interface_asset(data: InterfaceAssetCreate, request: Request):
    """把「影响接口」补建到接口资产库 api_interfaces。

    幂等：归一化（比照 analyzer.match_interfaces 的 norm_path，忽略 /api/ 前缀与
    路径参数）后同 method + url 已存在时，直接返回既有记录、不重复插入。
    只按「完全相同」判重、不套用 match_interfaces 的末两段兜底——那是给分析做
    宽松匹配的，若拿它判重会把「路径末两段相同但并非同一接口」误判成已存在。
    """
    uid = _uid(request)
    url = (data.url or '').strip()
    method = (data.method or 'GET').strip().upper()
    if not url:
        raise HTTPException(status_code=400, detail='接口路径不能为空')
    name = (data.name or '').strip() or ('%s %s' % (method, url))[:100]
    group = (data.group or '').strip()[:100]
    remark = (data.remark or '').strip()
    params = _norm_json_field(data.params, '查询参数')
    body = _norm_json_field(data.body, '请求体')
    with get_db_handler() as db:
        rows = db.execute_query(
            'SELECT id, name, method, url, `group` FROM api_interfaces')
        norm = analyzer.norm_path(url)
        hit = None
        for r in rows:
            if (r.get('method') or 'GET').upper() != method:
                continue
            if analyzer.norm_path(r.get('url')) == norm:
                hit = r
                break
        if hit:
            return _ok({'id': hit['id'], 'name': hit.get('name') or name,
                        'method': method, 'url': url,
                        'group': hit.get('group') or '', 'existed': True},
                       msg='该接口已存在于接口库，未重复新增')
        db.execute_update(
            'INSERT INTO api_interfaces '
            '(name, method, url, remark, `group`, params, body, '
            'create_by, create_time, update_time) '
            'VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW(), NOW())',
            (name, method, url, remark, group, params, body, uid))
        # execute_update 返回的是影响行数，自增 id 必须另取 LAST_INSERT_ID()
        new_id = db.execute_query('SELECT LAST_INSERT_ID() as id')[0]['id']
    return _ok({'id': new_id, 'name': name, 'method': method, 'url': url,
                'group': group, 'existed': False,
                'has_params': bool(params), 'has_body': bool(body)},
               msg='接口已新增到接口库')



# ---------------------------------------------------------------------------
# 影响接口批量回归：把变更报告里「已入库」的接口组装成自动化计划并执行
# ---------------------------------------------------------------------------
class RegressionRunReq(BaseModel):
    change_id: int
    env_id: Optional[int] = None
    # 显式指定要跑的接口 id；不传则自动取 change 报告里 cases 非空的接口
    interface_ids: Optional[list] = None
    name: str = '代码回归'


@router.post('/regression/run')
async def run_change_regression(data: RegressionRunReq, request: Request):
    """对某次变更的影响接口做批量回归。

    只纳入**接口资产库 api_interfaces 里已存在**的接口（报告里 cases 非空的那批），
    未入库的接口不参与。组装成一个自动化执行计划（默认名「代码回归」）后立即执行，
    执行记录落入 api_executions、可在「执行总结」按计划追溯。

    复用 automation.run_schedule_by_id，不重复实现 HTTP 调用与断言逻辑。
    """
    # 延迟导入，避免 code_watch <-> automation 模块级循环引用
    from src.routers import automation as AU

    uid = _uid(request)
    name = (data.name or '').strip() or '代码回归'
    env_id = data.env_id

    with get_db_handler() as db:
        row = db.execute_single_query(
            'SELECT report_json FROM cw_changes WHERE id = %s', (data.change_id,))
        if not row:
            raise HTTPException(status_code=404, detail='变更记录不存在')

        # 环境校验（与 automation 试跑口径一致：必须显式选，不给默认兜底）
        if env_id is None:
            raise HTTPException(status_code=400, detail='请选择执行环境')
        try:
            AU._resolve_env(db, env_id)
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=400, detail='执行环境无效: %s' % e)

        # 收集要回归的接口 id：显式传则用显式值，否则从报告 cases 里取
        ids = data.interface_ids
        if ids is None:
            try:
                report = json.loads(row.get('report_json') or '{}')
            except Exception:
                report = {}
            ids = []
            for imp in (report.get('impacts') or []):
                if imp.get('kind') != 'api':
                    continue
                for c in (imp.get('cases') or []):
                    cid = c.get('id') if isinstance(c, dict) else None
                    try:
                        cid = int(cid) if cid is not None else None
                    except Exception:
                        cid = None
                    if cid and cid not in ids:
                        ids.append(cid)
        # 归一化并去重
        norm_ids, seen = [], set()
        for x in (ids or []):
            try:
                iid = int(x)
            except Exception:
                continue
            if iid not in seen:
                seen.add(iid)
                norm_ids.append(iid)
        if not norm_ids:
            raise HTTPException(status_code=400, detail='当前变更没有已入库的影响接口可回归')

        # 校验这些 id 确实都在接口库里（未入库的 insist 不参与）
        marks = ','.join(['%s'] * len(norm_ids))
        valid = db.execute_query(
            'SELECT id, name, method, url FROM api_interfaces WHERE id IN (%s)' % marks,
            tuple(norm_ids))
        valid_ids = {r['id'] for r in valid}
        missing = [i for i in norm_ids if i not in valid_ids]
        if missing:
            raise HTTPException(status_code=400,
                                detail='以下接口 id 不在接口库中: %s' % ', '.join(map(str, missing)))
        db.execute_update(
            'INSERT INTO api_schedules '
            '(name, interface_ids, cron_expr, enabled, env_id, on_failure, '
            ' prepend_refs, create_by, create_time, update_time) '
            'VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW(), NOW())',
            (name, json.dumps(norm_ids), '', 1, env_id, 1, '[]', uid))
        schedule_id = db.execute_query('SELECT LAST_INSERT_ID() as id')[0]['id']

    # 立即执行计划（执行记录异步落库由 automation 内部完成）
    result = await AU.run_schedule_by_id(schedule_id, trigger='manual', run_by=uid)
    if result.get('error'):
        # 计划已创建但执行失败：仍返回计划 id，便于到执行总结里排查
        return _ok({'schedule_id': schedule_id, 'interface_count': len(norm_ids),
                    'executed': 0, 'success': 0, 'error': result['error']},
                   msg='计划已创建，但执行失败: %s' % result['error'])

    return _ok({
        'schedule_id': schedule_id,
        'name': name,
        'interface_count': len(norm_ids),
        'executed': result.get('executed', 0),
        'success': result.get('success', 0),
        'failed': max(result.get('executed', 0) - result.get('success', 0), 0),
    }, msg='回归计划「%s」已创建并执行，共 %d 个接口' % (name, len(norm_ids)))
