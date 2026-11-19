# -*- coding: utf-8 -*-
"""代码变更监听：给 cw_repos 增加「AI 复核」开关。

幂等：可重复执行。
  python add_codewatch_ai_review.py

背景：codewatch 的影响判定原为纯静态规则，调用链按函数名近似匹配，
通用方法名（如 getDetail）会误连大量接口。开启后由
src/codewatch/review.py 做两件事：
  A 对 caller/table/model 这类近似关联做字段级复核与重分级；
  B 在模板化回归建议之外补业务语义场景。
AI 只产字段级判定，报告与落库仍由本地确定性拼装；判定失败标 unknown
并保留原级别，绝不降级成「不受影响」。

默认 0（关闭）：存量仓库不会突然开始消耗模型额度，需在「仓库配置」里手动开启。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from src.comment import MySqlconection, yaml_data  # noqa: E402

CONFIG_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), 'src', 'config', 'config.yml'
)

ADD_COLUMN = (
    "ALTER TABLE cw_repos ADD COLUMN ai_review_enabled TINYINT NOT NULL "
    "DEFAULT 0 COMMENT 'AI复核开关(1开启A关联判定+B场景补充/0关闭，默认关闭)'"
)


def main():
    data = yaml_data.BaseYamlData(CONFIG_PATH).read_yaml()
    db = MySqlconection.DatabaseHandler(
        data['mysql']['host'], data['mysql']['user'],
        data['mysql']['password'], data['mysql']['database'],
    )
    db.connect()
    try:
        row = db.execute_single_query(
            'SELECT COUNT(*) n FROM information_schema.COLUMNS '
            'WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s AND COLUMN_NAME=%s',
            ('cw_repos', 'ai_review_enabled'))
        if row and row['n']:
            print('OK: cw_repos.ai_review_enabled 已存在，跳过')
        else:
            db.execute_update(ADD_COLUMN)
            print('OK: 已新增 cw_repos.ai_review_enabled')

        rows = db.execute_query(
            'SELECT id, name, ai_review_enabled FROM cw_repos WHERE is_del=0 ORDER BY id')
        for r in rows:
            print('  repo id=%s name=%s ai_review_enabled=%s' % (
                r['id'], r['name'], r['ai_review_enabled']))
        print('AI 复核开关字段迁移完成')
    finally:
        db.close()


if __name__ == '__main__':
    main()
