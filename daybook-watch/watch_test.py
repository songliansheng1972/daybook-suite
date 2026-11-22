#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: MIT
"""值守端端到端自检（v2）
- 收一条写一条、回执含 fsync/条号/行号/哈希/卷指纹
- 幂等、附件、发票、并发、杀进程重启、半行
用法：python3 daybook-watch/watch_test.py
"""
import importlib.util
import json
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from argparse import Namespace

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import watch_client as wc  # noqa: E402
from watch_proto import WatchError, sha256_hex  # noqa: E402

WATCHD = os.path.join(HERE, 'watchd.py')
FAIL = []


def check(name, cond, detail=''):
    print('%s %s%s' % ('PASS' if cond else 'FAIL', name, (' ｜ ' + str(detail)) if detail else ''))
    if not cond:
        FAIL.append(name)


def make_env():
    tmp = tempfile.mkdtemp(prefix='watchd-')
    led = os.path.join(tmp, 'ledger')
    os.makedirs(led)
    with open(os.path.join(tmp, 'token'), 'w', encoding='utf-8') as f:
        f.write('test-token\n')
    os.chmod(os.path.join(tmp, 'token'), 0o600)
    gate = os.path.join(tmp, 'fake_gate.py')
    with open(gate, 'w', encoding='utf-8') as f:
        f.write(
            'import contextlib, io, json, os\n'
            '@contextlib.contextmanager\n'
            'def permit(path, intent=None):\n'
            '    with open(os.path.join(os.path.dirname(__file__), "gate.called"), "a") as g:\n'
            '        g.write("%s\\n" % intent)\n'
            '    yield\n'
            'def write_state(path, note="", state_path=None):\n'
            '    io.open(state_path, "w", encoding="utf-8").write(\n'
            '        json.dumps({"path": os.path.realpath(path), "note": note},\n'
            '                   ensure_ascii=False))\n')
    cfg = {
        'socket': os.path.join(tmp, 'watchd.sock'),
        'token_file': os.path.join(tmp, 'token'),
        'lock_file': os.path.join(tmp, 'extra.lock'),
        'gate_module': gate,
        'gate_state': os.path.join(tmp, 'gate_state.json'),
        'journal': os.path.join(led, '.值守端.幂等账.jsonl'),
        'repair_journal': os.path.join(led, '.值守端.修复账.jsonl'),
        'max_body': 4096,
        'volumes': {
            'yj': {'path': os.path.join(led, 'yj.txt'), 'numbered': True},
            'demo': {'path': os.path.join(led, 'demo.txt'), 'numbered': False},
        },
    }
    cfg_path = os.path.join(tmp, 'watchd.json')
    with open(cfg_path, 'w', encoding='utf-8') as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    ns = Namespace(socket=cfg['socket'], token_file=cfg['token_file'], token=None,
                   host=None, port=0)
    os.environ['DAYBOOK_WATCH_IDEM_FILE'] = os.path.join(tmp, 'idem')  # 幂等占位按测试隔离
    return tmp, cfg, cfg_path, ns


def start_daemon(tmp, cfg_path):
    log = open(os.path.join(tmp, 'daemon.log'), 'ab')
    p = subprocess.Popen([sys.executable, WATCHD, '--config', cfg_path],
                         stdout=log, stderr=log)
    deadline = time.time() + 15
    while time.time() < deadline:
        if p.poll() is not None:
            break
        try:
            wc.request(Namespace(socket=json.load(open(cfg_path))['socket'],
                                 token_file=json.load(open(cfg_path))['token_file'],
                                 token=None, host=None, port=0), {'op': 'ping'}, 1)
            return p, log
        except WatchError:
            time.sleep(0.1)
    p.kill()
    raise RuntimeError('值守端未就绪：\n%s'
                       % open(os.path.join(tmp, 'daemon.log'), encoding='utf-8', errors='replace').read())


def append(ns, vol, kind, title, author, body, **kw):
    req = {'op': 'append', 'idem': kw.pop('idem', None) or os.urandom(16).hex(),
           'volume': vol, 'kind': kind, 'title': title, 'author': author,
           'body': body, 'body_sha256': sha256_hex(body)}
    for k, v in kw.items():
        if v is not None:
            req[k] = v
    return wc.request(ns, req)


def head_line(path, marker):
    with open(path, encoding='utf-8') as f:
        for i, line in enumerate(f, 1):
            if line.startswith(marker):
                return i
    return None


def _seed_journal(tmp, cfg, cfg_path, ns, n):
    p, log = start_daemon(tmp, cfg_path)
    for i in range(n):
        append(ns, 'yj', '报', '种子%d' % i, '皮特', 'seed-%d' % i)
    hp = os.path.join(os.path.dirname(cfg['volumes']['yj']['path']),
                      '.%s.卷首头.jsonl' % os.path.basename(cfg['volumes']['yj']['path']))
    for _ in range(100):
        if os.path.exists(hp) and 'idem_count' in open(hp, encoding='utf-8').read():
            break
        time.sleep(0.05)
    p.send_signal(signal.SIGTERM)
    p.wait(10)
    log.close()
    return cfg['journal']


def _boot_expect_fail(cfg_path):
    r = subprocess.run([sys.executable, WATCHD, '--config', cfg_path],
                       capture_output=True, text=True, timeout=15)
    return r.returncode, (r.stdout + r.stderr)


def test_journal_corruption():
    """三种坏法：清空/中段坏行/尾行截断。前二拒启，尾行放行并跳过。"""
    # ① 清空
    tmp, cfg, cfg_path, ns = make_env()
    try:
        j = _seed_journal(tmp, cfg, cfg_path, ns, 1)
        open(j, 'w').close()
        rc, out = _boot_expect_fail(cfg_path)
        check('坏法①清空幂等账 ⇒ 拒启', rc == 2 and 'E_JOURNAL_CORRUPT' in out,
              (rc, out.strip()[-160:]))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # ② 中段坏行
    tmp, cfg, cfg_path, ns = make_env()
    try:
        j = _seed_journal(tmp, cfg, cfg_path, ns, 3)
        raw = open(j, 'rb').read().split(b'\n')
        raw[1] = b'{not-json}'
        open(j, 'wb').write(b'\n'.join(raw))
        rc, out = _boot_expect_fail(cfg_path)
        check('坏法②中段坏行 ⇒ 拒启且报行号',
              rc == 2 and 'E_JOURNAL_CORRUPT' in out and '第 2 行' in out,
              (rc, out.strip()[-200:]))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # ③ 尾行截断（留残片，非清空）
    tmp, cfg, cfg_path, ns = make_env()
    p = None
    try:
        j = _seed_journal(tmp, cfg, cfg_path, ns, 2)
        size0 = os.path.getsize(j)
        vol = cfg['volumes']['yj']['path']
        end1 = open(vol, 'rb').read().find(b'---\n') + 4
        with open(vol, 'r+b') as f:          # 模拟末条未落卷：卷只到第一条的终止行
            f.truncate(end1)
        raw = open(j, 'rb').read()          # 先读进内存，再截断写回（顺序反了会读到空文件）
        open(j, 'wb').write(raw[:-40])
        p, log = start_daemon(tmp, cfg_path)
        size1 = os.path.getsize(j)          # 启动时已截回：必须在续写前量
        check('坏法③尾行截断 ⇒ 正常启动', True)
        check('坏法③账确实变短', size1 < size0, (size0, size1))
        logtxt = open(os.path.join(tmp, 'daemon.log'), encoding='utf-8',
                      errors='replace').read()
        check('坏法③启动时明确告警并截回', '尾记录丢失' in logtxt or '尾行' in logtxt,
              logtxt[-200:])
        check('坏法③截回后仍可续写', append(ns, 'yj', '报', '截后', '皮特', 'after-cut')['ok'])
        check('坏法③账尾恢复为完整行', open(j, 'rb').read().endswith(b'\n'))
    finally:
        if p is not None:
            p.send_signal(signal.SIGTERM)
            p.wait(10)
        shutil.rmtree(tmp, ignore_errors=True)


def test_refuse_start_zero_touch():
    """真拒启时登记文件/卷/主账/卷首/终态账/锚点一律零改动，且不新建登记文件。"""
    tmp, cfg, cfg_path, ns = make_env()
    try:
        j = _seed_journal(tmp, cfg, cfg_path, ns, 2)
        vol = cfg['volumes']['yj']['path']
        led = os.path.dirname(vol)
        hp = os.path.join(led, '.%s.卷首头.jsonl' % os.path.basename(vol))
        raw = open(j, 'rb').read().split(b'\n')
        raw[1] = b'{not-json}'
        open(j, 'wb').write(b'\n'.join(raw))
        vbefore = open(vol, 'rb').read()
        before = _snap_dir(led)
        rc, out = _boot_expect_fail(cfg_path)
        after = _snap_dir(led)
        hb = os.path.basename(hp)
        brow = next((r for r in before if r[0] == hb), None)
        arow = next((r for r in after if r[0] == hb), None)
        check('真拒启（E_JOURNAL_CORRUPT）⇒ 登记文件不改写、mtime 不变',
              rc == 2 and 'E_JOURNAL_CORRUPT' in out
              and brow is not None and brow == arow
              and open(vol, 'rb').read() == vbefore,
              (rc, brow, arow, out.strip()[-160:]))
        check('真拒启 ⇒ 卷/主账/卷首/终态账/锚点全不动、无新增文件',
              before == after,
              ([r[0] for r in after if r not in before],
               [r[0] for r in before if r not in after]))
        os.remove(hp)
        before2 = _snap_dir(led)
        rc2, out2 = _boot_expect_fail(cfg_path)
        after2 = _snap_dir(led)
        check('真拒启 ⇒ 登记文件不新建',
              rc2 == 2 and 'E_JOURNAL_CORRUPT' in out2
              and not os.path.exists(hp) and before2 == after2,
              (rc2, os.path.exists(hp),
               [r[0] for r in after2 if r not in before2]))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_root_swap():
    """根被 mv 走 + 原地新建同名目录：追加必须失败，且旧 inode 一字节未变。
    Root renamed away + a new same-named dir: the append must fail and the old inode must be
    byte-for-byte unchanged (no "receipt says failed but bytes landed")."""
    tmp, cfg, cfg_path, ns = make_env()
    led = os.path.dirname(cfg['volumes']['yj']['path'])
    p = None
    try:
        p, log = start_daemon(tmp, cfg_path)
        append(ns, 'yj', '报', '根替换前', '皮特', 'before-swap')
        time.sleep(0.2)
        jsize0 = os.path.getsize(cfg['journal'])
        old = os.path.join(tmp, 'ledger-old')
        os.rename(led, old)
        os.makedirs(led)                    # 新 inode；socket/token/lock 都在 tmp，不受影响
        old_bytes = open(os.path.join(old, 'yj.txt'), 'rb').read()
        jold = os.path.join(old, os.path.basename(cfg['journal']))
        code = ''
        try:
            append(ns, 'yj', '报', '根替换后', '皮特', 'after-swap')
        except WatchError as exc:
            code = exc.code
        new_bytes = (os.path.getsize(os.path.join(led, 'yj.txt'))
                     if os.path.exists(os.path.join(led, 'yj.txt')) else -1)
        old_same = open(os.path.join(old, 'yj.txt'), 'rb').read() == old_bytes
        print('READ ROOTSWAP code=%s old_inode_same=%s new_root_bytes=%s journal_delta=%d'
              % (code or 'OK', old_same, new_bytes,
                 os.path.getsize(jold) - jsize0))
        check('根替换后追加被拒且码为 E_ROOT_REPLACED', code == 'E_ROOT_REPLACED', code)
        check('旧 inode 一字节未变', old_same)
        check('新根未落字节', new_bytes in (-1, 0), new_bytes)
        check('失败不记意图（幂等账不增）', os.path.getsize(jold) == jsize0)
        check('根替换后值守端仍存活', wc.request(ns, {'op': 'ping'})['ok'])
    finally:
        if p is not None:
            p.send_signal(signal.SIGTERM)
            p.wait(10)
            log.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_append_raw():
    """raw 透传：整条字节原样落卷；回执不报条号；idem 按整条字节去重/冲突。"""
    tmp, cfg, cfg_path, ns = make_env()
    p = None
    try:
        p, log = start_daemon(tmp, cfg_path)
        vol = cfg['volumes']['demo']['path']
        entry = '[2026-11-22 10:00] [报] [raw] [皮特] raw-body\n\n'
        h = sha256_hex(entry)
        r = wc.request(ns, {'op': 'append_raw', 'idem': h, 'volume': 'demo',
                            'entry': entry, 'body_sha256': h})
        check('raw 回执不报条号', 'no' not in r and 'line' not in r and 'cite' not in r, r)
        check('raw 回执 offset/length/entry_sha256',
              r.get('offset') == 0 and r.get('length') == len(entry.encode('utf-8'))
              and r.get('entry_sha256') == h, r)
        check('raw 字节原样落卷', open(vol, 'rb').read() == entry.encode('utf-8'))
        size0 = os.path.getsize(vol)
        r2 = wc.request(ns, {'op': 'append_raw', 'idem': h, 'volume': 'demo',
                             'entry': entry, 'body_sha256': h})
        check('raw 同 idem 同字节 ⇒ dup 且零写',
              r2.get('dup') is True and os.path.getsize(vol) == size0, r2)
        other = '[2026-11-22 10:01] [报] [raw] [皮特] other\n\n'
        try:
            wc.request(ns, {'op': 'append_raw', 'idem': h, 'volume': 'demo',
                            'entry': other, 'body_sha256': sha256_hex(other)})
            code = 'OK'
        except WatchError as exc:
            code = exc.code
        check('raw 同 idem 不同字节 ⇒ E_IDEM_CONFLICT 且零写',
              code == 'E_IDEM_CONFLICT' and os.path.getsize(vol) == size0, code)
    finally:
        if p is not None:
            p.send_signal(signal.SIGTERM)
            p.wait(10)
        log.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_append_raw_no_pad():
    """补换行归调用方：值守端不补；entry 不以换行结尾直接 E_BAD_FRAME 零写。"""
    tmp, cfg, cfg_path, ns = make_env()
    p = None
    try:
        vol = cfg['volumes']['demo']['path']
        residue = b'RESIDUE-NO-NEWLINE'
        with open(vol, 'wb') as f:
            f.write(residue)
        p, log = start_daemon(tmp, cfg_path)
        before = open(vol, 'rb').read()
        jbefore = os.path.getsize(cfg['journal']) if os.path.exists(cfg['journal']) else 0
        bad = '[2026-11-22 10:01] [报] [raw] [皮特] no-leading-newline\n\n'
        msg = ''
        try:
            wc.request(ns, {'op': 'append_raw', 'idem': sha256_hex(bad), 'volume': 'demo',
                            'entry': bad, 'body_sha256': sha256_hex(bad)})
            code = 'OK'
        except WatchError as exc:
            code = exc.code
            msg = exc.message
        jafter = os.path.getsize(cfg['journal']) if os.path.exists(cfg['journal']) else 0
        check('raw 卷尾无换行 + 未补 ⇒ E_BAD_FRAME、零写、无 journal',
              code == 'E_BAD_FRAME' and '卷尾无换行' in msg
              and open(vol, 'rb').read() == before and jafter == jbefore,
              (code, msg, jafter - jbefore))
        entry = '\n[2026-11-22 10:02] [报] [raw] [皮特] no-double-pad\n\n'
        h = sha256_hex(entry)
        r = wc.request(ns, {'op': 'append_raw', 'idem': h, 'volume': 'demo',
                            'entry': entry, 'body_sha256': h})
        got = open(vol, 'rb').read()
        check('raw 值守端不补换行（卷尾残渣只由调用方补一个）',
              got == residue + entry.encode('utf-8')
              and got != residue + b'\n' + entry.encode('utf-8'), got)
        check('raw 残渣场景 offset/length 对得上',
              r.get('offset') == len(residue)
              and r.get('length') == len(entry.encode('utf-8')), r)
        before2 = open(vol, 'rb').read()
        bad2 = '[2026-11-22 10:03] [报] [raw] [皮特] no-tail-newline'
        try:
            wc.request(ns, {'op': 'append_raw', 'idem': sha256_hex(bad2), 'volume': 'demo',
                            'entry': bad2, 'body_sha256': sha256_hex(bad2)})
            code2 = 'OK'
        except WatchError as exc:
            code2 = exc.code
        check('raw 不以换行结尾 ⇒ E_BAD_FRAME 且零写',
              code2 == 'E_BAD_FRAME' and open(vol, 'rb').read() == before2, code2)
    finally:
        if p is not None:
            p.send_signal(signal.SIGTERM)
            p.wait(10)
        log.close()
        shutil.rmtree(tmp, ignore_errors=True)


def _real_gate():
    path = os.path.abspath(os.path.join(HERE, '..', '..', '工具', '起居注闸.py'))
    if not os.path.exists(path):
        return None, path
    import importlib.util
    spec = importlib.util.spec_from_file_location('qj_real_gate', path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod, path


def test_gate_state_444():
    """真闸 444 连续写：账态/卷同长同 sha；账态失败回滚后立即 verify PASS。"""
    gate, gate_path = _real_gate()
    if gate is None:
        return check('真闸账态测试', False, '未找到 %s' % gate_path)
    tmp, cfg, cfg_path, ns = make_env()
    p = None
    try:
        cfg['gate_module'] = gate_path
        cfg['gate_state'] = os.path.join(tmp, 'gate_state.json')
        with open(cfg_path, 'w', encoding='utf-8') as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        p, log = start_daemon(tmp, cfg_path)
        vol = cfg['volumes']['yj']['path']
        last = None
        for i in range(3):
            last = append(ns, 'yj', '报', '第%d条' % (i + 1), '皮特', 'body-%d' % i)
            st = gate.read_state(cfg['gate_state'])
            mode = gate.mode_of(vol)
            sha = gate.sha256(vol)
            sz = os.path.getsize(vol)
            check('真闸第%d条 444/账态同长同 sha' % (i + 1),
                  mode == 0o444 and st and st.get('size') == sz
                  and st.get('sha256') == sha and st.get('mode') in (0o444, '0o444'), st)
            check('真闸第%d条 verify PASS' % (i + 1),
                  gate.verify(vol, state=st)[0] is True, gate.verify(vol, state=st))
            check('真闸第%d条 无哨兵' % (i + 1),
                  gate.sentinel_issue(vol) is None, gate.sentinel_issue(vol))
        st_before = gate.read_state(cfg['gate_state'])
        size_before = os.path.getsize(vol)
        os.chmod(tmp, 0o500)
        code = msg = ''
        try:
            append(ns, 'yj', '报', '账态失败条', '皮特', 'state-fail')
            code = 'OK'
        except WatchError as exc:
            code, msg = exc.code, exc.message
        os.chmod(tmp, 0o700)
        st_after = gate.read_state(cfg['gate_state'])
        check('账态写失败 ⇒ E_GATE_STATE（未落条、账态未变）',
              code == 'E_GATE_STATE' and '未落条' in msg
              and os.path.getsize(vol) == size_before
              and st_after == st_before, (code, msg, os.path.getsize(vol)))
        check('账态失败回滚后立即 verify PASS',
              gate.mode_of(vol) == 0o444
              and gate.verify(vol, state=st_after)[0] is True,
              gate.verify(vol, state=st_after))

        last = append(ns, 'yj', '报', '第四条', '皮特', 'body-3')
        st4 = gate.read_state(cfg['gate_state'])
        digest = last['vol_digest']
        r1 = wc.request(ns, {'op': 'repair_state', 'volume': 'yj',
                             'idem': last['idem'], 'vol_digest': digest})
        r2 = wc.request(ns, {'op': 'repair_state', 'volume': 'yj',
                             'idem': last['idem'], 'vol_digest': digest})
        check('repair_state 幂等且封回 444',
              r1.get('repaired') is True and r2.get('repaired') is True
              and gate.mode_of(vol) == 0o444
              and gate.read_state(cfg['gate_state'])['sha256'] == st4['sha256'],
              (r1, r2))
        before = gate.sha256(vol)
        try:
            wc.request(ns, {'op': 'repair_state', 'volume': 'yj',
                            'idem': last['idem'], 'vol_digest': 'sha256:deadbeef'})
            stale = 'OK'
        except WatchError as exc:
            stale = exc.code
        check('repair_state vol_digest 不符 ⇒ E_STALE 且不动卷/账态',
              stale == 'E_STALE' and gate.sha256(vol) == before
              and gate.read_state(cfg['gate_state'])['sha256'] == st4['sha256'],
              stale)
        wrapper = (
            'import sys, importlib.util\n'
            'spec = importlib.util.spec_from_file_location("qj_cli", %r)\n'
            'g = importlib.util.module_from_spec(spec); spec.loader.exec_module(g)\n'
            'g.STATE = %r\n'
            'sys.argv = ["qj", "--log", %r, "--verify"]\n'
            'raise SystemExit(g.main())\n' % (gate_path, cfg['gate_state'], vol))
        cp = subprocess.run([sys.executable, '-c', wrapper], capture_output=True,
                            text=True, timeout=60)
        out = (cp.stdout or '') + (cp.stderr or '')
        check('真闸 --verify rc=0 且原话为账态一致',
              cp.returncode == 0 and '✔' in out and '账态' in out, out.strip())
    finally:
        if p is not None:
            p.send_signal(signal.SIGTERM)
            p.wait(10)
        log.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_gate_seal_failure_repair():
    """封闸失败：条目保留、账态已写、回 E_GATE_STATE；repair_state 收尾后 verify PASS。"""
    gate, gate_path = _real_gate()
    if gate is None:
        return check('真闸封闸失败重放', False, '未找到 %s' % gate_path)
    tmp, cfg, cfg_path, ns = make_env()
    p = None
    try:
        wrapper = os.path.join(tmp, 'seal_fail_gate.py')
        with open(wrapper, 'w', encoding='utf-8') as f:
            f.write(
                'import contextlib, importlib.util, os\n'
                'spec = importlib.util.spec_from_file_location("qj_seal", %r)\n'
                'g = importlib.util.module_from_spec(spec); spec.loader.exec_module(g)\n'
                'SEALED_MODE = g.SEALED_MODE; OPEN_MODE = g.OPEN_MODE\n'
                'write_state = g.write_state; read_state = g.read_state; verify = g.verify\n'
                'sentinel_issue = g.sentinel_issue; read_sentinel = g.read_sentinel\n'
                'archive_sentinel = g.archive_sentinel; clear_sentinel = g.clear_sentinel\n'
                'sha256 = g.sha256; mode_of = g.mode_of\n'
                '@contextlib.contextmanager\n'
                'def permit(path, intent=None):\n'
                '    with g.permit(path, intent=intent):\n'
                '        yield\n'
                '    os.chmod(path, 0o644)\n'
                '    raise RuntimeError("seal-fail-injected")\n' % gate_path)
        cfg['gate_module'] = wrapper
        cfg['gate_state'] = os.path.join(tmp, 'gate_state.json')
        with open(cfg_path, 'w', encoding='utf-8') as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        p, log = start_daemon(tmp, cfg_path)
        vol = cfg['volumes']['yj']['path']
        before = open(vol, 'rb').read()
        code = msg = ''
        detail = {}
        try:
            append(ns, 'yj', '报', '封闸失败条', '皮特', 'seal-fail')
            code = 'OK'
        except WatchError as exc:
            code, msg, detail = exc.code, exc.message, exc.detail
        after = open(vol, 'rb').read()
        check('封闸失败 ⇒ E_GATE_STATE(committed=true) 且条目保留',
              code == 'E_GATE_STATE' and detail.get('committed') is True
              and len(after) > len(before) and detail.get('offset') == len(before)
              and detail.get('length') == len(after) - len(before)
              and detail.get('idem') and detail.get('vol_digest'), detail)
        r = wc.request(ns, {'op': 'repair_state', 'volume': 'yj',
                            'idem': detail['idem'],
                            'vol_digest': detail['vol_digest']})
        check('repair_state 收尾封闸后 verify PASS',
              r.get('repaired') is True and gate.mode_of(vol) == 0o444
              and gate.verify(vol, state=gate.read_state(cfg['gate_state']))[0] is True
              and open(vol, 'rb').read() == after, r)
    finally:
        if p is not None:
            p.send_signal(signal.SIGTERM)
            p.wait(10)
        log.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_repair_stale_external_change():
    """外部改卷后再拿旧回执 repair：必须 E_STALE，不能把外部改动洗白。"""
    gate, gate_path = _real_gate()
    if gate is None:
        return check('repair_state 抗洗白', False, '未找到 %s' % gate_path)
    tmp, cfg, cfg_path, ns = make_env()
    p = None
    try:
        cfg['gate_module'] = gate_path
        cfg['gate_state'] = os.path.join(tmp, 'gate_state.json')
        with open(cfg_path, 'w', encoding='utf-8') as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        p, log = start_daemon(tmp, cfg_path)
        vol = cfg['volumes']['yj']['path']
        r = append(ns, 'yj', '报', '原条', '皮特', 'original')
        rp = wc.request(ns, {'op': 'repair_state', 'volume': 'yj',
                             'idem': r['idem'], 'vol_digest': r['vol_digest']})
        check('正常回执链值 ⇒ repaired=True',
              rp.get('repaired') is True and gate.mode_of(vol) == 0o444,
              rp)
        st_before = gate.read_state(cfg['gate_state'])
        os.chmod(vol, 0o644)
        with open(vol, 'ab') as f:
            f.write(b'EXTERNAL-APPEND\n')
        os.chmod(vol, 0o444)
        code = msg = ''
        try:
            wc.request(ns, {'op': 'repair_state', 'volume': 'yj',
                            'idem': r['idem'], 'vol_digest': r['vol_digest']})
            code = 'OK'
        except WatchError as exc:
            code, msg = exc.code, exc.message
        st_after = gate.read_state(cfg['gate_state'])
        ok, why = gate.verify(vol, state=st_after)
        check('外部改卷 + 旧回执链值 ⇒ E_STALE，账态不动',
              code == 'E_STALE' and '链指纹' in msg
              and st_after == st_before, (code, msg, st_after))
        check('洗白构造后 verify 仍红',
              ok is False, (ok, why))

        current_sha = 'sha256:' + gate.sha256(vol)
        code2 = ''
        try:
            wc.request(ns, {'op': 'repair_state', 'volume': 'yj',
                            'idem': r['idem'], 'vol_digest': current_sha})
            code2 = 'OK'
        except WatchError as exc:
            code2 = exc.code
        check('外部改卷 + 当前文件 sha ⇒ 仍 E_STALE，账态不动',
              code2 == 'E_STALE'
              and gate.read_state(cfg['gate_state']) == st_after, code2)
    finally:
        if p is not None:
            p.send_signal(signal.SIGTERM)
            p.wait(10)
        log.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_repair_old_prefix():
    """老卷前 300 B 是接入前内容：journal 从 300 开始也能核；改前缀则 E_STALE。"""
    gate, gate_path = _real_gate()
    if gate is None:
        return check('老卷前缀', False, '未找到 %s' % gate_path)
    tmp, cfg, cfg_path, ns = make_env()
    p = None
    try:
        cfg['gate_module'] = gate_path
        cfg['gate_state'] = os.path.join(tmp, 'gate_state.json')
        with open(cfg_path, 'w', encoding='utf-8') as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        vol = cfg['volumes']['yj']['path']
        old = b'OLD-PREFIX-' * 30
        old = old[:300]
        with open(vol, 'wb') as f:
            f.write(old)
        p, log = start_daemon(tmp, cfg_path)
        r = append(ns, 'yj', '报', '老卷新条', '皮特', 'old-prefix-entry')
        rp = wc.request(ns, {'op': 'repair_state', 'volume': 'yj',
                             'idem': r['idem'], 'vol_digest': r['vol_digest']})
        st = gate.read_state(cfg['gate_state'])
        check('老卷前缀 300 B + journal 从 300 起：repair 可用',
              rp.get('repaired') is True and rp.get('offset') == 300
              and gate.mode_of(vol) == 0o444
              and gate.verify(vol, state=st)[0] is True, rp)
        os.chmod(vol, 0o644)
        with open(vol, 'r+b') as f:
            f.seek(0)
            f.write(b'X' + old[1:])
        os.chmod(vol, 0o444)
        st_before = gate.read_state(cfg['gate_state'])
        try:
            wc.request(ns, {'op': 'repair_state', 'volume': 'yj',
                            'idem': r['idem'], 'vol_digest': r['vol_digest']})
            code = 'OK'
        except WatchError as exc:
            code = exc.code
        check('老卷前缀被改：repair ⇒ E_STALE，账态不动',
              code == 'E_STALE'
              and gate.read_state(cfg['gate_state']) == st_before,
              code)
    finally:
        if p is not None:
            p.send_signal(signal.SIGTERM)
            p.wait(10)
        log.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_repair_retry_same_idem():
    """I/A 交错后同 idem 重试：链重算不能把成功重试误判成两笔。"""
    gate, gate_path = _real_gate()
    if gate is None:
        return check('同 idem 重试', False, '未找到 %s' % gate_path)
    tmp, cfg, cfg_path, ns = make_env()
    p = None
    try:
        cfg['gate_module'] = gate_path
        cfg['gate_state'] = os.path.join(tmp, 'gate_state.json')
        with open(cfg_path, 'w', encoding='utf-8') as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        p, log = start_daemon(tmp, cfg_path)
        vol = cfg['volumes']['yj']['path']
        os.chmod(tmp, 0o500)
        try:
            append(ns, 'yj', '报', '同 idem', '皮特', 'same-idem-body')
            first = 'OK'
        except WatchError as exc:
            first = exc.code
        os.chmod(tmp, 0o700)
        r = append(ns, 'yj', '报', '同 idem', '皮特', 'same-idem-body')
        rp = wc.request(ns, {'op': 'repair_state', 'volume': 'yj',
                             'idem': r['idem'], 'vol_digest': r['vol_digest']})
        ok, why = gate.verify(vol, state=gate.read_state(cfg['gate_state']))
        check('I/A + 同 idem 成功重试：repair 可用且 verify PASS',
              first == 'E_GATE_STATE' and rp.get('repaired') is True
              and ok is True, (first, rp, ok, why))
    finally:
        if p is not None:
            p.send_signal(signal.SIGTERM)
            p.wait(10)
        log.close()
        shutil.rmtree(tmp, ignore_errors=True)


def _head_block(path):
    with open(path, 'rb') as f:
        lines = f.read().split(b'\n')
    b = e = None
    for i, line in enumerate(lines):
        if b is None and b'QJ-HEAD-BEGIN' in line:
            b = i
        elif b is not None and b'QJ-HEAD-END' in line:
            e = i
            break
    if b is None or e is None:
        return None
    return b'\n'.join(lines[b:e + 1]) + b'\n'


def _mutate_head(blk):
    if b' ' in blk:
        return blk.replace(b' ', b'_', 1)
    return blk[:-2] + (b'.' if blk[-2:-1] != b'.' else b',') + blk[-1:]


def _load_shua():
    shua_path = os.path.join(os.path.dirname(os.path.dirname(HERE)),
                             '工具', '刷卷首.py')
    if not os.path.exists(shua_path):
        return None
    spec = importlib.util.spec_from_file_location('qjz_shua_t', shua_path)
    shua = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(shua)
    return shua


LEGACY_TEST_HEAD = [
    '==== QJ-HEAD-BEGIN · 卷首头派生区 · 勿手改（重刷：python3 工具/刷卷首.py）====',
    '项目：%s　起 %s',
    '最后更新：-（卷尾 #-）　｜　条目头 0（有号 0 · 无号 0）',
    '号域 #0..#0（唯一 0 · 断 0 · 重 0 组）　｜　卷身 6 行 / 0 B',
    '通读：①卷首 ②传令 --mine 〈我〉 ③决策条 ④近况 ⑤索引（…_条目索引.tsv）',
    '==== QJ-HEAD-END ====',
]


def seed_legacy_volume(cfg, name='yj', reg_len=None):
    """值守端启动前铺一卷「老格式」：6 行头（测试卷 411 B）+ 登记，模拟接入前老卷。"""
    vol = cfg['volumes'][name]['path']
    lines = [LEGACY_TEST_HEAD[0],
             LEGACY_TEST_HEAD[1] % (name, '2026-11-22')] + LEGACY_TEST_HEAD[2:]
    data = ('\n'.join(lines) + '\n').encode('utf-8')
    with open(vol, 'wb') as f:
        f.write(data)
    rec = {'v': 1, 'seq': 1, 'at': '2026-11-22T00:00:00+08:00',
           'kind': 'head_init', 'vol_size': len(data),
           'head_len': reg_len if reg_len is not None else len(data),
           'head_sha': sha256_hex(data),
           'legacy_block_sha256': None, 'prev': ''}
    reg = os.path.join(os.path.dirname(vol),
                       '.%s.卷首头.jsonl' % os.path.basename(vol))
    with open(reg, 'w', encoding='utf-8') as f:
        f.write(json.dumps(rec, ensure_ascii=False, sort_keys=True) + '\n')
    return data


def last_head_reg(vol):
    reg = os.path.join(os.path.dirname(vol),
                       '.%s.卷首头.jsonl' % os.path.basename(vol))
    last = {}
    try:
        with open(reg, encoding='utf-8') as f:
            for line in f:
                if line.strip():
                    last = json.loads(line)
    except (OSError, ValueError):
        pass
    return last


def parse_head_numbers(blk):
    """从 6 行头取：条目头/有号/无号/卷尾/号域/卷身行数/卷身字节。"""
    lines = blk.decode('utf-8').split('\n')
    m3 = re.search(r'条目头 (\d+)（有号 (\d+) · 无号 (\d+)）', lines[2])
    m3b = re.search(r'卷尾 #(-|\d+)', lines[2])
    m4 = re.search(r'号域 #(\d+)\.\.#(\d+)', lines[3])
    m4b = re.search(r'卷身 (\d+) 行 / (\d+) B', lines[3])

    def g(m, i=1):
        return int(m.group(i)) if m else None
    last = None
    if m3b and m3b.group(1) != '-':
        last = int(m3b.group(1))
    return {'total': g(m3), 'numbered': g(m3, 2), 'unnum': g(m3, 3),
            'last': last, 'min': g(m4), 'max': g(m4, 2),
            'lines': g(m4b), 'bytes': g(m4b, 2)}


def scan_volume_numbers(vol):
    """独立扫描：跳过 6 行头，按 `[#N] [时间]` 数条目/号域；卷身按 split/len 实测。"""
    data = open(vol, 'rb').read()
    body = data.decode('utf-8').split('\n')[6:]
    nos = []
    for ln in body:
        m = re.match(r'^\[#(\d+)\] \[\d{4}-\d{2}-\d{2} ', ln)
        if m:
            nos.append(int(m.group(1)))
    return {'total': len(nos), 'min': min(nos) if nos else 0,
            'max': max(nos) if nos else 0,
            'lines': len(data.split(b'\n')), 'bytes': len(data)}


def test_refresh_head():
    """刷新卷首：只支持定长 pwrite；长度变即拒；刷后 append 落点不歪。"""
    gate, gate_path = _real_gate()
    if gate is None:
        return check('refresh_head', False, '未找到 %s' % gate_path)
    tmp, cfg, cfg_path, ns = make_env()
    p = None
    try:
        cfg['gate_module'] = gate_path
        cfg['gate_state'] = os.path.join(tmp, 'gate_state.json')
        with open(cfg_path, 'w', encoding='utf-8') as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        p, log = start_daemon(tmp, cfg_path)
        vol = cfg['volumes']['yj']['path']
        append(ns, 'yj', '报', '刷首前', '皮特', 'before-refresh')
        old_head = _head_block(vol)
        old_len = len(old_head)
        new_head = _mutate_head(old_head)
        old_size = os.path.getsize(vol)
        old_sha = gate.sha256(vol)
        old_state = gate.read_state(cfg['gate_state'])
        snap_vol = open(vol, 'rb').read()
        snap_j = open(cfg['journal'], 'rb').read()
        snap_st = open(cfg['gate_state'], 'rb').read()
        snap_mode = gate.mode_of(vol)

        code = msg = ''
        try:
            wc.request(ns, {'op': 'refresh_head', 'volume': 'yj',
                            'idem': os.urandom(16).hex(),
                            'head': 'N' * 100, 'head_len': 100})
            code = 'OK'
        except WatchError as exc:
            code, msg = exc.code, exc.message
        check('登记 576 B、递 100 B ⇒ E_HEAD_LEN、卷字节零改动',
              code == 'E_HEAD_LEN' and '登记' in msg
              and open(vol, 'rb').read() == snap_vol
              and open(cfg['journal'], 'rb').read() == snap_j
              and open(cfg['gate_state'], 'rb').read() == snap_st
              and gate.mode_of(vol) == snap_mode, (code, msg))

        rid = os.urandom(16).hex()
        rp = wc.request(ns, {'op': 'refresh_head', 'volume': 'yj',
                             'idem': rid, 'head': new_head.decode('utf-8'),
                             'head_len': old_len})
        st = gate.read_state(cfg['gate_state'])
        ok, why = gate.verify(vol, state=st)
        check('正常刷首同长度 ⇒ 卷长不变、sha 变、账态更新、verify PASS',
              rp.get('refreshed') is True
              and os.path.getsize(vol) == old_size
              and gate.sha256(vol) != old_sha
              and _head_block(vol) == new_head
              and gate.mode_of(vol) == 0o444
              and st.get('size') == old_size
              and st.get('sha256') == gate.sha256(vol)
              and ok is True,
              (rp, gate.sha256(vol)[:12], st, ok, why))

        st_fail = gate.read_state(cfg['gate_state'])
        head_fail = _head_block(vol)
        next_head = _mutate_head(head_fail)
        os.chmod(tmp, 0o500)
        code2 = msg2 = ''
        try:
            wc.request(ns, {'op': 'refresh_head', 'volume': 'yj',
                            'idem': os.urandom(16).hex(),
                            'head': next_head.decode('utf-8'),
                            'head_len': old_len})
            code2 = 'OK'
        except WatchError as exc:
            code2, msg2 = exc.code, exc.message
        os.chmod(tmp, 0o700)
        ok_fail, why_fail = gate.verify(
            vol, state=gate.read_state(cfg['gate_state']))
        check('刷首账态失败 ⇒ E_GATE_STATE（卷首回滚、账态未变、verify PASS）',
              code2 == 'E_GATE_STATE' and '未变' in msg2
              and _head_block(vol) == head_fail
              and os.path.getsize(vol) == old_size
              and gate.read_state(cfg['gate_state']) == st_fail
              and ok_fail is True, (code2, msg2, ok_fail, why_fail))

        r2 = append(ns, 'yj', '报', '刷首后', '皮特', 'after-refresh')
        st2 = gate.read_state(cfg['gate_state'])
        ok2, why2 = gate.verify(vol, state=st2)
        check('刷首后 append ⇒ 正常落条、offset 未歪、verify 仍过',
              r2.get('ok') is True and r2.get('offset') == old_size
              and os.path.getsize(vol) > old_size
              and ok2 is True, (r2, ok2, why2))
    finally:
        if p is not None:
            p.send_signal(signal.SIGTERM)
            p.wait(10)
        log.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_refresh_head_legacy_pointer():
    """老 411 B 头（测试卷）：指路文案固定、长度恒 411；落 0/1/3 条逐字节相同，连刷两次不报 E_HEAD_LEN。"""
    gate, gate_path = _real_gate()
    if gate is None:
        return check('老卷指路头', False, '未找到 %s' % gate_path)
    shua = _load_shua()
    if shua is None:
        return check('老卷指路头', False, '未找到 工具/刷卷首.py')

    tmp, cfg, cfg_path, ns = make_env()
    p = None
    try:
        cfg['gate_module'] = gate_path
        cfg['gate_state'] = os.path.join(tmp, 'gate_state.json')
        with open(cfg_path, 'w', encoding='utf-8') as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        seed_legacy_volume(cfg)          # 先铺老格式 411 B 卷 + 登记，再启值守端
        p, log = start_daemon(tmp, cfg_path)
        vol = cfg['volumes']['yj']['path']

        def do_refresh():
            pl = shua.plan(vol)
            if pl.get('status') == 'error':
                raise RuntimeError(pl.get('msg'))
            if pl.get('status') != 'noop':
                wc.request(ns, {'op': 'refresh_head', 'volume': 'yj',
                                'idem': os.urandom(16).hex(),
                                'head': pl['block'],
                                'head_len': pl['old_head_len']})
            return _head_block(vol)

        h0 = do_refresh()
        old_len = len(h0)
        h1 = h0
        h3 = h0
        for i in range(1, 4):
            append(ns, 'yj', '报', '指路%d' % i, '皮特', 'ptr-%d' % i)
            h = do_refresh()
            if i == 1:
                h1 = h
            if i == 3:
                h3 = h
            st = gate.read_state(cfg['gate_state'])
            ok, why = gate.verify(vol, state=st)
            check('老卷指路头·落 %d 条后 %d B、verify PASS' % (i, old_len),
                  len(h) == old_len and ok is True, (len(h), ok, why))
        text = h3.decode('utf-8')
        p3, p4 = text.split('\n')[2:4]
        check('老卷指路头·0/1/3 条逐字节相同',
              h0 == h1 == h3, (len(h0), len(h1), len(h3)))
        check('老卷指路头·第 3/4 行无数字统计',
              not re.search(r'\d', p3) and not re.search(r'\d', p4)
              and not re.search(r'(条目头\s*\d|卷尾\s*#\d|号域\s*#\d|卷身\s*\d)', text),
              (p3, p4))

        base = h3
        variant = base.replace(b'yj', b'qj', 1)
        r1 = wc.request(ns, {'op': 'refresh_head', 'volume': 'yj',
                             'idem': os.urandom(16).hex(),
                             'head': base.decode('utf-8'), 'head_len': old_len})
        r2 = wc.request(ns, {'op': 'refresh_head', 'volume': 'yj',
                             'idem': os.urandom(16).hex(),
                             'head': variant.decode('utf-8'), 'head_len': old_len})
        ok2, why2 = gate.verify(vol, state=gate.read_state(cfg['gate_state']))
        check('老卷指路头·连刷两次（内容不同）不报 E_HEAD_LEN',
              r1.get('head_bytes') == old_len and r2.get('head_bytes') == old_len
              and len(_head_block(vol)) == old_len and ok2 is True,
              (r1, r2, ok2, why2))
    finally:
        if p is not None:
            p.send_signal(signal.SIGTERM)
            p.wait(10)
        log.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_new_head_576():
    """新卷初始化 576 B：空卷数字实测；落 1/3 条后头与独立扫描一致；连刷两次不报 E_HEAD_LEN。"""
    gate, gate_path = _real_gate()
    if gate is None:
        return check('新卷 576 头', False, '未找到 %s' % gate_path)
    shua = _load_shua()
    if shua is None:
        return check('新卷 576 头', False, '未找到 工具/刷卷首.py')
    tmp, cfg, cfg_path, ns = make_env()
    p = None
    try:
        cfg['gate_module'] = gate_path
        cfg['gate_state'] = os.path.join(tmp, 'gate_state.json')
        with open(cfg_path, 'w', encoding='utf-8') as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        p, log = start_daemon(tmp, cfg_path)
        vol = cfg['volumes']['yj']['path']

        h0 = _head_block(vol)
        n0 = parse_head_numbers(h0)
        s0 = scan_volume_numbers(vol)
        check('新卷初始头 576 B、6 行',
              h0 is not None and len(h0) == 576
              and len(h0.split(b'\n')) == 7, (len(h0) if h0 else None,))
        check('新卷空卷数字与实测一致（0 条 · #0..#0 · 卷身）',
              n0['total'] == 0 and n0['numbered'] == 0 and n0['unnum'] == 0
              and n0['min'] == 0 and n0['max'] == 0
              and n0['lines'] == s0['lines'] and n0['bytes'] == s0['bytes'],
              (n0, s0))

        def do_refresh():
            pl = shua.plan(vol)
            if pl.get('status') == 'error':
                raise RuntimeError(pl.get('msg'))
            if pl.get('status') != 'noop':
                wc.request(ns, {'op': 'refresh_head', 'volume': 'yj',
                                'idem': os.urandom(16).hex(),
                                'head': pl['block'],
                                'head_len': pl['old_head_len']})
            return _head_block(vol)

        h = do_refresh()
        ok0, why0 = gate.verify(vol, state=gate.read_state(cfg['gate_state']))
        check('新卷刷首后仍 576 B、verify PASS',
              len(h) == 576 and ok0 is True, (len(h), ok0, why0))
        for i in range(1, 4):
            append(ns, 'yj', '报', '新卷%d' % i, '皮特', 'new-%d' % i)
            h = do_refresh()
            nh = parse_head_numbers(h)
            sv = scan_volume_numbers(vol)
            ok, why = gate.verify(vol, state=gate.read_state(cfg['gate_state']))
            check('新卷落 %d 条后头与独立扫描一致' % i,
                  len(h) == 576 and ok is True
                  and nh['total'] == sv['total'] == i
                  and nh['numbered'] == i and nh['unnum'] == 0
                  and nh['min'] == sv['min'] and nh['max'] == sv['max']
                  and nh['last'] == sv['max']
                  and nh['lines'] == sv['lines'] and nh['bytes'] == sv['bytes'],
                  (nh, sv, ok, why))

        base = _head_block(vol)
        variant = _mutate_head(base)
        check('新卷连刷两次的两次卷首内容不同', variant != base, len(base))
        r1 = wc.request(ns, {'op': 'refresh_head', 'volume': 'yj',
                             'idem': os.urandom(16).hex(),
                             'head': base.decode('utf-8'), 'head_len': 576})
        r2 = wc.request(ns, {'op': 'refresh_head', 'volume': 'yj',
                             'idem': os.urandom(16).hex(),
                             'head': variant.decode('utf-8'), 'head_len': 576})
        ok2, why2 = gate.verify(vol, state=gate.read_state(cfg['gate_state']))
        reg = last_head_reg(vol)
        check('新卷连刷两次（内容不同）不报 E_HEAD_LEN、登记 576',
              r1.get('head_bytes') == 576 and r2.get('head_bytes') == 576
              and ok2 is True and reg.get('head_len') == 576,
              (r1, r2, ok2, why2, reg.get('head_len')))
    finally:
        if p is not None:
            p.send_signal(signal.SIGTERM)
            p.wait(10)
        log.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_refresh_head_reg_mismatch():
    """登记值手改成 576、实际头仍是 411 ⇒ 必须拒（E_HEAD_LEN），零写。"""
    gate, gate_path = _real_gate()
    if gate is None:
        return check('登记/实际卷首不符', False, '未找到 %s' % gate_path)
    tmp, cfg, cfg_path, ns = make_env()
    p = None
    try:
        cfg['gate_module'] = gate_path
        cfg['gate_state'] = os.path.join(tmp, 'gate_state.json')
        with open(cfg_path, 'w', encoding='utf-8') as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        seed_legacy_volume(cfg, reg_len=576)     # 登记说 576，实际头 411
        p, log = start_daemon(tmp, cfg_path)
        vol = cfg['volumes']['yj']['path']
        before = open(vol, 'rb').read()
        ino = os.stat(vol).st_ino
        code = msg = ''
        try:
            wc.request(ns, {'op': 'refresh_head', 'volume': 'yj',
                            'idem': os.urandom(16).hex(),
                            'head': ('X' * 576), 'head_len': 576})
            code = 'OK'
        except WatchError as exc:
            code, msg = exc.code, exc.message
        check('登记 576 / 实际 411 ⇒ E_HEAD_LEN、卷字节与 inode 零改动',
              code == 'E_HEAD_LEN'
              and open(vol, 'rb').read() == before
              and os.stat(vol).st_ino == ino, (code, msg))
    finally:
        if p is not None:
            p.send_signal(signal.SIGTERM)
            p.wait(10)
        log.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_refresh_head_replace():
    """临时件 + os.replace 换 inode ⇒ 拒写，旧 inode 字节未动。"""
    gate, gate_path = _real_gate()
    if gate is None:
        return check('refresh_head 换 inode', False, '未找到 %s' % gate_path)
    tmp, cfg, cfg_path, ns = make_env()
    p = None
    try:
        cfg['gate_module'] = gate_path
        cfg['gate_state'] = os.path.join(tmp, 'gate_state.json')
        with open(cfg_path, 'w', encoding='utf-8') as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        p, log = start_daemon(tmp, cfg_path)
        vol = cfg['volumes']['yj']['path']
        append(ns, 'yj', '报', '换 inode 前', '皮特', 'before-replace')
        old_fd = os.open(vol, os.O_RDONLY)
        old_bytes = os.pread(old_fd, os.fstat(old_fd).st_size, 0)
        st_before = open(cfg['gate_state'], 'rb').read()
        head = _head_block(vol)
        new_head = _mutate_head(head)
        swap = vol + '.swap'
        with open(swap, 'wb') as f:
            f.write(old_bytes)
        os.chmod(swap, 0o444)
        os.replace(swap, vol)
        code = msg = ''
        try:
            wc.request(ns, {'op': 'refresh_head', 'volume': 'yj',
                            'idem': os.urandom(16).hex(),
                            'head': new_head.decode('utf-8'),
                            'head_len': len(head)})
            code = 'OK'
        except WatchError as exc:
            code, msg = exc.code, exc.message
        old_after = os.pread(old_fd, len(old_bytes), 0)
        check('临时件 + os.replace（换 inode）⇒ E_VOL_REPLACED、旧 inode 字节未动',
              code == 'E_VOL_REPLACED' and '替换' in msg
              and old_after == old_bytes
              and open(vol, 'rb').read() == old_bytes
              and open(cfg['gate_state'], 'rb').read() == st_before,
              (code, msg))
        os.close(old_fd)
    finally:
        if p is not None:
            p.send_signal(signal.SIGTERM)
            p.wait(10)
        log.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_refresh_head_unknown():
    """卷首不是值守端写的（无 head_len 登记）⇒ E_HEAD_UNKNOWN，零写。"""
    gate, gate_path = _real_gate()
    if gate is None:
        return check('refresh_head 未登记', False, '未找到 %s' % gate_path)
    tmp, cfg, cfg_path, ns = make_env()
    p = log = None
    try:
        cfg['gate_module'] = gate_path
        cfg['gate_state'] = os.path.join(tmp, 'gate_state.json')
        with open(cfg_path, 'w', encoding='utf-8') as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        p, log = start_daemon(tmp, cfg_path)
        vol = cfg['volumes']['yj']['path']
        append(ns, 'yj', '报', '旧卷', '皮特', 'old-volume')
        p.send_signal(signal.SIGTERM)
        p.wait(10)
        log.close()
        p = log = None
        # 抹掉元数据里的 head_len 登记，模拟接入值守端之前就有的老卷。
        hp = os.path.join(os.path.dirname(vol),
                          '.%s.卷首头.jsonl' % os.path.basename(vol))
        rows = []
        with open(hp, encoding='utf-8') as f:
            for line in f:
                if not line.strip():
                    continue
                rec = json.loads(line)
                rec.pop('head_len', None)
                rows.append(json.dumps(rec, ensure_ascii=False))
        with open(hp, 'w', encoding='utf-8') as f:
            f.write('\n'.join(rows) + '\n')
        old = open(vol, 'rb').read()
        head = _head_block(vol)
        new = _mutate_head(head)
        p, log = start_daemon(tmp, cfg_path)
        code = msg = ''
        try:
            wc.request(ns, {'op': 'refresh_head', 'volume': 'yj',
                            'idem': os.urandom(16).hex(),
                            'head': new.decode('utf-8'), 'head_len': len(head)})
            code = 'OK'
        except WatchError as exc:
            code, msg = exc.code, exc.message
        check('卷首未登记 ⇒ E_HEAD_UNKNOWN、报文点名需人确认、零写',
              code == 'E_HEAD_UNKNOWN' and '未登记' in msg and '人确认' in msg
              and open(vol, 'rb').read() == old, (code, msg))
    finally:
        if p is not None:
            p.send_signal(signal.SIGTERM)
            p.wait(10)
        if log is not None:
            log.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_refresh_head_sha():
    """登记 head_sha 随每次刷首更新；非 QJ 内容可连刷；外部改一字节即拒。"""
    gate, gate_path = _real_gate()
    if gate is None:
        return check('refresh_head head_sha', False, '未找到 %s' % gate_path)
    tmp, cfg, cfg_path, ns = make_env()
    p = log = None
    try:
        cfg['gate_module'] = gate_path
        cfg['gate_state'] = os.path.join(tmp, 'gate_state.json')
        with open(cfg_path, 'w', encoding='utf-8') as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        p, log = start_daemon(tmp, cfg_path)
        vol = cfg['volumes']['yj']['path']
        append(ns, 'yj', '报', '刷首 sha', '皮特', 'sha-base')
        hp = os.path.join(os.path.dirname(vol),
                          '.%s.卷首头.jsonl' % os.path.basename(vol))

        def last_reg():
            rec = None
            with open(hp, encoding='utf-8') as f:
                for line in f:
                    if line.strip():
                        rec = json.loads(line)
            return rec or {}

        n = len(_head_block(vol))
        raw = open(vol, 'rb').read()
        check('初始化登记 head_sha = 实际卷首 sha',
              last_reg().get('head_len') == n
              and last_reg().get('head_sha') == sha256_hex(raw[:n]),
              (last_reg().get('head_len'), last_reg().get('head_sha')))

        a = ('A' * n).encode('utf-8')
        b = ('B' * n).encode('utf-8')
        r1 = wc.request(ns, {'op': 'refresh_head', 'volume': 'yj',
                             'idem': os.urandom(16).hex(),
                             'head': a.decode('utf-8'), 'head_len': n})
        ok1 = gate.verify(vol, state=gate.read_state(cfg['gate_state']))[0]
        reg1 = last_reg()
        check('非 QJ 内容 A 刷首 ⇒ 成功、登记 head_sha=A、verify PASS',
              r1.get('refreshed') is True and open(vol, 'rb').read()[:n] == a
              and reg1.get('head_sha') == sha256_hex(a) and ok1 is True,
              (r1.get('vol_size'), reg1.get('head_sha'), ok1))

        r2 = wc.request(ns, {'op': 'refresh_head', 'volume': 'yj',
                             'idem': os.urandom(16).hex(),
                             'head': b.decode('utf-8'), 'head_len': n})
        ok2 = gate.verify(vol, state=gate.read_state(cfg['gate_state']))[0]
        reg2 = last_reg()
        check('同一卷再刷 B ⇒ 成功、登记 head_sha 更新为 B、verify PASS',
              r2.get('refreshed') is True and open(vol, 'rb').read()[:n] == b
              and reg2.get('head_sha') == sha256_hex(b)
              and reg2.get('head_sha') != reg1.get('head_sha') and ok2 is True,
              (reg1.get('head_sha'), reg2.get('head_sha'), ok2))

        ap = append(ns, 'yj', '报', '刷首 sha 后', '皮特', 'sha-after')
        ok3 = gate.verify(vol, state=gate.read_state(cfg['gate_state']))[0]
        check('两次刷首后 append 正常、verify 仍过',
              ap.get('ok') is True and ok3 is True, (ap.get('offset'), ok3))

        os.chmod(vol, 0o644)
        with open(vol, 'r+b') as f:
            f.seek(0)
            f.write(b'X')
        os.chmod(vol, 0o444)
        snap = open(vol, 'rb').read()
        code = msg = ''
        try:
            wc.request(ns, {'op': 'refresh_head', 'volume': 'yj',
                            'idem': os.urandom(16).hex(),
                            'head': ('C' * n), 'head_len': n})
            code = 'OK'
        except WatchError as exc:
            code, msg = exc.code, exc.message
        check('刷首成功后外部改卷首一字节 ⇒ 再刷被拒、零写',
              code == 'E_HEAD_LEN' and '指纹' in msg
              and open(vol, 'rb').read() == snap, (code, msg))
    finally:
        if p is not None:
            p.send_signal(signal.SIGTERM)
            p.wait(10)
        if log is not None:
            log.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_client_idem_reuse():
    """回执丢失后同会话重试：同一 args 复用 idem，只落一条；--idem 原样生效。"""
    tmp, cfg, cfg_path, ns = make_env()
    p = None
    try:
        p, log = start_daemon(tmp, cfg_path)
        args = Namespace(socket=cfg['socket'], token_file=cfg['token_file'], token=None,
                         host=None, port=0, volume='demo', kind='报', title='重试',
                         author='皮特', body='retry-body', body_file=None, summary=None,
                         to=None, idem=None, ticket=None, base_digest=None)
        r1 = wc.cmd_append(args)
        r2 = wc.cmd_append(args)       # 模拟回执丢失后的重试（同一会话，不换号）
        text = open(cfg['volumes']['demo']['path'], encoding='utf-8').read()
        pin = 'p' * 32
        args.idem = pin
        r3 = wc.cmd_append(args)
        print('READ IDEM auto=%s retry_dup=%s body_count=%d pinned=%s'
              % (r1['idem'], r2.get('dup'), text.count('retry-body'),
                 r3['idem'] == pin))
        check('同会话重试复用 idem', r1['idem'] == r2['idem'])
        check('重试回执 dup=true', r2.get('dup') is True)
        check('重试只落一条', text.count('retry-body') == 1)
        check('--idem 原样生效', r3['idem'] == pin)
    finally:
        if p is not None:
            p.send_signal(signal.SIGTERM)
            p.wait(10)
            log.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_idem_conflict():
    """同 idem：同正文 dup=true 零写；不同正文 E_IDEM_CONFLICT 零写；重启后仍能判。"""
    tmp, cfg, cfg_path, ns = make_env()
    demo = cfg['volumes']['demo']['path']
    p = log = None
    try:
        p, log = start_daemon(tmp, cfg_path)
        key = 'c' * 32
        append(ns, 'demo', '报', '冲突', '皮特', 'same-body', idem=key)
        size0 = os.path.getsize(demo)
        b = append(ns, 'demo', '报', '冲突', '皮特', 'same-body', idem=key)
        code1 = ''
        try:
            append(ns, 'demo', '报', '冲突', '皮特', 'other-body', idem=key)
        except WatchError as exc:
            code1 = exc.code
        text = open(demo, encoding='utf-8').read()
        p.send_signal(signal.SIGTERM)
        p.wait(10)
        log.close()
        p, log = start_daemon(tmp, cfg_path)       # 重启：靠恢复出的 receipts 继续判
        code2 = ''
        try:
            append(ns, 'demo', '报', '冲突', '皮特', 'other-body', idem=key)
        except WatchError as exc:
            code2 = exc.code
        dup2 = append(ns, 'demo', '报', '冲突', '皮特', 'same-body', idem=key).get('dup')
        text2 = open(demo, encoding='utf-8').read()
        print('READ IDEMCONFLICT dup=%s code=%s restart=%s dup2=%s same=%d other=%d size_same=%s'
              % (b.get('dup'), code1, code2, dup2, text2.count('same-body'),
                 text2.count('other-body'), os.path.getsize(demo) == size0))
        check('同 idem 同正文 dup=true', b.get('dup') is True)
        check('同 idem 不同正文 E_IDEM_CONFLICT（在线）', code1 == 'E_IDEM_CONFLICT', code1)
        check('冲突零写（旧正文仅一条、新正文零条）',
              text.count('same-body') == 1 and 'other-body' not in text)
        check('重启后不同正文仍 E_IDEM_CONFLICT', code2 == 'E_IDEM_CONFLICT', code2)
        check('重启后同正文仍 dup=true', dup2 is True)
        check('全程卷大小未变', os.path.getsize(demo) == size0)
    finally:
        if p is not None:
            p.send_signal(signal.SIGTERM)
            p.wait(10)
            log.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_journal_complete_tail_loss():
    """账在换行边界少一条完整记录：卷上有对应字节 ⇒ 拒启；卷也回退 ⇒ 放行。"""
    # A1：账少一条、卷仍两条 ⇒ 判不出末条是否已落卷，必须拒启
    tmp, cfg, cfg_path, ns = make_env()
    p = log = None
    try:
        p, log = start_daemon(tmp, cfg_path)
        append(ns, 'yj', '报', '种一', '皮特', 'seed-0')
        append(ns, 'yj', '报', '种二', '皮特', 'seed-1')
        p.send_signal(signal.SIGTERM)
        p.wait(10)
        log.close()
        j = cfg['journal']
        raw = open(j, 'rb').read()
        open(j, 'wb').write(raw.rsplit(b'\n', 2)[0] + b'\n')   # 删最后一条完整行，留末尾换行
        rc, out = _boot_expect_fail(cfg_path)
        print('READ TAIL-LOSS-UNSAFE rc=%d refused=%s' % (rc, 'E_JOURNAL_CORRUPT' in out))
        check('账尾完整少一条且卷有对应字节 ⇒ 拒启',
              rc == 2 and 'E_JOURNAL_CORRUPT' in out and '无法判定' in out,
              (rc, out.strip()[-160:]))
    finally:
        if p is not None and p.poll() is None:
            p.kill()
        shutil.rmtree(tmp, ignore_errors=True)

    # A2：账少一条且卷也回退到最后一条已记账落点 ⇒ 放行并告警
    tmp, cfg, cfg_path, ns = make_env()
    p = log = None
    try:
        p, log = start_daemon(tmp, cfg_path)
        r1 = append(ns, 'yj', '报', '种一', '皮特', 'seed-0')
        append(ns, 'yj', '报', '种二', '皮特', 'seed-1')
        p.send_signal(signal.SIGTERM)
        p.wait(10)
        log.close()
        j = cfg['journal']
        raw = open(j, 'rb').read()
        open(j, 'wb').write(raw.rsplit(b'\n', 2)[0] + b'\n')
        with open(cfg['volumes']['yj']['path'], 'r+b') as f:
            f.truncate(r1['vol_size'])
        p, log = start_daemon(tmp, cfg_path)
        logtxt = open(os.path.join(tmp, 'daemon.log'), encoding='utf-8',
                      errors='replace').read()
        print('READ TAIL-LOSS-SAFE boot=OK end_matches=%s'
              % ('末条未落卷' in logtxt))
        check('卷回退到账尾落点 ⇒ 正常启动', True)
        check('启动告警点明末条未落卷', '末条未落卷' in logtxt, logtxt[-160:])
        check('放行后可继续写', append(ns, 'yj', '报', '续写', '皮特', 'after-loss')['ok'])
    finally:
        if p is not None:
            p.send_signal(signal.SIGTERM)
            p.wait(10)
            log.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_client_idem_across_processes():
    """跨进程：失败后原样重跑同一载荷，沿用原 idem，只落一条。"""
    tmp, cfg, cfg_path, ns = make_env()
    p = log = None
    try:
        p, log = start_daemon(tmp, cfg_path)
        state = os.path.join(tmp, 'idem.json')
        env = dict(os.environ, DAYBOOK_WATCH_IDEM_FILE=state,
                   PYTHONDONTWRITEBYTECODE='1')
        base = [sys.executable, '-B', os.path.join(HERE, 'watch_client.py'), 'append',
                '--socket', cfg['socket'], '--token-file', cfg['token_file'],
                '--volume', 'demo', '--kind', '报', '--title', '跨进程',
                '--author', '皮特', '--body', 'xproc-body']
        bad = list(base)
        bad[bad.index('--socket') + 1] = os.path.join(tmp, 'nope.sock')
        r1 = subprocess.run(bad, capture_output=True, text=True, env=env)
        o1 = json.loads((r1.stdout or r1.stderr).strip().splitlines()[-1])
        r2 = subprocess.run(base, capture_output=True, text=True, env=env)
        o2 = json.loads(r2.stdout.strip().splitlines()[-1])
        r3 = subprocess.run(base + ['--idem', o1['idem']], capture_output=True,
                            text=True, env=env)
        o3 = json.loads(r3.stdout.strip().splitlines()[-1])
        text = open(cfg['volumes']['demo']['path'], encoding='utf-8').read()
        print('READ XPROC fail_rc=%d idem=%s reuse=%s dup=%s body_count=%d'
              % (r1.returncode, o1.get('idem'), o2.get('idem') == o1.get('idem'),
                 o3.get('dup'), text.count('xproc-body')))
        check('失败回执带原 idem', bool(o1.get('idem')) and r1.returncode == 69)
        check('跨进程重跑沿用原 idem', o2.get('idem') == o1.get('idem'))
        check('同 idem 再投 dup=true', o3.get('dup') is True)
        check('只落一条', text.count('xproc-body') == 1)
    finally:
        if p is not None:
            p.send_signal(signal.SIGTERM)
            p.wait(10)
            log.close()
        shutil.rmtree(tmp, ignore_errors=True)


def _client_cmd(cfg, body):
    return [sys.executable, '-B', os.path.join(HERE, 'watch_client.py'), 'append',
            '--socket', cfg['socket'], '--token-file', cfg['token_file'],
            '--volume', 'demo', '--kind', '报', '--title', '并发',
            '--author', '皮特', '--body', body]


def test_cli_idem_concurrent():
    """双进程同时首投同载荷 20 轮：每轮只能落一条。"""
    tmp, cfg, cfg_path, ns = make_env()
    p = log = None
    try:
        p, log = start_daemon(tmp, cfg_path)
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1')
        bad = 0
        for i in range(20):
            body = 'race-body-%02d' % i
            cmd = _client_cmd(cfg, body)
            a = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 text=True, env=env)
            b = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 text=True, env=env)
            a.communicate()
            b.communicate()
            text = open(cfg['volumes']['demo']['path'], encoding='utf-8').read()
            if text.count(body) != 1:
                bad += 1
        print('READ IDEMRACE rounds=20 dup_rounds=%d' % bad)
        check('双进程同载荷 20 轮均只落一条', bad == 0, bad)
    finally:
        if p is not None:
            p.send_signal(signal.SIGTERM)
            p.wait(10)
            log.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_cli_idem_corrupt_claim():
    """占位文件损坏：备份 + stderr 告警 + 重建；重建后同载荷仍沿用同号。"""
    tmp, cfg, cfg_path, ns = make_env()
    p = log = None
    try:
        p, log = start_daemon(tmp, cfg_path)
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1')
        cmd = _client_cmd(cfg, 'corrupt-claim-body')
        bad = list(cmd)
        bad[bad.index('--socket') + 1] = os.path.join(tmp, 'nope.sock')
        subprocess.run(bad, capture_output=True, text=True, env=env)   # 先占位再失败
        d = os.environ['DAYBOOK_WATCH_IDEM_FILE'] + '.d'
        claims = [os.path.join(d, n) for n in os.listdir(d)]
        with open(claims[0], 'wb') as f:
            f.write(b'\x00\xffbroken')
        r = subprocess.run(cmd, capture_output=True, text=True, env=env)
        baks = [n for n in os.listdir(d) if '.bad.' in n]
        r2 = subprocess.run(cmd, capture_output=True, text=True, env=env)
        o2 = json.loads(r2.stdout.strip().splitlines()[-1])
        text = open(cfg['volumes']['demo']['path'], encoding='utf-8').read()
        print('READ IDEMCORRUPT baks=%d warned=%s dup=%s count=%d'
              % (len(baks), '损坏已备份重建' in r.stderr, o2.get('dup'),
                 text.count('corrupt-claim-body')))
        check('坏占位已备份', len(baks) >= 1)
        check('stderr 明说备份重建', '损坏已备份重建' in r.stderr)
        check('重建后同载荷沿用同号（dup）', o2.get('dup') is True)
        check('只落一条', text.count('corrupt-claim-body') == 1)
    finally:
        if p is not None:
            p.send_signal(signal.SIGTERM)
            p.wait(10)
            log.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_repair():
    """repair：可判定残片修掉并备份；中段坏行只报不修。"""
    tmp, cfg, cfg_path, ns = make_env()
    p = log = None
    j = cfg['journal']
    vol = cfg['volumes']['yj']['path']
    cmd = [sys.executable, '-B', os.path.join(HERE, 'watch_client.py'), 'repair',
           '--config', cfg_path]
    try:
        p, log = start_daemon(tmp, cfg_path)
        append(ns, 'yj', '报', '修一', '皮特', 'repair-0')
        append(ns, 'yj', '报', '修二', '皮特', 'repair-1')
        p.send_signal(signal.SIGTERM)
        p.wait(10)
        log.close()
        with open(vol, 'ab') as f:
            f.write(b'JUNK-TAIL')                 # 卷尾无终止行残片
        raw = open(j, 'rb').read()
        open(j, 'wb').write(raw + b'{"t":"I","vol":"yj"')   # 账尾无换行残片（未提交的意图）
        vol_before = os.path.getsize(vol)
        r = subprocess.run(cmd, capture_output=True, text=True)
        rep = json.loads(r.stdout.strip().splitlines()[-1])
        tails = [n for n in os.listdir(os.path.dirname(vol)) if '.tail.' in n]
        print('READ REPAIR-SAFE rc=%d boot=%s vol %d->%d backups=%d'
              % (r.returncode, rep.get('boot'), vol_before,
                 os.path.getsize(vol), len(tails) + (1 if rep['journal']['backup'] else 0)))
        check('残片修复后启动自检通过', r.returncode == 0 and rep.get('boot') == 'ok',
              (r.returncode, rep.get('unrepairable')))
        check('卷尾垃圾已截除', b'JUNK-TAIL' not in open(vol, 'rb').read())
        check('坏账与卷尾都有备份',
              bool(rep['journal']['backup']) and len(tails) >= 1)
        # 中段坏行：只报不修
        raw = open(j, 'rb').read().split(b'\n')
        raw[0] = b'{bad-json}'
        open(j, 'wb').write(b'\n'.join(raw))
        before = open(j, 'rb').read()
        r2 = subprocess.run(cmd, capture_output=True, text=True)
        rep2 = json.loads(r2.stdout.strip().splitlines()[-1])
        unchanged = open(j, 'rb').read() == before
        print('READ REPAIR-TAMPER rc=%d unrepairable=%d unchanged=%s'
              % (r2.returncode, len(rep2.get('unrepairable') or []), unchanged))
        check('中段坏行只报不修', r2.returncode == 6 and rep2.get('unrepairable')
              and unchanged)
        check('报文明说人工核对', '人工核对' in r2.stdout or '人工核对' in r2.stderr)
    finally:
        if p is not None and p.poll() is None:
            p.kill()
        shutil.rmtree(tmp, ignore_errors=True)


def test_cli_idem_8way():
    """8 进程：同载荷只 1 个号/1 条；8 个不同载荷 8 个号都在。"""
    tmp, cfg, cfg_path, ns = make_env()
    p = log = None
    try:
        p, log = start_daemon(tmp, cfg_path)
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1')
        def burst(bodies):
            procs = [subprocess.Popen(_client_cmd(cfg, b), stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE, text=True, env=env)
                     for b in bodies]
            outs = [json.loads(q.communicate()[0].strip().splitlines()[-1]) for q in procs]
            return outs
        outs = burst(['same-body'] * 8)
        text = open(cfg['volumes']['demo']['path'], encoding='utf-8').read()
        idems = {o.get('idem') for o in outs}
        burst(['diff-%d' % i for i in range(8)])
        d = os.environ['DAYBOOK_WATCH_IDEM_FILE'] + '.d'
        keys = len(os.listdir(d))
        print('READ IDEM8 same_idems=%d same_entries=%d keys_after=%d'
              % (len(idems), text.count('same-body'), keys))
        check('8 进程同载荷只有 1 个 idem', len(idems) == 1, idems)
        check('8 进程同载荷只落 1 条', text.count('same-body') == 1)
        check('8 个不同载荷 8 个键都在', keys >= 9, keys)   # 同载荷 1 + 不同 8
    finally:
        if p is not None:
            p.send_signal(signal.SIGTERM)
            p.wait(10)
            log.close()
        shutil.rmtree(tmp, ignore_errors=True)


def _vol_stats(path):
    data = open(path, 'rb').read()
    return len(data), data.count(b'---\n')


def _snap_dir(path):
    """目录快照：文件清单 + 大小 + mtime_ns + sha256（外加目录自身 mtime）。
    Directory snapshot: name list, size, mtime_ns and sha256 per file, plus the dir mtime."""
    st = os.stat(path)
    rows = [('<dir>', st.st_mtime_ns)]
    for name in sorted(os.listdir(path)):
        p = os.path.join(path, name)
        s = os.lstat(p)
        if os.path.isdir(p):
            rows.append((name, 'dir', s.st_mtime_ns))
        else:
            with open(p, 'rb') as f:
                rows.append((name, s.st_size, s.st_mtime_ns, sha256_hex(f.read())))
    return rows


def _append_fake_intent(cfg, rec):
    """手工补一条意图（保持 _prev 链），模拟「意图已 fsync、卷只写了一半」。"""
    j = cfg['journal']
    data = open(j, 'rb').read()
    prev = sha256_hex(data.split(b'\n')[-2]) if data.endswith(b'\n') else ''
    rec = dict(rec)
    rec['_prev'] = prev
    raw = json.dumps(rec, ensure_ascii=False, sort_keys=True).encode('utf-8')
    with open(j, 'ab') as f:
        f.write(raw + b'\n')


def _boot_stats(tmp, cfg_path, vol):
    """重启一次，返回（卷长, 条数, boot 结果）。boot 失败不抛出，留给调用方判定。"""
    try:
        p, log = start_daemon(tmp, cfg_path)
    except RuntimeError as exc:
        stats = _vol_stats(vol)
        return stats[0], stats[1], 'FAIL:%s' % str(exc).strip().splitlines()[-1][:80]
    stats = _vol_stats(vol)
    p.send_signal(signal.SIGTERM)
    p.wait(10)
    log.close()
    return stats[0], stats[1], 'OK'


def test_recovery_finalize_chain():
    """崩溃→重启→再写→再重启→再写→再重启：三轮稳定，且旧意图被写终态。"""
    # A：半条杀（卷有残片，意图 len 大于实际）
    tmp, cfg, cfg_path, ns = make_env()
    vol = cfg['volumes']['yj']['path']
    p = log = None
    try:
        p, log = start_daemon(tmp, cfg_path)
        append(ns, 'yj', '报', 'A', '皮特', 'body-A')
        s0, n0 = _vol_stats(vol)
        p.send_signal(signal.SIGTERM); p.wait(10); log.close()
        _append_fake_intent(cfg, {
            't': 'I', 'vol': 'yj', 'idem': 'x' * 32, 'no': 900, 'line': 1,
            'line_sha256': '0' * 64, 'pre_size': s0, 'entry_sha256': '0' * 64,
            'len': 248, 'digest_after': '0' * 64, 'digest_prev': '0' * 64,
            'body_bytes': 10, 'body_sha256': sha256_hex('x'), 'at': '2026-01-01T00:00:00'})
        with open(vol, 'ab') as f:
            f.write(b'PARTIAL-HALF-ENTRY')
        s1, n1, b1 = _boot_stats(tmp, cfg_path, vol)      # 重启①
        p, log = start_daemon(tmp, cfg_path)
        append(ns, 'yj', '报', 'C', '皮特', 'body-C')
        s2, n2 = _vol_stats(vol)
        p.send_signal(signal.SIGTERM); p.wait(10); log.close()
        s3, n3, b3 = _boot_stats(tmp, cfg_path, vol)      # 重启②
        p, log = start_daemon(tmp, cfg_path)
        append(ns, 'yj', '报', 'D', '皮特', 'body-D')
        s4, n4 = _vol_stats(vol)
        p.send_signal(signal.SIGTERM); p.wait(10); log.close()
        s5, n5, b5 = _boot_stats(tmp, cfg_path, vol)      # 重启③
        print('READ FINALIZE halfkill s=%d,%d,%d,%d,%d,%d entries=%d,%d,%d boot=%s,%s,%s'
              % (s0, s1, s2, s3, s4, s5, n1, n3, n5, b1, b3, b5))
        check('半条杀：重启①截回 pre', s1 == s0)
        check('半条杀：再写后重启②不删已回执条', s3 == s2 and s3 > s0)
        check('半条杀：第二轮再写/重启③仍稳定', s5 == s4 and s5 > s3)
        check('半条杀：三次重启都 boot=OK', (b1, b3, b5) == ('OK', 'OK', 'OK'),
              (b1, b3, b5))
        check('三轮条目数只增不减', n5 >= n3 >= n1)
    finally:
        if p is not None and p.poll() is None:
            p.kill()
        shutil.rmtree(tmp, ignore_errors=True)

    # B：账先于卷（意图在，卷没写）→ 作废；随后写入再重启仍稳定
    tmp, cfg, cfg_path, ns = make_env()
    vol = cfg['volumes']['yj']['path']
    p = log = None
    try:
        p, log = start_daemon(tmp, cfg_path)
        append(ns, 'yj', '报', 'B0', '皮特', 'body-B0')
        s0, n0 = _vol_stats(vol)
        p.send_signal(signal.SIGTERM); p.wait(10); log.close()
        _append_fake_intent(cfg, {
            't': 'I', 'vol': 'yj', 'idem': 'y' * 32, 'no': 901, 'line': 1,
            'line_sha256': '0' * 64, 'pre_size': s0, 'entry_sha256': '0' * 64,
            'len': 58, 'digest_after': '0' * 64, 'digest_prev': '0' * 64,
            'body_bytes': 1, 'body_sha256': sha256_hex('y'), 'at': '2026-01-01T00:00:00'})
        s1, n1, b1 = _boot_stats(tmp, cfg_path, vol)
        p, log = start_daemon(tmp, cfg_path)
        append(ns, 'yj', '报', 'B1', '皮特', 'body-B1')
        s2, n2 = _vol_stats(vol)
        p.send_signal(signal.SIGTERM); p.wait(10); log.close()
        s3, n3, b3 = _boot_stats(tmp, cfg_path, vol)
        print('READ FINALIZE journal-first s=%d,%d,%d,%d entries=%d,%d,%d boot=%s,%s'
              % (s0, s1, s2, s3, n1, n2, n3, b1, b3))
        check('账先于卷：重启不写不截', s1 == s0)
        check('账先于卷：再写后重启保留新条', s3 == s2 and s2 > s0)
        check('账先于卷：两次重启都 boot=OK', (b1, b3) == ('OK', 'OK'), (b1, b3))
    finally:
        if p is not None and p.poll() is None:
            p.kill()
        shutil.rmtree(tmp, ignore_errors=True)

    # C：回执后账未落终态（committed 意图无 F）→ 重启补回执，同 idem dup，不重复写
    tmp, cfg, cfg_path, ns = make_env()
    vol = cfg['volumes']['yj']['path']
    p = log = None
    try:
        p, log = start_daemon(tmp, cfg_path)
        r = append(ns, 'yj', '报', 'C0', '皮特', 'body-C0', idem='z' * 32)
        s0, n0 = _vol_stats(vol)
        p.send_signal(signal.SIGTERM); p.wait(10); log.close()
        s1, n1, b1 = _boot_stats(tmp, cfg_path, vol)      # 重启：应为该意图补 F(committed)
        p, log = start_daemon(tmp, cfg_path)
        d = append(ns, 'yj', '报', 'C0', '皮特', 'body-C0', idem='z' * 32)
        s2, n2 = _vol_stats(vol)
        append(ns, 'yj', '报', 'C1', '皮特', 'body-C1')
        s3, n3 = _vol_stats(vol)
        p.send_signal(signal.SIGTERM); p.wait(10); log.close()
        s4, n4, b4 = _boot_stats(tmp, cfg_path, vol)
        print('READ FINALIZE committed-noF s=%d,%d,%d,%d,%d entries=%d,%d,%d boot=%s,%s dup=%s'
              % (s0, s1, s2, s3, s4, n1, n3, n4, b1, b4, d.get('dup')))
        check('回执后账未落：重启不改卷', s1 == s0)
        check('重启后同 idem 仍 dup 且零写', d.get('dup') is True and s2 == s1)
        check('再写后重启仍稳定', s4 == s3 and s3 > s2)
        check('回执后账未落：两次重启都 boot=OK', (b1, b4) == ('OK', 'OK'), (b1, b4))
    finally:
        if p is not None and p.poll() is None:
            p.kill()
        shutil.rmtree(tmp, ignore_errors=True)


def test_attachment_mkdir_fsync():
    """新建月份目录：逐级 fsync 父目录项（卷目录 ← 附件/，附件/ ← 月份）；
    目录已存在时不重复 fsync。"""
    import watchd
    tmp = tempfile.mkdtemp(prefix='attachfsync-')
    calls = []
    orig = watchd._fsync_dir
    watchd._fsync_dir = lambda p: calls.append(os.path.abspath(p))
    try:
        class V:                      # 最小卷替身：_attachment 只用到 vs.dir
            dir = tmp
        w = watchd.Writer.__new__(watchd.Writer)
        w.max_body = 64
        body = ('x' * 200).encode('utf-8')
        req = {'title': '附件 fsync', 'summary': '摘要'}
        att = os.path.join(tmp, '附件')
        mon = os.path.join(att, time.strftime('%Y%m'))
        w._attachment(V(), req, body, None, 1)
        first = list(calls)
        print('READ ATTACHFSYNC first=%d targets=%s'
              % (len(first), ','.join(os.path.relpath(p, tmp) for p in first)))
        check('首次：父目录项 fsync 两次（卷目录、附件/）',
              first[:2] == [os.path.abspath(tmp), os.path.abspath(att)], first)
        check('首次：叶子目录也 fsync', first[-1] == os.path.abspath(mon), first)
        check('附件/ 与月份目录都已创建', os.path.isdir(att) and os.path.isdir(mon))
        calls.clear()
        w._attachment(V(), req, body, None, 1)
        print('READ ATTACHFSYNC second=%d targets=%s'
              % (len(calls), ','.join(os.path.relpath(p, tmp) for p in calls)))
        check('目录已存在：只 fsync 叶子目录，不重复父目录',
              calls == [os.path.abspath(mon)], calls)
    finally:
        watchd._fsync_dir = orig
        shutil.rmtree(tmp, ignore_errors=True)


def test_attachment_missing_dir():
    """条目在、附件目录被人为删掉：重启 boot=OK，条目与摘要仍完整可读（规格 §3）。"""
    tmp, cfg, cfg_path, ns = make_env()
    vol = cfg['volumes']['demo']['path']
    p = log = None
    try:
        p, log = start_daemon(tmp, cfg_path)
        body = 'B' * 5000
        r = append(ns, 'demo', '报', '大正文', '皮特', body, summary='摘要-5000')
        att_dir = os.path.join(os.path.dirname(vol), '附件')
        files = [os.path.join(root, n) for root, _, names in os.walk(att_dir) for n in names]
        p.send_signal(signal.SIGTERM); p.wait(10); log.close()
        shutil.rmtree(att_dir)
        boot = 'OK'
        try:
            p, log = start_daemon(tmp, cfg_path)
        except RuntimeError as exc:
            boot = 'FAIL:%s' % str(exc).strip().splitlines()[-1][:80]
            p = None
        text = ''
        if boot == 'OK':
            text = wc.request(ns, {'op': 'tail', 'volume': 'demo', 'bytes': 8192}).get('text', '')
        print('READ ATTACHMISS boot=%s att_files=%d title=%s summary=%s ptr=%s'
              % (boot, len(files), '大正文' in text, '摘要-5000' in text,
                 '[附件=' in text))
        check('删掉附件目录后重启 boot=OK', boot == 'OK', boot)
        check('条目与摘要仍完整可读', '大正文' in text and '摘要-5000' in text)
        check('条目仍保留附件指针', '[附件=' in text)
        check('删目录前附件确实已落盘', len(files) == 1, files)
        check('附件条目回执含附件', r.get('attachment') is not None)
    finally:
        if p is not None and p.poll() is None:
            p.send_signal(signal.SIGTERM)
            p.wait(10)
        if log is not None:
            log.close()
        shutil.rmtree(tmp, ignore_errors=True)


def _lines(path):
    with open(path, 'rb') as f:
        return [ln for ln in f.read().split(b'\n') if ln]


def _write_lines(path, lines):
    with open(path, 'wb') as f:
        f.write(b''.join(ln + b'\n' for ln in lines))


def _terminal_path(cfg):
    return os.path.join(os.path.dirname(cfg['volumes']['yj']['path']),
                        '.值守端.终态账.jsonl')


def _terminal_anchor_path(cfg):
    return os.path.join(os.path.dirname(cfg['volumes']['yj']['path']),
                        '.值守端.终态账.锚.jsonl')


def _write_terminal_anchor(cfg, count, head):
    rec = {'t': 'TA', 'count': count, 'head': head, 'at': '2026-01-01T00:00:00'}
    _write_lines(_terminal_anchor_path(cfg), [
        json.dumps(rec, ensure_ascii=False, sort_keys=True).encode('utf-8')])


def test_tail_loss_repeatable():
    """红二：尾丢放行后 F 不得占意图行号。尾丢→boot1/2/3 全 OK，主账行数不变。"""
    tmp, cfg, cfg_path, ns = make_env()
    vol = cfg['volumes']['yj']['path']
    p = log = None
    try:
        p, log = start_daemon(tmp, cfg_path)
        r1 = append(ns, 'yj', '报', '甲', '皮特', 'body-A')
        r2 = append(ns, 'yj', '报', '乙', '皮特', 'body-B')
        p.send_signal(signal.SIGTERM); p.wait(10); log.close()
        j = cfg['journal']
        jl = _lines(j)
        _write_lines(j, jl[:-1])                 # 删最后一条完整意图行
        with open(vol, 'r+b') as f:              # 卷回退到第一条结束（末条确未落卷）
            f.truncate(r1['vol_size'])
        boots, sizes, jn = [], [], []
        for _ in range(3):
            p, log = start_daemon(tmp, cfg_path)
            p.send_signal(signal.SIGTERM); p.wait(10); log.close()
            boots.append('OK')
            sizes.append(os.path.getsize(vol))
            jn.append(len(_lines(j)))
        p, log = start_daemon(tmp, cfg_path)
        again = append(ns, 'yj', '报', '乙', '皮特', 'body-B', idem=r2['idem'])
        dup = append(ns, 'yj', '报', '乙', '皮特', 'body-B', idem=r2['idem'])
        text = open(vol, encoding='utf-8').read()
        p.send_signal(signal.SIGTERM); p.wait(10); log.close()
        print('READ TAILLOSS boots=%s sizes=%s journal_lines=%s retry_ok=%s retry_dup=%s body=%d'
              % (','.join(boots), sizes, jn, again.get('ok'), dup.get('dup'),
                 text.count('body-B')))
        check('尾丢后三次重启都 boot=OK', boots == ['OK', 'OK', 'OK'], boots)
        check('三次重启不改卷长', sizes == [r1['vol_size']] * 3, sizes)
        check('主账行数不因 F 增长', jn == [len(jl) - 1] * 3, jn)
        check('同 idem 重投只落一条', text.count('body-B') == 1, text.count('body-B'))
        check('重投后回执 dup=true', again.get('ok') and dup.get('dup') is True)
    finally:
        if p is not None and p.poll() is None:
            p.kill()
        shutil.rmtree(tmp, ignore_errors=True)


def test_deleted_intent_refused():
    """红一：头落后 1 且删掉最后一条完整意图行 ⇒ 卷长对账拒启，不许同 idem 重投成两条。"""
    tmp, cfg, cfg_path, ns = make_env()
    vol = cfg['volumes']['yj']['path']
    p = log = None
    try:
        p, log = start_daemon(tmp, cfg_path)
        append(ns, 'yj', '报', '甲', '皮特', 'body-A')
        append(ns, 'yj', '报', '乙', '皮特', 'body-B')
        p.send_signal(signal.SIGTERM); p.wait(10); log.close()
        hp = os.path.join(os.path.dirname(vol), '.%s.卷首头.jsonl'
                          % os.path.basename(vol))
        _write_lines(hp, _lines(hp)[:-1])        # 头落后 1 条
        _write_lines(cfg['journal'], _lines(cfg['journal'])[:-1])   # 删完整意图行
        rc, out = _boot_expect_fail(cfg_path)
        print('READ DELINTENT rc=%d refused=%s size=%d'
              % (rc, 'E_JOURNAL_CORRUPT' in out, os.path.getsize(vol)))
        check('删完整意图行 + 头落后 ⇒ 拒启', rc == 2 and 'E_JOURNAL_CORRUPT' in out, rc)
        check('报文点明卷长与账尾落点不符',
              '账尾可核对落点' in out and '卷长' in out, out.strip()[-220:])
        rr = subprocess.run([sys.executable, '-B', os.path.join(HERE, 'watch_client.py'),
                             'repair', '--config', cfg_path],
                            capture_output=True, text=True)
        blob = rr.stdout + rr.stderr
        print('READ DELINTENT-REPAIR rc=%d manual=%s'
              % (rr.returncode, '需人工核对' in blob and '重建' in blob))
        check('repair 只报不修并给人工步骤',
              rr.returncode == 6 and '需人工核对' in blob and '重建' in blob,
              blob.strip()[-200:])
    finally:
        if p is not None and p.poll() is None:
            p.kill()
        shutil.rmtree(tmp, ignore_errors=True)


def test_forged_abort_not_masking():
    """黄：伪造 F(aborted) 指向已回执意图不得抹掉去重记忆；也不连坐后续条目。"""
    tmp, cfg, cfg_path, ns = make_env()
    vol = cfg['volumes']['yj']['path']
    p = log = None
    try:
        p, log = start_daemon(tmp, cfg_path)
        r1 = append(ns, 'yj', '报', '甲', '皮特', 'body-A', idem='a' * 32)
        r2 = append(ns, 'yj', '报', '乙', '皮特', 'body-B', idem='b' * 32)
        p.send_signal(signal.SIGTERM); p.wait(10); log.close()
        jl = _lines(cfg['journal'])
        forge = {'t': 'F', 'vol': 'yj', 'idem': r1['idem'], 'seq': 1,
                 'intent_sha': sha256_hex(jl[0]), 'state': 'aborted',
                 '_prev': '', 'at': '2026-01-01T00:00:00', 'why': 'forged'}
        fraw = json.dumps(forge, ensure_ascii=False, sort_keys=True).encode('utf-8')
        with open(_terminal_path(cfg), 'ab') as f:
            f.write(fraw + b'\n')
        _write_terminal_anchor(cfg, 1, sha256_hex(fraw))
        p, log = start_daemon(tmp, cfg_path)
        d1 = append(ns, 'yj', '报', '甲', '皮特', 'body-A', idem=r1['idem'])
        d2 = append(ns, 'yj', '报', '乙', '皮特', 'body-B', idem=r2['idem'])
        text = open(vol, encoding='utf-8').read()
        p.send_signal(signal.SIGTERM); p.wait(10); log.close()
        warn = '撤销该终态' in open(os.path.join(tmp, 'daemon.log'),
                                   encoding='utf-8', errors='replace').read()
        print('READ FORGEDABORT boot=OK dup1=%s dup2=%s A=%d B=%d warn=%s'
              % (d1.get('dup'), d2.get('dup'), text.count('body-A'),
                 text.count('body-B'), warn))
        check('伪造 F(aborted) 不导致拒启', True)
        check('已回执首条仍 dup、不重复', d1.get('dup') is True and text.count('body-A') == 1)
        check('后续条目不被连坐、仍 dup', d2.get('dup') is True and text.count('body-B') == 1)
        check('启动时明确告警撤销错误终态', warn)
        # 第二相：intent_sha 与意图行不符的 F ⇒ 直接拒启（绑定双验）
        tl = _lines(_terminal_path(cfg))
        bad = {'t': 'F', 'vol': 'yj', 'idem': r1['idem'], 'seq': 1,
               'intent_sha': '0' * 64, 'state': 'aborted',
               '_prev': sha256_hex(tl[-1]), 'at': '2026-01-01T00:00:01', 'why': 'bad-sha'}
        with open(_terminal_path(cfg), 'ab') as f:
            f.write(json.dumps(bad, ensure_ascii=False, sort_keys=True).encode('utf-8') + b'\n')
        rc, out = _boot_expect_fail(cfg_path)
        print('READ FORGEDABORT-SHA rc=%d refused=%s'
              % (rc, 'intent_sha' in out))
        check('F 的 intent_sha 不符 ⇒ 拒启', rc == 2 and 'intent_sha' in out, out.strip()[-160:])
    finally:
        if p is not None and p.poll() is None:
            p.kill()
        shutil.rmtree(tmp, ignore_errors=True)


def test_repair_legacy_f():
    """repair：旧版写进幂等账的 F 行可迁出（备份 + 重排链 + 修正锚点），修后 boot=ok。"""
    tmp, cfg, cfg_path, ns = make_env()
    vol = cfg['volumes']['yj']['path']
    p = log = None
    try:
        p, log = start_daemon(tmp, cfg_path)
        r1 = append(ns, 'yj', '报', '甲', '皮特', 'body-A')
        r2 = append(ns, 'yj', '报', '乙', '皮特', 'body-B')
        p.send_signal(signal.SIGTERM); p.wait(10); log.close()
        jl = _lines(cfg['journal'])
        forge = {'t': 'F', 'vol': 'yj', 'idem': r1['idem'], 'seq': 1,
                 'state': 'committed', '_prev': sha256_hex(jl[0]),
                 'at': '2026-01-01T00:00:00', 'why': 'legacy'}
        _write_lines(cfg['journal'], [jl[0],
                                      json.dumps(forge, ensure_ascii=False,
                                                 sort_keys=True).encode('utf-8')])
        with open(vol, 'r+b') as f:
            f.truncate(r1['vol_size'])       # 末条确未落卷（复刻尾丢后的旧状态）
        r = subprocess.run([sys.executable, '-B', os.path.join(HERE, 'watch_client.py'),
                            'repair', '--config', cfg_path],
                           capture_output=True, text=True)
        rep = json.loads(r.stdout.strip().splitlines()[-1])
        moved = (rep.get('journal') or {}).get('legacy_f_moved')
        baks = [n for n in os.listdir(os.path.dirname(cfg['journal']))
                if '.legacyF' in n]
        jl_after = len(_lines(cfg['journal']))
        p, log = start_daemon(tmp, cfg_path)
        again = append(ns, 'yj', '报', '乙', '皮特', 'body-B', idem=r2['idem'])
        text = open(vol, encoding='utf-8').read()
        p.send_signal(signal.SIGTERM); p.wait(10); log.close()
        print('READ REPAIR-LEGACYF rc=%d moved=%s lines=%d baks=%d boot=OK retry_ok=%s A=%d B=%d'
              % (r.returncode, moved, jl_after, len(baks),
                 again.get('ok'), text.count('body-A'), text.count('body-B')))
        check('旧 F 已迁出', r.returncode == 0 and moved == 1 and rep.get('boot') == 'ok',
              (r.returncode, moved, rep.get('boot')))
        check('迁移前有备份', len(baks) == 1, baks)
        check('修后主账只剩意图行', jl_after == 1, jl_after)
        check('修后同 idem 只落一条', again.get('ok') and text.count('body-B') == 1)
    finally:
        if p is not None and p.poll() is None:
            p.kill()
        shutil.rmtree(tmp, ignore_errors=True)


def test_truncated_only_intent_self_heal():
    """普通崩溃只剩残片：截回后唯一意图已 aborted，启动不得被自己的锚点对账拒掉。"""
    tmp, cfg, cfg_path, ns = make_env()
    vol = cfg['volumes']['yj']['path']
    p = log = None
    try:
        p, log = start_daemon(tmp, cfg_path)
        append(ns, 'yj', '报', '唯一', '皮特', 'only-body')
        s0 = os.path.getsize(vol)
        p.send_signal(signal.SIGTERM); p.wait(10); log.close()
        with open(vol, 'r+b') as f:
            f.truncate(s0 - 12)                 # 截去末 12 B，只留残片
        pre = int(json.loads(_lines(cfg['journal'])[-1])['pre_size'])
        s1, n1, b1 = _boot_stats(tmp, cfg_path, vol)
        s2, n2, b2 = _boot_stats(tmp, cfg_path, vol)
        p, log = start_daemon(tmp, cfg_path)
        append(ns, 'yj', '报', '加一', '皮特', 'add-1')
        append(ns, 'yj', '报', '加二', '皮特', 'add-2')
        s3, n3 = _vol_stats(vol)
        p.send_signal(signal.SIGTERM); p.wait(10); log.close()
        s4, n4, b4 = _boot_stats(tmp, cfg_path, vol)
        print('READ SELFHEAL s0=%d s=%d,%d,%d,%d entries=%d,%d,%d,%d boot=%s,%s,%s'
              % (s0, s1, s2, s3, s4, n1, n2, n3, n4, b1, b2, b4))
        check('残片截回后连启两次都 boot=OK', (b1, b2) == ('OK', 'OK'), (b1, b2))
        check('截回后卷长回到 pre、条目归零', s1 == pre and n1 == 0, (s1, pre, n1))
        check('两次启动不改卷', s1 == s2 and n1 == n2, (s1, s2))
        check('加分两次后卷长/条数单调增', s3 > s2 and n3 == 2, (s3, n3))
        check('再启仍 boot=OK 且不丢已回执条', b4 == 'OK' and s4 == s3 and n4 == n3,
              (b4, s3, s4, n3, n4))
    finally:
        if p is not None and p.poll() is None:
            p.kill()
        shutil.rmtree(tmp, ignore_errors=True)


def test_journal_write_error_code():
    """终态账写失败：明确 E_JOURNAL_WRITE（退出码 6），文案说清可原 idem 重试，不泄路径。
    ★ F 的落盘已延后到 _apply_writes：_finalize 只入内存队列，写失败在收尾阶段报。"""
    import watchd
    from watch_proto import exit_code
    w = watchd.Writer.__new__(watchd.Writer)
    w.finalized = {}
    w.journal_chain = ['', 'abc']
    w.pending_term = []
    w.journal_cut = None
    w.journal_pad_nl = False
    w.term_cut = None
    w.term_pad_nl = False

    class T:
        def append_f(self, rec):
            raise OSError(28, 'No space left on device', '/secret/path/.值守端.终态账.jsonl')

    w.terminal = T()

    class V:
        name = 'yj'

    code = msg = ''
    try:
        w._finalize(V(), {'seq': 1, 'idem': 'x' * 32}, 'aborted', 'test')
        w._apply_writes()
    except watchd.WatchError as exc:
        code, msg = exc.code, exc.message
    print('READ JOURNALWRITE code=%s exit=%s leak=%s msg=%s'
          % (code, exit_code(code), '/secret/path' in msg, msg))
    check('终态账写失败码为 E_JOURNAL_WRITE', code == 'E_JOURNAL_WRITE', code)
    check('退出码 6', exit_code(code) == 6, exit_code(code))
    check('文案说清本次未落条可原 idem 重试', '本次未落条' in msg and '原 idem' in msg, msg)
    check('不泄漏 OSError 路径', '/secret/path' not in msg, msg)


def test_repair_legacyf_guard_and_idempotent():
    """终态账非空时 repair 拒绝迁移；清空终态账后迁移成功，连跑两次内容一致。"""
    tmp, cfg, cfg_path, ns = make_env()
    vol = cfg['volumes']['yj']['path']
    p = log = None
    try:
        p, log = start_daemon(tmp, cfg_path)
        r1 = append(ns, 'yj', '报', '甲', '皮特', 'body-A', idem='a' * 32)
        r2 = append(ns, 'yj', '报', '乙', '皮特', 'body-B', idem='b' * 32)
        p.send_signal(signal.SIGTERM); p.wait(10); log.close()
        jl = _lines(cfg['journal'])
        # 旧 F 插在两条意图之间，使故障后 I2 的 seq 由 3 位移到 2。
        i2 = json.loads(jl[1])
        forge = {'t': 'F', 'vol': 'yj', 'idem': r1['idem'], 'seq': 1,
                 'state': 'committed', '_prev': sha256_hex(jl[0]),
                 'at': '2026-01-01T00:00:00', 'why': 'legacy'}
        fraw = json.dumps(forge, ensure_ascii=False, sort_keys=True).encode('utf-8')
        i2['_prev'] = sha256_hex(fraw)
        i2raw = json.dumps(i2, ensure_ascii=False, sort_keys=True).encode('utf-8')
        _write_lines(cfg['journal'], [jl[0], fraw, i2raw])
        hp = os.path.join(os.path.dirname(vol), '.%s.卷首头.jsonl'
                          % os.path.basename(vol))
        hlast = json.loads(_lines(hp)[-1])
        hlast.update({'idem_count': 3, 'idem_head': sha256_hex(i2raw),
                      'idem_prev': sha256_hex(fraw)})
        with open(hp, 'ab') as f:
            f.write(json.dumps(hlast, ensure_ascii=False, sort_keys=True).encode('utf-8') + b'\n')
        term = {'t': 'F', 'vol': 'yj', 'idem': r2['idem'], 'seq': 3,
                'intent_sha': sha256_hex(i2raw), 'state': 'committed',
                '_prev': '', 'at': '2026-01-01T00:00:01', 'why': 'new'}
        traw = json.dumps(term, ensure_ascii=False, sort_keys=True).encode('utf-8')
        _write_lines(_terminal_path(cfg), [traw])
        _write_terminal_anchor(cfg, 1, sha256_hex(traw))
        before = open(cfg['journal'], 'rb').read()
        cmd = [sys.executable, '-B', os.path.join(HERE, 'watch_client.py'),
               'repair', '--config', cfg_path]
        r = subprocess.run(cmd, capture_output=True, text=True)
        after = open(cfg['journal'], 'rb').read()
        unchanged = after == before
        blob = r.stdout + r.stderr
        try:
            boot = json.loads(r.stdout.strip().splitlines()[-1]).get('boot')
        except (ValueError, IndexError):
            boot = '?'
        print('READ LEGACYF-GUARD rc=%d refused=%s unchanged=%s sha=%s->%s boot=%s'
              % (r.returncode, '拒绝迁移' in blob, unchanged,
                 sha256_hex(before)[:12], sha256_hex(after)[:12], boot))
        check('终态账非空 ⇒ 拒绝迁移', r.returncode == 6 and '拒绝迁移' in blob,
              blob.strip()[-180:])
        check('拒绝时账一字未动', unchanged)
        _write_lines(_terminal_path(cfg), [])      # 人工步骤：清空终态账
        r2 = subprocess.run(cmd, capture_output=True, text=True)
        h1 = sha256_hex(open(cfg['journal'], 'rb').read())
        r3 = subprocess.run(cmd, capture_output=True, text=True)
        h2 = sha256_hex(open(cfg['journal'], 'rb').read())
        print('READ LEGACYF-RERUN rc=%d,%d same=%s'
              % (r2.returncode, r3.returncode, h1 == h2))
        check('清空终态账后可迁移且 boot=ok',
              r2.returncode == 0 and json.loads(r2.stdout.strip().splitlines()[-1]
                                               ).get('boot') == 'ok', r2.returncode)
        check('连跑两次内容幂等', h1 == h2, (h1[:12], h2[:12]))
    finally:
        if p is not None and p.poll() is None:
            p.kill()
        shutil.rmtree(tmp, ignore_errors=True)


def test_terminal_last_line_lost_refused():
    """删终态账末行（aborted）且其后有已回执条：锚点/截断覆盖检查必须拒启，卷不动。"""
    tmp, cfg, cfg_path, ns = make_env()
    vol = cfg['volumes']['yj']['path']
    p = log = None
    try:
        p, log = start_daemon(tmp, cfg_path)
        append(ns, 'yj', '报', '底', '皮特', 'base')
        s0 = os.path.getsize(vol)
        p.send_signal(signal.SIGTERM); p.wait(10); log.close()
        _append_fake_intent(cfg, {
            't': 'I', 'vol': 'yj', 'idem': 'q' * 32, 'no': 902, 'line': 1,
            'line_sha256': '0' * 64, 'pre_size': s0, 'entry_sha256': '0' * 64,
            'len': 200, 'digest_after': '0' * 64, 'digest_prev': '0' * 64,
            'body_bytes': 10, 'body_sha256': sha256_hex('q'), 'at': '2026-01-01T00:00:00'})
        _boot_stats(tmp, cfg_path, vol)            # 作废 + 写 F + 锚点
        p, log = start_daemon(tmp, cfg_path)
        append(ns, 'yj', '报', 'C', '皮特', 'C-short')   # 落在 s0，比 200 短
        s1 = os.path.getsize(vol)
        p.send_signal(signal.SIGTERM); p.wait(10); log.close()
        term = _lines(_terminal_path(cfg))
        _write_lines(_terminal_path(cfg), term[:-1])     # 只删末行，锚点仍记原条数
        before = open(vol, 'rb').read()
        rc1, out1 = _boot_expect_fail(cfg_path)
        same1 = open(vol, 'rb').read() == before
        # 再把终态账与锚点整份删掉：无锚点可依，靠「截断覆盖已回执条目」兜底
        for pth in (_terminal_path(cfg), _terminal_anchor_path(cfg)):
            if os.path.exists(pth):
                os.remove(pth)
        rc2, out2 = _boot_expect_fail(cfg_path)
        same2 = open(vol, 'rb').read() == before
        print('READ TERMLOSS rc=%d,%d size=%d->%d same=%s,%s guard=%s'
              % (rc1, rc2, s1, os.path.getsize(vol), same1, same2,
                 'anchor' if '被截短' in out1 else
                 ('acked' if '已回执条目' in out2 else '?')))
        check('删末行 ⇒ 拒启', rc1 == 2 and 'E_JOURNAL_CORRUPT' in out1, out1[-160:])
        check('删末行：卷字节一字未变', same1)
        check('无锚点整份删：被截区段覆盖已回执条目 ⇒ 拒启',
              rc2 == 2 and 'E_LEDGER_INTEGRITY' in out2 and '已回执条目' in out2,
              out2[-200:])
        check('无锚点整份删：卷字节一字未变', same2)
    finally:
        if p is not None and p.poll() is None:
            p.kill()
        shutil.rmtree(tmp, ignore_errors=True)


def test_terminal_anchor_green():
    """末行 committed 被删 / 末行无换行残片 / 整份删除（安全态）三种都应仍绿。"""
    def seed_boot():
        tmp, cfg, cfg_path, ns = make_env()
        p, log = start_daemon(tmp, cfg_path)
        append(ns, 'yj', '报', '底', '皮特', 'green-base')
        p.send_signal(signal.SIGTERM); p.wait(10); log.close()
        _boot_stats(tmp, cfg_path, cfg['volumes']['yj']['path'])   # 生成 F(committed)+锚
        return tmp, cfg, cfg_path, ns

    out = {}
    for mode in ('drop-committed', 'no-newline', 'whole-file'):
        tmp, cfg, cfg_path, ns = seed_boot()
        try:
            if mode == 'drop-committed':
                term = _lines(_terminal_path(cfg))
                _write_lines(_terminal_path(cfg), term[:-1])
                os.remove(_terminal_anchor_path(cfg))   # 缓存按整份可丢处理
            elif mode == 'no-newline':
                with open(_terminal_path(cfg), 'ab') as f:
                    f.write(b'{"t":"F","seq":')       # 半条，无换行
            else:
                os.remove(_terminal_path(cfg))
            s, n, b = _boot_stats(tmp, cfg_path, cfg['volumes']['yj']['path'])
            out[mode] = (b, s, n)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    print('READ TERM-GREEN %s' % ' '.join('%s=%s/%s/%s' % (k, v[0], v[1], v[2])
                                          for k, v in out.items()))
    check('三种终态账损坏态修后仍 boot=OK',
          all(v[0] == 'OK' for v in out.values()), out)
    check('恢复不丢已回执条', all(v[2] == 1 for v in out.values()), out)


def test_terminal_open_error_code():
    """终态账打开阶段失败（EACCES）：E_JOURNAL_WRITE，文案不泄路径。"""
    tmp, cfg, cfg_path, ns = make_env()
    p = log = None
    try:
        p, log = start_daemon(tmp, cfg_path)
        append(ns, 'yj', '报', '底', '皮特', 'open-base')
        p.send_signal(signal.SIGTERM); p.wait(10); log.close(); p = None
        _boot_stats(tmp, cfg_path, cfg['volumes']['yj']['path'])   # 生成终态缓存文件
        tp = _terminal_path(cfg)
        os.chmod(tp, 0)
        rc, out = _boot_expect_fail(cfg_path)
        print('READ TERMOPEN rc=%d code=%s leak=%s'
              % (rc, 'E_JOURNAL_WRITE' in out, tp in out or tmp in out))
        check('打开失败码为 E_JOURNAL_WRITE', rc == 2 and 'E_JOURNAL_WRITE' in out,
              out.strip()[-160:])
        check('文案不泄路径', tp not in out and tmp not in out)
    finally:
        try:
            os.chmod(_terminal_path(cfg), 0o600)
        except OSError:
            pass
        if p is not None and p.poll() is None:
            p.kill()
        shutil.rmtree(tmp, ignore_errors=True)


def test_terminal_cache_loss_no_truncation():
    """硬断言：终态缓存与锚点一起删到任意前缀（含全删/末行 aborted/末行 committed），
    恢复不得截任何字节；已回执条数、卷长、卷 sha 不变，同 idem 重投仍 dup。"""
    def build():
        tmp, cfg, cfg_path, ns = make_env()
        vol = cfg['volumes']['yj']['path']
        p, log = start_daemon(tmp, cfg_path)
        r1 = append(ns, 'yj', '报', 'A', '皮特', 'body-A', idem='a' * 32)
        r2 = append(ns, 'yj', '报', 'B', '皮特', 'body-B', idem='b' * 32)
        p.send_signal(signal.SIGTERM); p.wait(10); log.close()
        _boot_stats(tmp, cfg_path, vol)                 # F(committed)×2 + 锚
        _append_fake_intent(cfg, {
            't': 'I', 'vol': 'yj', 'idem': 'z' * 32, 'no': 903, 'line': 1,
            'line_sha256': '0' * 64, 'pre_size': os.path.getsize(vol),
            'entry_sha256': '0' * 64, 'len': 100, 'digest_after': '0' * 64,
            'digest_prev': '0' * 64, 'body_bytes': 5, 'body_sha256': sha256_hex('z'),
            'at': '2026-01-01T00:00:00'})
        _boot_stats(tmp, cfg_path, vol)                 # F(aborted) + 锚
        return tmp, cfg, cfg_path, ns, r1, r2

    out = []
    for k in (0, 1, 2, 3):
        tmp, cfg, cfg_path, ns, r1, r2 = build()
        try:
            vol = cfg['volumes']['yj']['path']
            s0, n0 = _vol_stats(vol)
            sha0 = sha256_hex(open(vol, 'rb').read())
            if k == 0:
                os.remove(_terminal_path(cfg))           # 缓存与锚点一致地全删
                os.remove(_terminal_anchor_path(cfg))
            else:
                tl = _lines(_terminal_path(cfg))
                _write_lines(_terminal_path(cfg), tl[:k])
                _write_terminal_anchor(cfg, k, sha256_hex(tl[k - 1]))
            s1, n1, b = _boot_stats(tmp, cfg_path, vol)
            sha1 = sha256_hex(open(vol, 'rb').read())
            p, log = start_daemon(tmp, cfg_path)
            d1 = append(ns, 'yj', '报', 'A', '皮特', 'body-A', idem=r1['idem'])
            d2 = append(ns, 'yj', '报', 'B', '皮特', 'body-B', idem=r2['idem'])
            p.send_signal(signal.SIGTERM); p.wait(10); log.close()
            out.append((k, b, s0 == s1, n0 == n1, sha0 == sha1,
                        d1.get('dup'), d2.get('dup')))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    print('READ CACHELOSS %s'
          % ' '.join('k%d=%s/%s/%s/%s/%s,%s' % (r[0], r[1], r[2], r[3], r[4], r[5], r[6])
                     for r in out))
    check('删缓存到任意前缀后都 boot=OK', all(r[1] == 'OK' for r in out), out)
    check('卷长/条数/卷 sha 一字不变',
          all(r[2] and r[3] and r[4] for r in out), out)
    check('重投同 idem 仍 dup=true', all(r[5] is True and r[6] is True for r in out), out)


def test_anchor_middle_edit_ignored():
    """锚点只取最后一条：中段被改/变垃圾不影响判定。"""
    tmp, cfg, cfg_path, ns = make_env()
    vol = cfg['volumes']['yj']['path']
    p = log = None
    try:
        p, log = start_daemon(tmp, cfg_path)
        append(ns, 'yj', '报', '底', '皮特', 'mid-base')
        p.send_signal(signal.SIGTERM); p.wait(10); log.close(); p = None
        _boot_stats(tmp, cfg_path, vol)                 # 生成 F+锚
        good = _lines(_terminal_anchor_path(cfg))[-1]
        wrong = json.dumps({'t': 'TA', 'count': 99, 'head': 'f' * 64},
                           sort_keys=True).encode('utf-8')
        _write_lines(_terminal_anchor_path(cfg), [b'{not-json', wrong, good])
        s, n, b = _boot_stats(tmp, cfg_path, vol)
        print('READ ANCHOR-MID boot=%s size=%d entries=%d' % (b, s, n))
        check('锚点中段被改不影响判定', b == 'OK' and n == 1, (b, n))
    finally:
        if p is not None and p.poll() is None:
            p.kill()
        shutil.rmtree(tmp, ignore_errors=True)


def test_anchor_count_gt_ledger_refuses():
    """锚点条数 > 实际条数（整段截短）⇒ 拒启。"""
    tmp, cfg, cfg_path, ns = make_env()
    vol = cfg['volumes']['yj']['path']
    p = log = None
    try:
        p, log = start_daemon(tmp, cfg_path)
        append(ns, 'yj', '报', '底', '皮特', 'cnt-base')
        p.send_signal(signal.SIGTERM); p.wait(10); log.close(); p = None
        _boot_stats(tmp, cfg_path, vol)
        term = _lines(_terminal_path(cfg))
        _write_terminal_anchor(cfg, len(term) + 1, sha256_hex(term[-1]))
        rc, out = _boot_expect_fail(cfg_path)
        print('READ ANCHOR-COUNT rc=%d refused=%s' % (rc, '整段截短' in out))
        check('锚点条数 > 实际 ⇒ 拒启', rc == 2 and '整段截短' in out, out.strip()[-160:])
    finally:
        if p is not None and p.poll() is None:
            p.kill()
        shutil.rmtree(tmp, ignore_errors=True)


def test_truncate_after_reconcile():
    """红：先截断、后对账。删受害者意图行 + 删终态缓存与锚 ⇒ 覆盖检查失明；
    修后必须先对账、后截断：拒启且卷一字不变（修前会 boot=OK 并把已回执的 C 截掉）。"""
    tmp, cfg, cfg_path, ns = make_env()
    vol = cfg['volumes']['yj']['path']
    p = log = None
    try:
        p, log = start_daemon(tmp, cfg_path)
        append(ns, 'yj', '报', '底', '皮特', 'base')
        s0 = os.path.getsize(vol)
        p.send_signal(signal.SIGTERM); p.wait(10); log.close(); p = None
        _append_fake_intent(cfg, {
            't': 'I', 'vol': 'yj', 'idem': 'p' * 32, 'no': 902, 'line': 1,
            'line_sha256': '0' * 64, 'pre_size': s0, 'entry_sha256': '0' * 64,
            'len': 200, 'digest_after': '0' * 64, 'digest_prev': '0' * 64,
            'body_bytes': 10, 'body_sha256': sha256_hex('p'), 'at': '2026-01-01T00:00:00'})
        _boot_stats(tmp, cfg_path, vol)                 # P 作废 + F + 锚
        p, log = start_daemon(tmp, cfg_path)
        append(ns, 'yj', '报', 'C', '皮特', 'C-short')   # 落在 s0，比 P 的 200 短
        s1 = os.path.getsize(vol)
        p.send_signal(signal.SIGTERM); p.wait(10); log.close(); p = None
        # 复合篡改：删主账里受害者（C）的意图行 + 删终态缓存与锚 ⇒ 覆盖检查看不到 C
        _write_lines(cfg['journal'], _lines(cfg['journal'])[:-1])
        for pth in (_terminal_path(cfg), _terminal_anchor_path(cfg)):
            if os.path.exists(pth):
                os.remove(pth)
        before = open(vol, 'rb').read()
        snap0 = _snap_dir(os.path.dirname(vol))
        rc, out = _boot_expect_fail(cfg_path)
        after = open(vol, 'rb').read()
        snaps = [_snap_dir(os.path.dirname(vol))]
        rcs = [rc]
        for _ in range(2):                     # 连跑三次拒启：快照不得累积变化
            r2, _o = _boot_expect_fail(cfg_path)
            rcs.append(r2)
            snaps.append(_snap_dir(os.path.dirname(vol)))
        same_all = all(s == snap0 for s in snaps)
        names = sorted({r[0] for r in snap0} | {r[0] for s in snaps for r in s})
        diff = [n for n in names
                if [r for r in snap0 if r[0] == n] != [r for r in snaps[-1] if r[0] == n]]
        print('READ ZEROWRITE rc=%s size=%d->%d same=%s files=%d snap_same=%s diff=%s'
              % (rcs, s1, len(after), after == before, len(snap0), same_all, diff or '-'))
        check('复合篡改 ⇒ 拒启（不得先截后报）', rc == 2, out.strip()[-160:])
        check('卷一字未变（含已回执条 C-short）', after == before, (s1, len(after)))
        check('拒启＝零改动：目录清单/大小/mtime/sha 逐项全同', same_all, snaps[-1])
        check('连跑三次拒启快照不累积', all(r == 2 for r in rcs) and same_all, rcs)
    finally:
        if p is not None and p.poll() is None:
            p.kill()
        shutil.rmtree(tmp, ignore_errors=True)


def test_terminal_committed_conflict_no_truncation():
    """同源黄：F 说 committed、卷上字节已不足/不符 ⇒ 修后零字节改动拒启（修前会先截再报）。"""
    tmp, cfg, cfg_path, ns = make_env()
    vol = cfg['volumes']['yj']['path']
    p = log = None
    try:
        p, log = start_daemon(tmp, cfg_path)
        r = append(ns, 'yj', '报', 'A', '皮特', 'body-A')
        p.send_signal(signal.SIGTERM); p.wait(10); log.close(); p = None
        _boot_stats(tmp, cfg_path, vol)                  # 生成 F(committed)+锚
        cut = int(r['entry_bytes']) // 2                 # 只留半条：F 仍说 committed
        half = int(r['vol_size']) - int(r['entry_bytes']) + cut
        with open(vol, 'r+b') as f:
            f.truncate(half)
        before = open(vol, 'rb').read()
        rc, out = _boot_expect_fail(cfg_path)
        after = open(vol, 'rb').read()
        print('READ FINCONFLICT rc=%d size=%d->%d same=%s code=%s'
              % (rc, half, len(after), after == before,
                 'E_LEDGER_INTEGRITY' if 'E_LEDGER_INTEGRITY' in out else '?'))
        check('committed 与卷字节冲突 ⇒ 拒启', rc == 2 and 'E_LEDGER_INTEGRITY' in out,
              out.strip()[-200:])
        check('冲突拒启不截卷（零字节改动）', after == before, (half, len(after)))
    finally:
        if p is not None and p.poll() is None:
            p.kill()
        shutil.rmtree(tmp, ignore_errors=True)


def test_repair_rebuild_term():
    """黄：F 已 fsync、锚从未写成 ⇒ 无锚不放行；repair --rebuild-term 备份后重算可恢复。
    读数：无锚 boot 拒启 → 重建后 boot=OK、条目/卷长/sha 不变、同 idem 重投 dup=true。"""
    tmp, cfg, cfg_path, ns = make_env()
    vol = cfg['volumes']['yj']['path']
    p = log = None
    try:
        p, log = start_daemon(tmp, cfg_path)
        a = append(ns, 'yj', '报', 'A', '皮特', 'body-A', idem='a' * 32)
        append(ns, 'yj', '报', 'B', '皮特', 'body-B', idem='b' * 32)
        p.send_signal(signal.SIGTERM); p.wait(10); log.close(); p = None
        _boot_stats(tmp, cfg_path, vol)                 # F×2 + 锚
        os.remove(_terminal_anchor_path(cfg))           # 模拟首次锚写失败：有 F、无锚
        s0, n0 = _vol_stats(vol)
        sha0 = sha256_hex(open(vol, 'rb').read())
        rc1, out1 = _boot_expect_fail(cfg_path)
        r = subprocess.run(
            [sys.executable, os.path.join(HERE, 'watch_client.py'), 'repair',
             '--config', cfg_path, '--rebuild-term'],
            capture_output=True, text=True, timeout=60)
        rep = json.loads(r.stdout.strip().splitlines()[-1])
        s1, n1 = _vol_stats(vol)
        sha1 = sha256_hex(open(vol, 'rb').read())
        p, log = start_daemon(tmp, cfg_path)
        d = append(ns, 'yj', '报', 'A', '皮特', 'body-A', idem=a['idem'])
        p.send_signal(signal.SIGTERM); p.wait(10); log.close(); p = None
        rows = (rep.get('terminal_rebuild') or {}).get('rows')
        print('READ REBUILD boot0=%s rows=%s boot1=%s size=%s/%s sha_same=%s dup=%s'
              % ('refused' if rc1 == 2 else rc1, rows, rep.get('boot'),
                 s0, s1, sha0 == sha1, d.get('dup')))
        check('无锚 + 非空 ⇒ 拒启并点名 --rebuild-term',
              rc1 == 2 and '--rebuild-term' in out1, out1.strip()[-200:])
        check('repair --rebuild-term 重建缓存并自检通过',
              r.returncode == 0 and rep.get('boot') == 'ok' and rows == 2, rep)
        check('重建后条目数/卷长/卷 sha 不变',
              (s0, n0) == (s1, n1) and sha0 == sha1, (s0, s1, n0, n1, sha0 == sha1))
        check('重建后同 idem 仍 dup=true', d.get('dup') is True, d.get('dup'))
    finally:
        if p is not None and p.poll() is None:
            p.kill()
        shutil.rmtree(tmp, ignore_errors=True)


def test_plan_recheck_guards():
    """红：_apply_plans 执行前必须就地复核计划（卷长 + 待截区段哈希），且绝不扩展文件。
    三个构造：外部追加 / 外部缩短 / 区内改写 / 计划本身要扩展 ⇒ 全部拒启、卷一字不动。"""
    import watchd
    tmp, cfg, cfg_path, ns = make_env()
    vol = cfg['volumes']['yj']['path']
    try:
        with open(vol, 'wb') as f:
            f.write(b'A' * 466 + b'B' * 56)          # 规划：截到 466（实截 56 B）
        w = watchd.Writer.__new__(watchd.Writer)

        class V:
            name = 'yj'

        plan = {'pre': 466, 'from_size': 522,
                'tail_sha256': sha256_hex(b'B' * 56), 'idem': 'i' * 32}

        def probe():
            fd = os.open(vol, os.O_RDWR)
            try:
                return w._recheck_plan(V(), plan, fd)
            finally:
                os.close(fd)

        got = probe()
        with open(vol, 'ab') as f:                   # ① 外部追加 102 B
            f.write(b'C' * 102)
        c1 = m1 = ''
        try:
            probe()
        except watchd.WatchError as exc:
            c1, m1 = exc.code, exc.message
        with open(vol, 'r+b') as f:                  # ② 外部缩到 456
            f.truncate(456)
        c2 = m2 = ''
        try:
            probe()
        except watchd.WatchError as exc:
            c2, m2 = exc.code, exc.message
        with open(vol, 'r+b') as f:                  # ③ 区内 30 B 被换（卷长不变）
            f.truncate(522)
            f.seek(466)
            f.write(b'X' * 30)
        c3 = m3 = ''
        try:
            probe()
        except watchd.WatchError as exc:
            c3, m3 = exc.code, exc.message
        with open(vol, 'r+b') as f:                  # ④ 计划本身要求扩展：绝不允许
            f.truncate(466)
        c4 = m4 = ''
        fd4 = os.open(vol, os.O_RDWR)
        try:
            w._recheck_plan(V(), dict(plan, pre=466, from_size=466,
                                      tail_sha256=sha256_hex(b'')), fd4)
        except watchd.WatchError as exc:
            c4, m4 = exc.code, exc.message
        finally:
            os.close(fd4)
        print('READ RECHECK ok=%s append=%s/%s shrink=%s/%s swap=%s/%s grow=%s/%s'
              % (got == plan['tail_sha256'], c1, '实际 624' in m1,
                 c2, '实际 456' in m2, c3, '哈希已变' in m3, c4, '扩展' in m4))
        check('计划相符时复核通过并返回实截哈希', got == plan['tail_sha256'])
        check('外部追加 ⇒ E_LEDGER_INTEGRITY 且报实际大小', c1 == 'E_LEDGER_INTEGRITY'
              and '实际 624' in m1, m1)
        check('外部缩短 ⇒ E_LEDGER_INTEGRITY 且报实际大小', c2 == 'E_LEDGER_INTEGRITY'
              and '实际 456' in m2, m2)
        check('区内改写 ⇒ E_LEDGER_INTEGRITY（哈希已变）', c3 == 'E_LEDGER_INTEGRITY'
              and '哈希已变' in m3, m3)
        check('需要扩展的 ftruncate ⇒ 拒启', c4 == 'E_LEDGER_INTEGRITY' and '扩展' in m4, m4)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_rebuild_term_backup_unique():
    """黄：同秒两次 repair --rebuild-term 不得覆盖首份原始备份。"""
    import watchd
    tmp, cfg, cfg_path, ns = make_env()
    p = log = None
    try:
        p, log = start_daemon(tmp, cfg_path)
        append(ns, 'yj', '报', 'A', '皮特', 'body-A')
        append(ns, 'yj', '报', 'B', '皮特', 'body-B')
        p.send_signal(signal.SIGTERM); p.wait(10); log.close(); p = None
        _boot_stats(tmp, cfg_path, cfg['volumes']['yj']['path'])
        tp = _terminal_path(cfg)
        orig = open(tp, 'rb').read()
        real = watchd.time.strftime
        watchd.time.strftime = lambda fmt, *a: (
            '20260101_000000' if fmt == '%Y%m%d_%H%M%S' else real(fmt, *a))
        try:
            r1 = watchd.repair_config(cfg_path, rebuild_term=True)
            r2 = watchd.repair_config(cfg_path, rebuild_term=True)
        finally:
            watchd.time.strftime = real
        d = os.path.dirname(tp)
        baks = sorted(n for n in os.listdir(d) if n.startswith('.值守端.终态账.jsonl.bak.'))
        first_ok = [n for n in baks if open(os.path.join(d, n), 'rb').read() == orig]
        print('READ BAKUNIQ n=%d names=%s orig_kept=%s runs=%s,%s'
              % (len(baks), baks, bool(first_ok),
                 r1['terminal_rebuild']['cleared'].get('terminal', {}).get('backup'),
                 r2['terminal_rebuild']['cleared'].get('terminal', {}).get('backup')))
        check('同秒两次重建产生两份不同备份', len(baks) >= 2, baks)
        check('首份原始字节未被覆盖', bool(first_ok), baks)
    finally:
        if p is not None and p.poll() is None:
            p.kill()
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    tmp, cfg, cfg_path, ns = make_env()
    yj, demo = cfg['volumes']['yj']['path'], cfg['volumes']['demo']['path']
    p, log = start_daemon(tmp, cfg_path)
    try:
        # 1. 无号卷：收一条写一条
        r1 = append(ns, 'demo', '报', '第一条', '皮特', 'hello')
        check('回执 ok/fsync', r1['ok'] and r1['fsync'] is True)
        check('无号卷 no=null', r1['no'] is None)
        first = open(demo, 'rb').read()
        check('回执 vol_size=盘上大小', r1['vol_size'] == len(first), (r1['vol_size'], len(first)))
        check('回执 entry_sha=盘上字节',
              sha256_hex(first[:r1['entry_bytes']]) == r1['entry_sha256'])
        check('回执 line=条头实际行号',
              head_line(demo, '[20') == r1['line'], (head_line(demo, '[20'), r1['line']))

        # 2. 幂等：同 idem 不产生第二条
        key = 'k' * 32
        a = append(ns, 'demo', '报', '幂等', '皮特', 'same', idem=key)
        b = append(ns, 'demo', '报', '幂等', '皮特', 'same', idem=key)
        check('重复投递 dup=true', b.get('dup') is True)
        check('重复投递不增行', os.path.getsize(demo) == b['vol_size'])

        # 3. 号卷：条号从 1 起、行号对齐
        y1 = append(ns, 'yj', '报', '号卷一', '皮特', 'body-1')
        check('号卷条号=1', y1['no'] == 1, y1.get('no'))
        check('号卷行号=实际行号', head_line(yj, '[#1]') == y1['line'],
              (head_line(yj, '[#1]'), y1['line']))
        check('号卷闸被调用', os.path.exists(os.path.join(tmp, 'gate.called')))

        # 4. 附件：超 4 KB 转附件，条目留摘要
        big = 'x' * 5000
        ya = append(ns, 'yj', '报', '大正文', '皮特', big, summary='摘要在此')
        check('超限转附件', ya.get('attachment') is not None)
        att = ya['attachment']
        apath = os.path.join(os.path.dirname(yj), att['path'])
        check('附件已落盘', os.path.exists(apath))
        check('附件哈希相符', sha256_hex(open(apath, 'rb').read()) == att['sha256'])
        text = open(yj, encoding='utf-8').read()
        check('条目含附件引用', '[附件=%s sha256=%s bytes=%d]' % (
            att['path'], att['sha256'], att['bytes']) in text)
        check('条目正文是摘要', '摘要在此' in text)
        os.unlink(apath)
        check('附件缺失条目仍可读', '摘要在此' in open(yj, encoding='utf-8').read())

        # 5. 发票：reserve → append 用票；未用票不会被复用
        t = wc.request(ns, {'op': 'reserve', 'volume': 'yj', 'author': '皮特',
                            'title': '预留'})
        yt = append(ns, 'yj', '报', '凭票', '皮特', 'ticket-body', ticket=t['ticket'])
        check('凭票落条用票号', yt['no'] == t['ticket'], (yt['no'], t['ticket']))
        t2 = wc.request(ns, {'op': 'reserve', 'volume': 'yj', 'author': '皮特',
                             'title': '弃票'})
        y2 = append(ns, 'yj', '报', '跳票', '皮特', 'skip-body')
        check('未用票跳号不复用', y2['no'] == t2['ticket'] + 1,
              (y2['no'], t2['ticket']))

        # 6. stat / tail
        st = wc.request(ns, {'op': 'stat', 'volume': 'yj'})
        check('stat 大小一致', st['vol_size'] == os.path.getsize(yj))
        tl = wc.request(ns, {'op': 'tail', 'volume': 'yj', 'bytes': 128})
        check('tail 哈希一致', tl['sha256'] == sha256_hex(open(yj, 'rb').read()[-128:]))

        # 6b. G4：>PIPE_BUF（macOS 512）的条目仍走追加，不改 inode
        ino = os.stat(demo).st_ino
        rg = append(ns, 'demo', '报', '大条目', '皮特', 'y' * 2000)
        check('G4 追加不改 inode', os.stat(demo).st_ino == ino)
        check('G4 回执大小相符', rg['vol_size'] == os.path.getsize(demo))

        # 6c. 卷指纹链连续
        check('卷指纹逐条可续', ya['vol_digest_prev'] == y1['vol_digest'],
              (y1['vol_digest'], ya['vol_digest_prev']))

        # 6d. 明确拒绝码：缺 summary / 旧快照
        try:
            append(ns, 'yj', '报', '超限无摘要', '皮特', 'z' * 5000)
            check('缺 summary 被拒', False)
        except WatchError as exc:
            check('缺 summary 被拒', exc.code == 'E_NEED_SUMMARY', exc.code)
        try:
            append(ns, 'demo', '报', '旧快照', '皮特', 'stale',
                   base_digest='sha256:' + '0' * 64)
            check('旧快照被拒', False)
        except WatchError as exc:
            check('旧快照被拒', exc.code == 'E_STALE', exc.code)

        # 6e. 卷首头 sidecar：读时取最后一条
        hp = os.path.join(os.path.dirname(yj), '.%s.卷首头.jsonl' % os.path.basename(yj))
        recs = [json.loads(x) for x in open(hp, encoding='utf-8') if x.strip()]
        check('卷首头为追加记录', len(recs) >= 2, len(recs))
        check('卷首头末条与卷一致',
              recs[-1]['vol_size'] == os.path.getsize(yj)
              and recs[-1]['last_no'] == y2['no'])

        # 7. 100 并发（常态目标）：每条都回执、条号/行号唯一
        results, errors = [], []

        def worker(i):
            try:
                results.append(append(ns, 'demo', '报', '并发%d' % i, '皮特', 'c%d' % i))
            except Exception as exc:                 # noqa: BLE001
                errors.append(exc)

        ths = [threading.Thread(target=worker, args=(i,)) for i in range(100)]
        for th in ths:
            th.start()
        for th in ths:
            th.join(30)
        check('100 并发无错误', not errors, errors[:2])
        check('100 并发全回执', len(results) == 100, len(results))
        check('100 并发行号唯一', len({r['line'] for r in results}) == 100)
        check('卷尾无半行', open(demo, 'rb').read().endswith(b'\n'))

        # 8. 第二实例起不来（双锁）：同配置走额外锁；去掉 lock_file 走根目录锁
        def try_second(cfg_file, tag):
            log2 = os.path.join(tmp, 'second-%s.log' % tag)
            p2 = subprocess.Popen([sys.executable, WATCHD, '--config', cfg_file],
                                  stdout=open(log2, 'wb'), stderr=subprocess.STDOUT)
            try:
                rc = p2.wait(10)
            except subprocess.TimeoutExpired:
                p2.kill()
                rc = 0
            txt = open(log2, encoding='utf-8', errors='replace').read()
            return rc, txt

        rc2, txt2 = try_second(cfg_path, 'both')
        check('第二实例（额外锁）被挡且报 E_ALREADY_RUNNING',
              rc2 == 2 and 'E_ALREADY_RUNNING' in txt2, (rc2, txt2.strip()[-120:]))
        check('被挡后第一实例仍可服务', wc.request(ns, {'op': 'ping'})['ok'])
        cfg_no_lock = dict(cfg)
        cfg_no_lock.pop('lock_file', None)
        cfg_no_lock['socket'] = os.path.join(tmp, 'second.sock')
        cfg_no_lock['journal'] = os.path.join(tmp, 'second.idem.jsonl')
        cfg_no_lock['repair_journal'] = os.path.join(tmp, 'second.repair.jsonl')
        cfg_no_lock_path = os.path.join(tmp, 'watchd-nolock.json')
        with open(cfg_no_lock_path, 'w', encoding='utf-8') as f:
            json.dump(cfg_no_lock, f, ensure_ascii=False)
        rc3, txt3 = try_second(cfg_no_lock_path, 'root')
        check('第二实例（仅根目录锁）也被挡',
              rc3 == 2 and 'E_ALREADY_RUNNING' in txt3, (rc3, txt3.strip()[-120:]))
        check('两次被挡后第一实例仍可服务', wc.request(ns, {'op': 'ping'})['ok'])

        # 9. kill -9 → 重启 → 续写不撞号、旧字节不动
        before = open(yj, 'rb').read()
        last = append(ns, 'yj', '报', '死前', '皮特', 'before-kill')
        size_before = os.path.getsize(yj)
        print('READ KILL9 pre no=%s size=%s' % (last['no'], size_before))
        p.send_signal(signal.SIGKILL)
        p.wait()
        p, log = start_daemon(tmp, cfg_path)
        after = append(ns, 'yj', '报', '重启后', '皮特', 'after-restart')
        now = open(yj, 'rb').read()
        heads = re.findall(r'^\[#(\d+)\]', now.decode('utf-8'), re.M)
        print('READ KILL9 post no=%s size=%s prefix_ok=%s heads_unique=%s'
              % (after['no'], len(now), now.startswith(before),
                 len(heads) == len(set(heads))))
        check('重启后条号递增', after['no'] == last['no'] + 1,
              (after['no'], last['no']))
        check('旧字节未改', now.startswith(before))
        check('重启后无重号', len(heads) == len(set(heads)), heads)
        check('重启后卷尾完整', now.endswith(b'---\n'))

        # 10. 死前预留的票，重启后不得被复用
        t3 = wc.request(ns, {'op': 'reserve', 'volume': 'yj', 'author': '皮特',
                             'title': '死前留票'})
        p.send_signal(signal.SIGKILL)
        p.wait()
        p, log = start_daemon(tmp, cfg_path)
        after2 = append(ns, 'yj', '报', '票后重启', '皮特', 'after-ticket')
        print('READ KILL9 ticket=%s next_no=%s' % (t3['ticket'], after2['no']))
        check('死前票号不被复用', after2['no'] == t3['ticket'] + 1,
              (after2['no'], t3['ticket']))
    finally:
        try:
            p.send_signal(signal.SIGTERM)
            p.wait(10)
        except Exception:                            # noqa: BLE001
            p.kill()
        log.close()

    test_journal_corruption()
    test_refuse_start_zero_touch()
    test_root_swap()
    test_append_raw()
    test_append_raw_no_pad()
    test_gate_state_444()
    test_gate_seal_failure_repair()
    test_repair_stale_external_change()
    test_repair_old_prefix()
    test_repair_retry_same_idem()
    test_refresh_head()
    test_refresh_head_legacy_pointer()
    test_new_head_576()
    test_refresh_head_reg_mismatch()
    test_refresh_head_replace()
    test_refresh_head_unknown()
    test_refresh_head_sha()
    test_client_idem_reuse()
    test_idem_conflict()
    test_journal_complete_tail_loss()
    test_client_idem_across_processes()
    test_cli_idem_concurrent()
    test_cli_idem_8way()
    test_cli_idem_corrupt_claim()
    test_repair()
    test_recovery_finalize_chain()
    test_attachment_mkdir_fsync()
    test_attachment_missing_dir()
    test_tail_loss_repeatable()
    test_deleted_intent_refused()
    test_forged_abort_not_masking()
    test_repair_legacy_f()
    test_truncated_only_intent_self_heal()
    test_journal_write_error_code()
    test_repair_legacyf_guard_and_idempotent()
    test_terminal_last_line_lost_refused()
    test_terminal_anchor_green()
    test_terminal_open_error_code()
    test_terminal_cache_loss_no_truncation()
    test_anchor_middle_edit_ignored()
    test_anchor_count_gt_ledger_refuses()
    test_truncate_after_reconcile()
    test_terminal_committed_conflict_no_truncation()
    test_repair_rebuild_term()
    test_plan_recheck_guards()
    test_rebuild_term_backup_unique()

    if FAIL:
        print('\n%d 项 FAIL：%s' % (len(FAIL), '、'.join(FAIL)))
        print('现场保留：%s' % tmp)
        return 1
    shutil.rmtree(tmp, ignore_errors=True)
    print('\n全部通过')
    return 0


if __name__ == '__main__':
    sys.exit(main())
