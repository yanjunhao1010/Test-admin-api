# -*- coding: utf-8 -*-
"""AI工作台-「PRD格式整理」菜单权限节点落库（幂等）。

一次运行：
- permissions 插入 menu:ai:prdformat 菜单节点（父 menu:ai，type=1），按 code 判重；
- role_permissions 给全部角色授权（按 (role_id, permission_id) 判重）。

⚠️ name 必须与前端路由 meta.title 完全一致：「PRD格式整理」，否则侧栏不改。
code 必须与前端 meta.permissions 完全一致：「menu:ai:prdformat」。

运行：在项目根目录执行
    py -3.13 add_prd_format_perm.py
依赖：src/config/config.yml 中的 mysql 配置 + pymysql + pyyaml
"""
import pymysql
import yaml

CONFIG_PATH = 'src/config/config.yml'

PARENT_CODE = 'menu:ai'
CODE = 'menu:ai:prdformat'
NAME = 'PRD格式整理'
PATH = '/aiwork/prd-format'
SORT = 16


def main():
    cfg = yaml.safe_load(open(CONFIG_PATH, encoding='utf-8'))['mysql']
    conn = pymysql.connect(
        host=cfg['host'], user=cfg['user'], password=cfg['password'],
        database=cfg['database'], charset='utf8mb4',
        cursorclass=pymysql.cursors.DictCursor,
    )
    cur = conn.cursor()
    try:
        # 父节点 menu:ai（应已存在，AI工作台顶级菜单）
        cur.execute("SELECT id FROM permissions WHERE code = %s", (PARENT_CODE,))
        row = cur.fetchone()
        if not row:
            print('%s 不存在，请先初始化 RBAC / AI工作台权限' % PARENT_CODE)
            return
        parent_id = row['id']

        # 菜单节点
        cur.execute('SELECT id FROM permissions WHERE code = %s', (CODE,))
        existed = cur.fetchone()
        if existed:
            perm_id = existed['id']
            # 已存在则顺带校正 name/path（保证与前端 meta.title 一致）
            cur.execute(
                'UPDATE permissions SET name = %s, path = %s, parent_id = %s WHERE id = %s',
                (NAME, PATH, parent_id, perm_id),
            )
            print('%s 已存在 id=%s，已校正 name/path' % (CODE, perm_id))
        else:
            # 注意：permissions 表只接受 parent_id,name,code,type,path,icon,sort，
            # 不要多传 component/remark 等列（见 add_ai_workbench_tables.py 注释）
            cur.execute(
                'INSERT INTO permissions (parent_id, code, type, name, path, icon, sort) '
                'VALUES (%s, %s, %s, %s, %s, %s, %s)',
                (parent_id, CODE, 1, NAME, PATH, '', SORT),
            )
            perm_id = cur.lastrowid
            print('%s 已插入 id=%s' % (CODE, perm_id))

        # 全部角色授权（幂等）
        cur.execute('SELECT id FROM roles')
        role_ids = [r['id'] for r in cur.fetchall()]
        granted = 0
        for rid in role_ids:
            cur.execute(
                'SELECT id FROM role_permissions WHERE role_id = %s AND permission_id = %s',
                (rid, perm_id),
            )
            if cur.fetchone():
                continue
            cur.execute(
                'INSERT INTO role_permissions (role_id, permission_id) VALUES (%s, %s)',
                (rid, perm_id),
            )
            granted += 1
        print('role_permissions 新增授权 %d 条（角色 %d 个）' % (granted, len(role_ids)))
        conn.commit()
    finally:
        conn.close()
    print('OK - 请让用户硬刷 8091 前端页面')


if __name__ == '__main__':
    main()
