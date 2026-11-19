# -*- coding: utf-8 -*-
"""代码变更影响分析的 AI 复核层（A 号位 + B 号位）。

A：对静态规则产出的「近似关联」（caller / table / model）做字段级复核与重分级。
B：以「被改动的逻辑单元」为核心，基于真实 diff / 新增代码行生成结构化业务回归场景，
   投影到入口接口；模板化的 200 / 鉴权 / 边界项由 analyzer 归入 generic_checks 置底展示。

边界（与方案一致，改动时不要破坏）：
1. analyzer.py 保持纯函数、零 src.ai 依赖、可离线可测试；
   本模块只读写它产出的 result 字典，不参与 diff / AST / 覆盖匹配。
2. AI 只产字段级判定（Pydantic 枚举约束）；报告、编号、落库一律本地确定性拼装。
3. 判定失败 / 额度不足 / 模型未配置 → 保留纯规则结果并标 unknown，
   **绝不把「没判定」降级成「不受影响」**。
4. 确定性关联（direct / new / removed）不送模型复核，避免 AI 误降真实影响。
5. 规模有硬上限：大仓不会一次烧掉几十次模型调用。
6. A 判定为 irrelevant（有明确反证）的近似关联会从 impacts 中剔除并重算 counts/risk；
   unknown、未复核、确定性关联一律保留，绝不做「没判定就不受影响」的降级。
7. 剔除误连接口后，同步清理逻辑层改动单元的 entry_apis，否则 B 号位会把已剔除的
   接口喂给模型，场景 action 里写出「通过 <已剔除接口> 调用」与最终结论自相矛盾。
8. 场景投影只面向最终保留的接口，并按「改动单元」分桶；最后再按接口真实入参
   改写 action，模型只产一个字段，校验/去重/截断/失败保留原文全部本地完成。
"""
import json
import logging
import re

logger = logging.getLogger(__name__)

# 只有这几类关系是「静态近似推断」，才值得让模型复核
UNCERTAIN = ('caller', 'table', 'model')
DETERMINISTIC = ('direct', 'new', 'removed')

BATCH_A = 20
BATCH_B = 8
MAX_REVIEW_ITEMS = 100
MAX_SCENE_APIS = 16
MAX_SCENE_LOGICS = 8

_TAG = {
    'relevant': 'AI 复核：关联成立',
    'irrelevant': 'AI 复核：判定为误连，已从影响接口中剔除',
    'unknown': 'AI 复核：结论不可信，请重试',
}


def _patch_brief(files):
    """从文件 diff 里抽一小段 +/- 行，给模型一点代码证据。

    只取每个文件 patch 的前 8000 字符，避免大仓 150KB 的 diff 把整批 token 吃光。
    上限比早期放宽：调用链复核需要看到「被改函数里到底改了哪个分支」，
    400 字符常常只够两行，模型会因证据不足一律判 unknown。
    """
    out = {}
    for f in files or []:
        patch = f.get('patch') or ''
        if not patch:
            continue
        lines = [ln for ln in patch[:8000].splitlines()
                 if ln.startswith(('+', '-')) and not ln.startswith(('+++', '---'))][:20]
        if lines:
            out[f.get('path') or ''] = '\n'.join(lines)[:700]
    return out


def _mark_unknown(imp):
    """模型没给结论：保留原级别、保留原建议，只打不可信标记。"""
    imp['ai_verdict'] = 'unknown'
    imp['ai_reason'] = ''
    reasons = list(imp.get('reasons') or [])
    if _TAG['unknown'] not in reasons:
        reasons.append(_TAG['unknown'])
    imp['reasons'] = reasons


def recount(result):
    """A 号位会改 level，必须重算 counts / risk，否则页面与快照对不上。"""
    apis = [i for i in result.get('impacts') or [] if i.get('kind') == 'api']
    must = [i for i in apis if i.get('level') == 'must']
    suggest = [i for i in apis if i.get('level') == 'suggest']
    new = [i for i in must if 'new' in (i.get('relations') or [])]
    counts = result.setdefault('counts', {})
    counts['must'] = len(must)
    counts['suggest'] = len(suggest)
    counts['new'] = len(new)
    result['risk_level'] = '高' if len(must) >= 5 else ('中' if must else '低')
    return result


def _drop_irrelevant(result, st):
    """把 AI 判定为误连的近似关联从影响接口里剔除，不再污染列表 / counts / 报告。

    只处理 `kind=api` 且 `ai_verdict='irrelevant'` 的项：
    - 确定性关联（direct/new/removed）压根没送复核，不受影响；
    - unknown / 未复核 / 复核异常一律保留（铁律：判定失败绝不降级成「不受影响」）。
    被剔除的接口与模型理由记进 ai_review.dropped，报告与前端可追溯。
    """
    kept, dropped = [], []
    for imp in result.get('impacts') or []:
        if imp.get('kind') == 'api' and imp.get('ai_verdict') == 'irrelevant':
            dropped.append({
                'method': imp.get('method') or '',
                'path': imp.get('target_key') or '',
                'relation': imp.get('relation_label') or imp.get('relation') or '',
                'reason': (imp.get('ai_reason') or '')[:200],
                'receiver_type': (imp.get('evidence') or {}).get('receiver_type') or '',
                'changed_class': (imp.get('evidence') or {}).get('changed_class') or '',
            })
            continue
        kept.append(imp)
    if dropped:
        result['impacts'] = kept
    st['dropped'] = dropped[:20]
    st['dropped_count'] = len(dropped)
    return result


def _clean_entry_apis(result, dropped):
    """1/2：A 剔除误连接口后，同步清掉逻辑层改动单元的入口列表。

    `entry_apis` 是 analyzer 静态回溯出来的全量路径，里面的接口可能刚被 AI 判为误连。
    不清理的话，B 号位的 `_scene_payload` 会把这些路径原样喂给模型，模型就会把
    「通过 <已剔除接口> 调用」写进 action，与最终影响接口清单自相矛盾。
    """
    paths = {d.get('path') for d in (dropped or []) if d.get('path')}
    if not paths:
        return 0
    n = 0
    for imp in result.get('impacts') or []:
        before = imp.get('entry_apis') or []
        if not before:
            continue
        kept = [e for e in before
                if (e.get('path') if isinstance(e, dict) else str(e)) not in paths]
        if len(kept) != len(before):
            imp['entry_apis'] = kept
            n += len(before) - len(kept)
    return n


def _scrub_scene_paths(targets, dropped):
    """1：兜底把场景文本里残留的已剔除接口引用改成本条自己的入口接口。

    路径边界必须挡住「/create」误伤「/create_by_code」——后者 `/create` 后面跟的是 `_`，
    用 `(?![A-Za-z0-9_/-])` 只替换完整路径，不做裸字符串 replace。
    """
    paths = sorted({d.get('path') for d in (dropped or []) if d.get('path')},
                   key=len, reverse=True)
    if not paths:
        return 0
    n = 0
    for imp in targets:
        repl = imp.get('target_key') or '' if imp.get('kind') == 'api' else ''
        if not repl:
            ea = imp.get('entry_apis') or []
            first = ea[0] if ea else None
            repl = (first.get('path') if isinstance(first, dict) else '') \
                or '对应入口接口（需人工确认）'
        for s in imp.get('scenes') or []:
            text = s.get('action') or ''
            new = text
            for p in paths:
                new = re.sub(r'%s(?![A-Za-z0-9_/\-])' % re.escape(p), repl, new)
            if new != text:
                s['action'] = new[:200]
                n += 1
    return n


def _model_name(out):
    return (out.get('model') or {}).get('name') or ''


def _review_impacts(result, db, uid, st, runner, ai_schema):
    """A：批量复核近似关联。"""
    patches = _patch_brief(result.get('files'))
    targets = []
    for imp in result.get('impacts') or []:
        if imp.get('kind') != 'api':
            continue
        rels = imp.get('relations') or []
        if any(r in DETERMINISTIC for r in rels):
            continue
        if not any(r in UNCERTAIN for r in rels):
            continue
        targets.append(imp)
    targets.sort(key=lambda i: 0 if i.get('level') == 'must' else 1)
    targets = targets[:MAX_REVIEW_ITEMS]
    st['candidates'] = len(targets)
    if not targets:
        return

    for start in range(0, len(targets), BATCH_A):
        batch = targets[start:start + BATCH_A]
        items = []
        for j, imp in enumerate(batch):
            ev = imp.get('evidence') or {}
            items.append({
                'idx': j,
                'method': imp.get('method') or '',
                'path': imp.get('target_key') or '',
                'relations': imp.get('relations') or [],
                'level': imp.get('level') or '',
                'reasons': [str(x)[:100] for x in (imp.get('reasons') or [])[:2]],
                # 链路证据：路由注册行 / 真实调用行 / 误连反证 / 被改函数定位
                'evidence_kind': ev.get('evidence_kind') or 'name_only',
                'route_reg': ev.get('route_reg') or '',
                'call_site': ev.get('call_site') or '',
                'call_site_other': ev.get('call_site_other') or '',
                'other_callee': ev.get('other_callee') or '',
                'changed_func': ev.get('changed_func') or '',
                # 类归属证据：调用点 receiver 的类 / 被改函数所属类 / 类型声明原文。
                # 缺了这三个字段，模型只能把 `$this->services->apply()` 脑补成
                # 被改的 CreatorServices::apply（#14 误判 relevant 的根因）。
                'receiver_type': ev.get('receiver_type') or '',
                'changed_class': ev.get('changed_class') or '',
                'receiver_decl': ev.get('receiver_decl') or '',
                # 旧实现按 imp['file']（调用方 controller）取 patch，恒为空；
                # 真正的 diff 在被改函数所在文件 changed_file 里。
                'changed_code': (patches.get(ev.get('changed_file') or '') or '')[:700],
            })
        try:
            out = runner.run_structured(
                db, uid, 'codewatch', 'cw_impact_review',
                {'items_json': json.dumps(items, ensure_ascii=False)},
                'reviews', ai_schema.CwImpactReviewItem, limit=len(batch))
        except Exception as e:  # noqa: BLE001  额度/上游/schema 失败都不能中断同步
            logger.warning('codewatch AI 复核 A 第 %d 批失败：%s', start // BATCH_A + 1, e)
            st['errors'].append('复核第 %d 批失败：%s' % (start // BATCH_A + 1, str(e)[:120]))
            for imp in batch:
                _mark_unknown(imp)
                st['unknown'] += 1
            st['reviewed'] += len(batch)
            continue

        st['batches'] += 1
        name = _model_name(out)
        if name and name not in st['models']:
            st['models'].append(name)
        by_idx = {}
        for r in out.get('items') or []:
            try:
                k = int(r.get('idx'))
            except (TypeError, ValueError):
                continue
            by_idx.setdefault(k, r)

        for j, imp in enumerate(batch):
            r = by_idx.get(j)
            if not r:
                _mark_unknown(imp)
                st['unknown'] += 1
                continue
            verdict = r.get('verdict') or 'unknown'
            level = r.get('level') or 'keep'
            imp['ai_verdict'] = verdict
            imp['ai_reason'] = (r.get('reason') or '')[:200]
            if verdict == 'unknown':
                _mark_unknown(imp)
                st['unknown'] += 1
                continue
            if verdict == 'irrelevant':
                # 只降级不删除：保留可追溯，人工仍能在「建议回归」里看到
                if imp.get('level') == 'must':
                    imp['level'] = 'suggest'
                imp['reasons'] = list(imp.get('reasons') or []) + [_TAG['irrelevant']]
                st['irrelevant'] += 1
                continue
            # relevant：允许按模型建议重分级，但 drop 一律按降级处理，绝不删项
            if level == 'drop':
                if imp.get('level') == 'must':
                    imp['level'] = 'suggest'
            elif level in ('must', 'suggest'):
                imp['level'] = level
            tag = _TAG['relevant']
            if level != 'keep':
                tag += '（AI 建议 %s）' % level
            imp['reasons'] = list(imp.get('reasons') or []) + [tag]
            st['relevant'] += 1
        st['reviewed'] += len(batch)


SCENE_PER_TARGET = 3
# 单接口最多展示多少条回归场景（接口各自独立生成，不再按「改动单元」分桶截断）。
MAX_SCENES_PER_API = 12
# 模型偶尔不守约束，本地再挡一道纯模板句式（业务断言里出现 200 不算，只拦固定短语）
_GENERIC_BAN = ('HTTP 200 且', 'body.code', '无 token', '错误 token',
                '写后清理', '建议全面回归', '分页 0/100000')


def _scene_payload(imp, idx, patches):
    """把「本次改动的真实代码证据」裁到字段级喂给场景生成模型。

    接口项以前只拿到一句「近似匹配 xxx() 被修改」，模型无从得知改了什么；
    这里补上被改函数定位、真实 diff、新增代码行、回溯到的入口接口。
    """
    ev = imp.get('evidence') or {}
    is_logic = imp.get('kind') == 'logic'
    changed_file = ev.get('changed_file') or imp.get('file') or ''
    return {
        'idx': idx,
        'scope': 'logic' if is_logic else 'api',
        # 同一仓库里同名函数（如两个 controller 各有 createByCode）会各自产
        # 一条 logic 项，带上 文件:行号 模型才分得清是哪一个改动单元。
        'target': ('%s() @ %s:%s' % (imp.get('target_key'), imp.get('file') or '',
                                     imp.get('line') or 0))
        if is_logic else (imp.get('target_key') or ''),
        'method': imp.get('method') or '',
        'changed_func': ev.get('changed_func') or ('%s()' % imp.get('target_key') if is_logic else ''),
        'changed_file': changed_file,
        'diff': (patches.get(changed_file) or '')[:700],
        'hints': [str(h)[:100] for h in (imp.get('hints') or [])[:4]],
        'entry_apis': [str(x.get('path') or '') for x in (imp.get('entry_apis') or [])][:6],
        'generic_checks': [str(x)[:80] for x in (imp.get('generic_checks') or [])[:4]],
        # 接口自身方法体（仅 api scope 有值）：用于识别调用被改函数前的拦截逻辑
        'controller_body': str(ev.get('controller_body') or '')[:600],
    }


def _scene_key(item):
    return (item.get('precondition'), item.get('action'), item.get('expected'))


def _put_scene(imp, item, limit=SCENE_PER_TARGET):
    scenes = list(imp.get('scenes') or [])
    if len(scenes) >= limit or any(_scene_key(s) == _scene_key(item) for s in scenes):
        return False
    scenes.append(item)
    imp['scenes'] = scenes
    return True


def _attach_scenes(batch, out, st):
    """模型只产字段级结论，本地负责校验、去重、截断、补依据、计数。"""
    n = 0
    for sc in out.get('items') or []:
        try:
            idx = int(sc.get('idx'))
        except (TypeError, ValueError):
            continue
        if not (0 <= idx < len(batch)):
            continue
        item = {k: str(sc.get(k) or '').strip()[:200]
                for k in ('precondition', 'action', 'expected', 'basis')}
        if not (item['precondition'] and item['action'] and item['expected']):
            continue
        if any(k in (item['precondition'] + item['action'] + item['expected'])
               for k in _GENERIC_BAN):
            continue
        if not item['basis']:
            hints = batch[idx].get('hints') or []
            item['basis'] = str(hints[0])[:200] if hints else ''
        item['source'] = 'ai'
        if _put_scene(batch[idx], item):
            n += 1
    st['scenes'] += n
    return n


def _gen_api_scenes(apis, logics, result, db, uid, st, runner, ai_schema):
    """给每个入口接口**独立生成**回归场景（取代旧的「逻辑单元场景投影 + action 改写」）。

    旧实现：场景只在逻辑层改动单元生成一次，再原样复制到每个入口接口，只把 action
    前缀换成接口路径 —— 于是两个调用同一函数的接口（如 #15 的 /creator/update 与
    /creator/profile_save）拿到逐字相同的场景，连 precondition/expected 都一样，
    而且 profile_save 在 controller 里对空 nickname 有 `empty()` 拦截、空串根本到
    不了被改函数，复制来的场景却是错的。

    新实现：以「接口」为单位生成。对每个入口接口，把它的 controller 方法体
    （controller_body）与被改代码（direct 用接口自身 diff；caller 用回溯到的逻辑单元
    diff）一起喂给模型，让模型针对该接口真实的前置校验/拦截写出不同的前置与预期。
    逻辑层 tab 仍由 _gen_scenes(logics) 单独生成（不含接口上下文）。
    """
    patches = _patch_brief(result.get('files'))
    # api path -> 回溯到的逻辑单元（可能多个）的改代码信息
    src = {}
    for lg in logics:
        ev = lg.get('evidence') or {}
        cf = ev.get('changed_file') or lg.get('file') or ''
        diff = (patches.get(cf) or '')[:700]
        unit = '%s@%s:%s' % (lg.get('target_key'), lg.get('file'), lg.get('line'))
        for e in lg.get('entry_apis') or []:
            p = e.get('path') if isinstance(e, dict) else ''
            if p:
                src.setdefault(p, []).append((unit, cf, diff, ev.get('changed_func') or ''))

    for api in apis:
        p = api.get('target_key')
        ev = api.get('evidence') or {}
        if p in src:
            units = src[p]
            cf = units[0][1]
            diff = '\n'.join(u[2] for u in units)[:900]
            changed_func = next((u[3] for u in units if u[3]), ev.get('changed_func') or '')
            ev.update({'changed_file': cf, 'changed_func': changed_func})
            api['_tags'] = 'logic'
        else:
            cf = ev.get('changed_file') or api.get('file') or ''
            diff = (patches.get(cf) or '')[:700]
            ev.update({'changed_file': cf, 'changed_func': ev.get('changed_func') or ''})
            api['_tags'] = 'api'
        if not ev.get('controller_body'):
            ev['controller_body'] = ''
    before = st['scenes']
    _gen_scenes(apis, result, db, uid, st, runner, ai_schema)
    st['action_refined'] = max(0, st['scenes'] - before)  # 接口各自独立生成的场景数


def _gen_scenes(targets, result, db, uid, st, runner, ai_schema):
    """按批调用模型生成结构化场景；任何异常都吞掉，不阻断同步。"""
    patches = _patch_brief(result.get('files'))
    for start in range(0, len(targets), BATCH_B):
        batch = targets[start:start + BATCH_B]
        items = [_scene_payload(imp, j, patches) for j, imp in enumerate(batch)]
        try:
            out = runner.run_structured(
                db, uid, 'codewatch', 'cw_scene_gap',
                {'items_json': json.dumps(items, ensure_ascii=False)},
                'scenes', ai_schema.CwRegressionSceneItem,
                limit=len(batch) * SCENE_PER_TARGET)
        except Exception as e:  # noqa: BLE001
            logger.warning('codewatch AI 场景生成第 %d 批失败：%s', start // BATCH_B + 1, e)
            st['errors'].append('场景生成第 %d 批失败：%s' % (
                start // BATCH_B + 1, str(e)[:120]))
            continue
        st['batches'] += 1
        name = _model_name(out)
        if name and name not in st['models']:
            st['models'].append(name)
        _attach_scenes(batch, out, st)


def _local_fallback(targets, st):
    """AI 不可用时，至少给一条指向真实改动行的对比场景，并明示未经模型复核。"""
    n = 0
    for imp in targets:
        if imp.get('scenes'):
            continue
        hints = [str(h)[:120] for h in (imp.get('hints') or []) if str(h).strip()]
        ev = imp.get('evidence') or {}
        basis = hints[0] if hints else (ev.get('changed_func') or '')
        if not basis:
            continue
        item = {
            'precondition': '按本次改动涉及的数据状态准备两组入参（改动前会被拦截 / 改动后应放行）',
            'action': '以同一入参分别触发改动前与改动后版本，命中 `%s` 所在分支' % basis[:80],
            'expected': '返回值、异常与数据库副作用只在预期分支变化，其余分支与改动前一致',
            'basis': basis[:200],
            'source': 'local',
        }
        if _put_scene(imp, item, limit=1):
            n += 1
    if n:
        st['local_scenes'] += n
        st['scenes'] += n
        st['errors'].append('AI 不可用，%d 个目标使用本地推断场景（未经模型复核）' % n)
    return n


def _sync_suggestions(targets):
    """兼容旧页面/报告：把结构化场景拼成一行文本放进 suggestions。"""
    for imp in targets:
        lines = []
        for s in imp.get('scenes') or []:
            text = '【回归场景】前置：%s；操作：%s；预期：%s' % (
                s.get('precondition'), s.get('action'), s.get('expected'))
            if s.get('basis'):
                text += '（依据：%s）' % s['basis']
            if s.get('source') == 'local':
                text += '（本地推断，未经 AI 复核）'
            lines.append(text[:400])
        imp['suggestions'] = lines


def _add_scenes(result, db, uid, st, runner, ai_schema):
    """B：生成结构化业务回归场景。

    ① 逻辑层 tab：给每个逻辑层改动单元单独生成场景（不含接口上下文）；
    ② 回归建议（API tab）：给每个入口接口**独立**生成场景 —— 把接口自身的
       controller 方法体（controller_body）与被改代码一起喂给模型，让不同接口
       即使调用同一函数也写出不同的前置/预期（解决 #15 同类问题）；
    ③ AI 完全不可用时，本地从 hints 生成简化场景兜底并明示。
    模板化的 200 / 鉴权 / 边界项已由 analyzer 归入 generic_checks，不进这里。
    """
    impacts = result.get('impacts') or []
    apis = [i for i in impacts if i.get('kind') == 'api'
            and i.get('ai_verdict') != 'irrelevant'][:MAX_SCENE_APIS]
    apis.sort(key=lambda i: (0 if i.get('ai_verdict') == 'relevant' else 1,
                             0 if i.get('level') == 'must' else 1))
    logics = [i for i in impacts if i.get('kind') == 'logic'][:MAX_SCENE_LOGICS]
    st['scene_apis'] = len(apis)
    st['scene_logics'] = len(logics)
    if not apis and not logics:
        return

    if logics:
        _gen_scenes(logics, result, db, uid, st, runner, ai_schema)
    _gen_api_scenes(apis, logics, result, db, uid, st, runner, ai_schema)
    if st['errors'] and not any(i.get('scenes') for i in apis + logics):
        _local_fallback(apis + logics, st)
    dropped = st.get('dropped') or []
    st['paths_scrubbed'] = _scrub_scene_paths(apis + logics, dropped)
    _sync_suggestions(apis + logics)


def review(result, db, uid, enabled):
    """入口：就地修订 result 并挂上 ai_review 状态，返回 result。

    任何异常都被吞掉并落到 status，sync / create_change / reanalyze 不会因 AI 失败而 500。
    """
    st = {
        'enabled': bool(enabled),
        'status': 'off',
        'candidates': 0, 'reviewed': 0,
        'relevant': 0, 'irrelevant': 0, 'unknown': 0,
        'dropped': [], 'dropped_count': 0,
        'scene_apis': 0, 'scene_logics': 0, 'scenes': 0,
        'projected': 0, 'projected_units': 0, 'local_scenes': 0,
        'entry_apis_cleaned': 0, 'paths_scrubbed': 0,
        'action_targets': 0, 'action_refined': 0, 'action_kept': 0,
        'action_errors': [],
        'batches': 0, 'models': [], 'errors': [],
    }
    if not enabled:
        result['ai_review'] = st
        return result
    try:
        from src.ai import runner
        from src.ai import schema as ai_schema
        _review_impacts(result, db, uid, st, runner, ai_schema)
        _drop_irrelevant(result, st)   # 剔除后再重算，否则 counts/risk 仍算进误连项
        st['entry_apis_cleaned'] = _clean_entry_apis(result, st['dropped'])
        recount(result)
        _add_scenes(result, db, uid, st, runner, ai_schema)
        if not st['batches'] and not st['errors']:
            st['status'] = 'ok'          # 本次没有近似关联 / 必须回归项，无需调模型
        elif not st['batches']:
            st['status'] = 'failed'
        else:
            st['status'] = 'partial' if st['errors'] else 'ok'
    except Exception as e:  # noqa: BLE001
        logger.exception('codewatch AI 复核层异常')
        st['errors'].append('复核层异常：%s' % str(e)[:160])
        st['status'] = 'failed'
    result['ai_review'] = st
    return result
