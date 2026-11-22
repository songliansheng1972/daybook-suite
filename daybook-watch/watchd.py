#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: MIT
"""daybook 值守端（v2）· 唯一写者
daybook watch daemon (v2) · the single writer
================================================
本进程是**唯一**能写配置卷的进程：启动即双持锁（safeio 根目录锁 + 配置的额外锁），
终身不放；所有写请求经一个有界队列交给唯一 writer 线程串行执行。

三条硬约束（规格 v2）：
  1. 每请求要么回执、要么明确拒绝码；不静默丢、不留半行（服务态）。
  2. ack = 条目字节已 fsync 到卷；回执含条号、卷内行号、行/条 sha256、卷大小、卷指纹。
  3. 写入字节与现有落条器/append_one 一致；卷仍是纯文本 append-only。

辅助件（均可丢、可重建，不入卷形）：
  .值守端.幂等账.jsonl   意图/票，append-only + fsync
  .值守端.修复账.jsonl   恢复截尾留痕，append-only + fsync
  .<卷名>.卷首头.jsonl   卷首头追加记录，读时取最后一条
"""
import argparse
import contextlib
import fcntl
import hashlib
import hmac
import importlib.util
import json
import os
import queue
import re
import shutil
import tempfile
import signal
import socket
import socketserver
import sys
import threading
import time
import traceback
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..', 'daybook'))
import safeio  # noqa: E402

from watch_proto import (  # noqa: E402
    DEFAULT_MAX_BODY, DEFAULT_MAX_ENTRY, DEFAULT_QUEUE_MAX, MAX_FRAME, PROTO_V,
    HEAD_RE, IDEM_RE, WatchError, chain_digest, decode_frame, encode_frame, err,
    ok, sha256_hex,
)

HEAD_BUDGET = 576       # 新卷初始化卷首定长（字节）；老卷既有 411/412 头不迁移
LEGACY_HEAD = [
    '==== QJ-HEAD-BEGIN · 卷首头派生区 · 勿手改（重刷：python3 工具/刷卷首.py）====',
    '项目：%s　起 %s',
    '最后更新：-（卷尾 #-）　｜　条目头 0（有号 0 · 无号 0）',
    '号域 #0..#0（唯一 0 · 断 0 · 重 0 组）　｜　卷身 %d 行 / %d B',
    '通读：①卷首 ②传令 --mine 〈我〉 ③决策条 ④近况 ⑤索引（…_条目索引.tsv）',
    '==== QJ-HEAD-END ====',
]


def _empty_head_bytes(name):
    """新卷（0 条）的定长卷首：6 行、正好 HEAD_BUDGET 字节。
    卷身行数/字节按最终字节实测（split('\\n') 口径 / len），不是预算回声。"""
    date = time.strftime('%Y-%m-%d')
    nlines = nbytes = 0
    for _ in range(4):
        lines = [
            LEGACY_HEAD[0],
            LEGACY_HEAD[1] % (name, date),
            LEGACY_HEAD[2],
            LEGACY_HEAD[3] % (nlines, nbytes),
            LEGACY_HEAD[4],
            LEGACY_HEAD[5],
        ]
        base = ('\n'.join(lines) + '\n').encode('utf-8')
        pad = HEAD_BUDGET - len(base)
        if pad < 0:
            raise WatchError('E_INTERNAL',
                             '空卷卷首 %d B 超预算 %d B' % (len(base), HEAD_BUDGET))
        blk = ('\n'.join(lines[:-1] + [lines[-1] + '=' * pad]) + '\n').encode('utf-8')
        got = (len(blk.split(b'\n')), len(blk))
        if got == (nlines, nbytes) and len(blk) == HEAD_BUDGET:
            return blk
        nlines, nbytes = got
    raise WatchError('E_INTERNAL', '空卷卷首未收敛')


# ── 配置与工具 ────────────────────────────────────────────────────────
def load_config(path):
    with open(path, encoding='utf-8') as f:
        cfg = json.load(f)
    vols = {}
    for name, spec in (cfg.get('volumes') or {}).items():
        if isinstance(spec, str):
            spec = {'path': spec}
        p = os.path.abspath(os.path.expanduser(spec['path']))
        vols[name] = {'path': p, 'numbered': bool(spec.get('numbered'))}
    if not vols:
        raise WatchError('E_INTERNAL', '配置没有卷')
    cfg['volumes'] = vols
    cfg.setdefault('max_body', DEFAULT_MAX_BODY)
    cfg.setdefault('max_entry', DEFAULT_MAX_ENTRY)
    cfg.setdefault('queue_max', DEFAULT_QUEUE_MAX)
    cfg.setdefault('group_window_ms', 0)
    if not cfg.get('socket') and not cfg.get('listen'):
        raise WatchError('E_INTERNAL', '配置须给 socket 或 listen')
    if not cfg.get('token') and not cfg.get('token_file'):
        raise WatchError('E_INTERNAL', '配置须给 token 或 token_file')
    if cfg.get('gate_module'):
        cfg['gate_module'] = os.path.abspath(os.path.expanduser(cfg['gate_module']))
    if cfg.get('gate_state'):
        gs = os.path.expanduser(str(cfg['gate_state']))
        if not os.path.isabs(gs):
            gs = os.path.join(os.path.dirname(os.path.abspath(path)), gs)
        cfg['gate_state'] = os.path.abspath(gs)
    if (cfg.get('gate_module') and any(bool(s.get('numbered')) for s in vols.values())
            and not cfg.get('gate_state')):
        raise WatchError('E_CONFIG', '号卷 + gate_module 必须配置 gate_state（不许半接线）')
    first_dir = os.path.dirname(next(iter(vols.values()))['path'])
    cfg.setdefault('journal', os.path.join(first_dir, '.值守端.幂等账.jsonl'))
    cfg.setdefault('terminal', os.path.join(first_dir, '.值守端.终态账.jsonl'))
    cfg.setdefault('terminal_anchor',
                   os.path.join(first_dir, '.值守端.终态账.锚.jsonl'))
    cfg.setdefault('repair_journal', os.path.join(first_dir, '.值守端.修复账.jsonl'))
    return cfg


def read_token(cfg):
    if cfg.get('token'):
        return str(cfg['token'])
    with open(os.path.expanduser(cfg['token_file']), encoding='utf-8') as f:
        return f.read().strip()


class Journal:
    """append-only + 逐条 fsync 的 JSONL。"""

    def __init__(self, path):
        self.path = path
        self.dir = os.path.dirname(path)
        if self.dir:
            os.makedirs(self.dir, exist_ok=True)
        # 只打开已有文件：缺失不 O_CREAT。拒启路径必须零改动（含目录项），
        # 新文件只在真正要写时由 _ensure_fd 创建。
        # Open existing only; never create here so a refused startup writes nothing.
        try:
            self.fd = os.open(path, os.O_RDWR | os.O_APPEND)
        except FileNotFoundError:
            self.fd = None

    def _ensure_fd(self):
        if self.fd is not None:
            return self.fd
        self.fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
        _fsync_dir(self.dir or '.')   # 目录项落盘：掉电后「账整份消失」的概率面
        return self.fd

    def append(self, rec):
        raw = json.dumps(rec, ensure_ascii=False, sort_keys=True).encode('utf-8')
        self.append_raw(raw)

    def append_raw(self, raw):
        fd = self._ensure_fd()
        os.write(fd, raw + b'\n')
        os.fsync(fd)

    def close(self):
        if self.fd is None:
            return
        try:
            os.close(self.fd)
        except OSError:
            pass
        self.fd = None


class TerminalJournal(Journal):
    """终态账（**派生缓存**，不是出证物）：F 记录独立成账，不占幂等账的行号空间。
    Terminal ledger: a derived cache, not evidence. F records live in their own file so the
    intent journal's line space never shifts; losing them only costs a recompute.
    ★ 每行带 `_prev` 链；每条 F 用 `seq` + `intent_sha` 与意图行绑定，读时双验。"""

    def __init__(self, path):
        super().__init__(path)
        self.head = ''
        self.count = 0

    def append_f(self, rec):
        rec = dict(rec)
        rec['_prev'] = self.head
        raw = json.dumps(rec, ensure_ascii=False, sort_keys=True).encode('utf-8')
        self.append_raw(raw)
        self.head = sha256_hex(raw)
        self.count += 1


def _uniq_backup(base):
    """备份名唯一化：首份原始字节永不被后来的同秒备份覆盖（加 -1、-2… 后缀）。
    Make backup names unique so a second run in the same second can never overwrite the
    first snapshot of the original bytes."""
    if not os.path.exists(base):
        return base
    i = 1
    while os.path.exists('%s-%d' % (base, i)):
        i += 1
    return '%s-%d' % (base, i)


def _fsync_dir(path):
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _read_fd(fd):
    """按 offset 读完一个已打开句柄（pread），不按路径重开。
    Read a whole already-open handle by offset (pread); never reopen by path."""
    st = os.fstat(fd)
    off, chunks = 0, []
    while off < st.st_size:
        blk = os.pread(fd, min(1 << 20, st.st_size - off), off)
        if not blk:
            break
        chunks.append(blk)
        off += len(blk)
    return b''.join(chunks)


def _now_str(numbered):
    return time.strftime('%Y-%m-%d %H:%M' if numbered else '%Y-%m-%d %H:%M:%S')


def _now_iso():
    return datetime.now().astimezone().isoformat(timespec='milliseconds')


def _slug(title):
    s = re.sub(r'[^\w\u4e00-\u9fff-]+', '_', title or 'att', flags=re.UNICODE)
    return (s.strip('_') or 'att')[:24]


class Volume:
    def __init__(self, name, path, numbered):
        self.name = name
        self.path = path
        self.dir = os.path.dirname(path)
        self.numbered = numbered
        self.root = None
        self.lr = None
        self.rel = None
        self.size = 0
        self.total_nl = 0
        self.total_entries = 0
        self.numbered_entries = 0
        self.min_no = 0
        self.max_no = 0
        self.last_no = 0
        self.last_time = ''
        self.last_byte_nl = True
        self.digest = sha256_hex(b'')
        self.legacy_block_sha = None
        self.head_len = None            # 值守端自己初始化卷首时写下的长度（登记值）
        self.head_sha = None            # 登记卷首前 head_len 字节的 sha256（刷首后自更新）
        self.header_path = os.path.join(
            self.dir, '.%s.卷首头.jsonl' % os.path.basename(self.path))
        self.header_fd = None
        self.header_prev = ''
        self.header_seq = 0
        self.header_last = None
        self.tickets = {}
        self.fatal = None
        self.fatal_code = 'E_SELFCHECK'   # 停机原因对应的码：换根报 E_ROOT_REPLACED，别报成自检
        self.fd = None                  # 卷文件持久 fd：写后自检/读尾/复核一律走它


# ── 离线修复（watch_client.py repair）────────────────────────────────
def _migrate_legacy_f(cfg, jp, lines, recs, stamp, before_b, before_n):
    """把旧版写进幂等账的 `t='F'` 行迁出，并重排 `_prev` 链、追加修正后的卷首锚点。
    F 只是终态记忆，可从意图 + 卷上字节重算，故「删掉 F 行」是可判定的安全修复。
    ★ 守卫：终态缓存非空时拒绝迁移——迁移会让意图行号整体位移，既有 F 的 seq 绑定失效。
    Drop legacy F rows from the intent journal (they stole intent line slots), re-chain what
    remains, then append corrected header anchors. Refuse when the terminal cache is already
    non-empty: shifting line numbers would break every existing `seq` binding."""
    tp = cfg.get('terminal')
    if tp and os.path.exists(tp) and os.path.getsize(tp) > 0:
        return None, (
            '幂等账含旧版 F 行，但终态缓存非空：迁移会使意图行号整体位移、'
            '已有 F 的 seq/intent_sha 绑定失效，故拒绝迁移，账未改动。'
            '终态账只是派生缓存：先执行 watch_client.py repair --rebuild-term'
            '（备份现有终态账 %s 与其锚点后重建），或从备份恢复幂等账后重启。' % tp)
    if any('_prev' in rec for rec in recs):
        kept, prev = [], ''
        for raw, rec in zip(lines, recs):
            if rec.get('t') == 'F':
                continue
            rec = dict(rec)
            rec['_prev'] = prev
            raw = json.dumps(rec, ensure_ascii=False, sort_keys=True).encode('utf-8')
            kept.append(raw)
            prev = sha256_hex(raw)
    else:
        kept = [raw for raw, rec in zip(lines, recs) if rec.get('t') != 'F']
    data_new = b''.join(r + b'\n' for r in kept)
    bak = '%s.bak.%s.legacyF' % (jp, stamp)
    shutil.copyfile(jp, bak)
    _fsync_dir(os.path.dirname(jp) or '.')
    tmp = '%s.tmp.%s' % (jp, stamp)
    with open(tmp, 'wb') as f:
        f.write(data_new)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, jp)
    _fsync_dir(os.path.dirname(jp) or '.')
    head = sha256_hex(kept[-1]) if kept else ''
    prev = sha256_hex(kept[-2]) if len(kept) >= 2 else ''
    for spec in cfg['volumes'].values():
        vsdir = os.path.dirname(spec['path'])
        hp = os.path.join(vsdir, '.%s.卷首头.jsonl' % os.path.basename(spec['path']))
        if not os.path.exists(hp):
            continue
        last = None
        with open(hp, 'rb') as f:
            for raw in f.read().split(b'\n'):
                if not raw.strip():
                    continue
                try:
                    last = json.loads(raw)
                except ValueError:
                    continue
        if not last or 'idem_count' not in last:
            continue
        last = dict(last)
        last.update({'idem_count': len(kept), 'idem_head': head, 'idem_prev': prev,
                     'at': _now_iso(),
                     'note': 'repair: legacy t=F moved out of intent journal'})
        raw = json.dumps(last, ensure_ascii=False, sort_keys=True).encode('utf-8')
        fd = os.open(hp, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            os.write(fd, raw + b'\n')
            os.fsync(fd)
        finally:
            os.close(fd)
        _fsync_dir(vsdir)
    return {'before_bytes': before_b, 'after_bytes': len(data_new),
            'before_lines': before_n, 'after_lines': len(kept),
            'legacy_f_moved': len(lines) - len(kept), 'backup': bak}, None


def repair_config(path, rebuild_term=False):
    """只做可判定的安全修复；判不出一律不修、只报。返回报告，由客户端打印 JSON。
    Only provably safe repairs; anything undecidable is reported, never touched.
    ★ 修复前先备份整本坏账与**本段**卷尾；修复后跑一次启动自检并把前后字节/条数打出来。
    ★ `rebuild_term`：终态缓存是派生缓存（不是出证物）。备份现有终态账与锚后清空，
      启动自检会按主账意图 + 卷上字节逐条重算 F，并报出重建条数。
      rebuild_term: the terminal ledger is a derived cache; back it up, clear it, then let the
      startup self-check recompute every F from intent journal + on-volume bytes."""
    cfg = load_config(path)
    stamp = time.strftime('%Y%m%d_%H%M%S')
    report = {'journal': None, 'volumes': {}, 'unrepairable': [], 'boot': None}
    roots = {}
    try:
        for name, spec in cfg['volumes'].items():
            os.makedirs(os.path.dirname(spec['path']), exist_ok=True)
            rt = safeio.Root._from_dir_path(os.path.dirname(spec['path']), 'repair')
            if rt.dev_ino not in roots:
                try:
                    roots[rt.dev_ino] = (rt, rt.lock(timeout=0))
                except TimeoutError:
                    rt.close()
                    raise WatchError('E_ALREADY_RUNNING',
                                     '账本根已被占用：%s——请先停值守端再修' % spec['path'])
            else:
                rt.close()
        # 0) 重建终态缓存：备份后清空终态账与锚，交由启动自检重算（勿在只读的 repair 里猜）
        if rebuild_term:
            backups = {}
            for key in ('terminal', 'terminal_anchor'):
                fp = cfg.get(key)
                if not fp or not os.path.exists(fp):
                    continue
                bak = _uniq_backup('%s.bak.%s' % (fp, stamp))
                shutil.copyfile(fp, bak)
                _fsync_dir(os.path.dirname(fp) or '.')
                fd = os.open(fp, os.O_RDWR)
                try:
                    os.ftruncate(fd, 0)
                    os.fsync(fd)
                finally:
                    os.close(fd)
                backups[key] = {'path': fp, 'backup': bak}
            report['terminal_rebuild'] = {'cleared': backups, 'rows': 0}
        # 1) 幂等账：只截「无换行且解析不了」的尾残片
        jp = cfg['journal']
        if os.path.exists(jp):
            with open(jp, 'rb') as f:
                data = f.read()
            before_b, before_n = len(data), data.count(b'\n')
            cut = 0
            if data and not data.endswith(b'\n'):
                tail = data.rsplit(b'\n', 1)[1]
                try:
                    json.loads(tail)
                except (ValueError, TypeError):
                    cut = len(data) - len(tail)
            if cut:
                bak = '%s.bak.%s' % (jp, stamp)
                shutil.copyfile(jp, bak)
                _fsync_dir(os.path.dirname(jp) or '.')
                fd = os.open(jp, os.O_RDWR)
                try:
                    os.ftruncate(fd, cut)
                    os.fsync(fd)
                finally:
                    os.close(fd)
                data = data[:cut]
                report['journal'] = {'before_bytes': before_b, 'after_bytes': cut,
                                     'before_lines': before_n,
                                     'after_lines': data.count(b'\n'), 'backup': bak}
            # 严格校验（不修中段坏行/链断）：坏了只报，交人核对
            lines = data.split(b'\n')
            if lines and lines[-1] == b'':
                lines.pop()
            prev, chained, bad = '', False, None
            for i, raw in enumerate(lines, 1):
                try:
                    rec = json.loads(raw)
                except (ValueError, TypeError):
                    bad = (i, 'JSON 解析失败')
                    break
                if not isinstance(rec, dict):
                    bad = (i, '不是 JSON 对象')
                    break
                if '_prev' in rec:
                    if rec['_prev'] != prev:
                        bad = (i, '链头不符')
                        break
                    chained = True
                elif chained:
                    bad = (i, '旧格式混入链式记录之后')
                    break
                prev = sha256_hex(raw)
            if bad:
                report['unrepairable'].append(
                    '账本 %s 第 %d 行：%s——疑似外部改动，需人工核对后再修' % (jp, bad[0], bad[1]))
            elif any(json.loads(r).get('t') == 'F' for r in lines):
                # 1b) 旧版把 t='F' 终态写进幂等账，占了意图的行号空间（锚点必错位）。
                #     其余行已严格过链校验 ⇒ 把 F 行迁出并重排 _prev，属可判定的安全修复。
                row, err = _migrate_legacy_f(
                    cfg, jp, lines, [json.loads(r) for r in lines], stamp,
                    before_b, before_n)
                if err:
                    report['unrepairable'].append(err)
                    report['journal'] = {'before_bytes': before_b, 'after_bytes': before_b,
                                         'before_lines': before_n, 'after_lines': before_n,
                                         'backup': None, 'legacy_f_refused': True}
                else:
                    report['journal'] = row
            elif report['journal'] is None:
                report['journal'] = {'before_bytes': before_b, 'after_bytes': len(data),
                                     'before_lines': before_n,
                                     'after_lines': data.count(b'\n'), 'backup': None}
        # 2) 卷尾：只截「没有终止行」的残片，且必须至少有一条完整条目
        for name, spec in cfg['volumes'].items():
            vp = spec['path']
            if not os.path.exists(vp):
                continue
            with open(vp, 'rb') as f:
                data = f.read()
            term = b'---\n' if spec['numbered'] else b'\n\n'
            if not data or data.endswith(term):
                continue
            idx = data.rfind(term)
            if idx < 0:                       # 连一条完整条目都没有：判不出，不修
                report['unrepairable'].append(
                    '卷 %s 尾残片 %d B 且找不到完整条界——判不出，不修' % (name, len(data)))
                continue
            boundary = idx + len(term)
            bak = '%s.tail.%s' % (vp, stamp)
            with open(bak, 'wb') as f:
                f.write(data[boundary:])
            _fsync_dir(os.path.dirname(vp) or '.')
            fd = os.open(vp, os.O_RDWR)
            try:
                os.ftruncate(fd, boundary)
                os.fsync(fd)
            finally:
                os.close(fd)
            report['volumes'][name] = {'before_bytes': len(data), 'after_bytes': boundary,
                                       'cut_bytes': len(data) - boundary, 'backup': bak}
    finally:
        for rt, lr in roots.values():
            with contextlib.suppress(Exception):
                lr.release()
            with contextlib.suppress(Exception):
                rt.close()
    # 3) 修完跑一次启动自检（只读判定为主；不落条目）
    w = Writer(cfg)
    try:
        w._startup()
        report['boot'] = 'ok'
    except WatchError as exc:
        report['boot'] = exc.code
        report['unrepairable'].append('%s: %s' % (exc.code, exc))
    finally:
        with contextlib.suppress(Exception):
            w._shutdown()
    if report.get('terminal_rebuild') is not None:
        report['terminal_rebuild']['rows'] = int(getattr(w.terminal, 'count', 0) or 0)
        sys.stderr.write('⚠ 终态缓存已重建：%d 条 F（按主账意图+卷上字节重算）\n'
                         % report['terminal_rebuild']['rows'])
    for item in report['unrepairable']:
        sys.stderr.write('✗ %s\n' % item)
    if report['journal'] and report['journal'].get('backup'):
        sys.stderr.write('⚠ 账本已修：%d B/%d 行 → %d B/%d 行（备份 %s）\n'
                         % (report['journal']['before_bytes'], report['journal']['before_lines'],
                            report['journal']['after_bytes'], report['journal']['after_lines'],
                            report['journal']['backup']))
    for name, row in report['volumes'].items():
        sys.stderr.write('⚠ 卷 %s 已修：%d B → %d B（截去 %d B，备份 %s）\n'
                         % (name, row['before_bytes'], row['after_bytes'],
                            row['cut_bytes'], row['backup']))
    return report


# ── writer ────────────────────────────────────────────────────────────
class _GateStateFailure(Exception):
    def __init__(self, message, committed, detail=None):
        self.committed = bool(committed)
        self.detail = detail or {}
        super().__init__(message)


class Writer(threading.Thread):
    def __init__(self, cfg):
        super().__init__(name='watchd-writer', daemon=True)
        self.cfg = cfg
        self.q = queue.Queue(maxsize=cfg['queue_max'])
        self.ready = threading.Event()
        self.start_error = None
        self.volumes = {}
        self.receipts = {}
        self.head_receipts = {}    # refresh_head 回执（与 append 分开，避免同 idem 串用）
        self.idem_sha = {}
        self.vol_end = {}          # 恢复后每卷可核对的最后落点（含作废意图的 pre）
        self.plans = {}            # 待截清单：全部对账通过后才执行 ftruncate
        self.plan_end = {}         # 按待截清单模拟出的卷长
        self.pending_term = []     # 待写 F：全部对账通过后才落终态缓存
        self.journal_cut = None    # 主账尾残片待截到该偏移（对账通过后才执行）
        self.journal_pad_nl = False
        self.term_cut = None       # 终态缓存尾残片待截到该偏移
        self.term_pad_nl = False
        self.gate = None
        self.gate_state = cfg.get('gate_state')
        self.journal = None
        self.terminal = None
        self.terminal_anchor = None
        self.finalized = {}
        self.journal_count = 0
        self.journal_head = ''
        self.journal_chain = ['']
        self.journal_count_load = 0
        self.journal_chain_load = ['']
        self.journal_size_load = 0
        self.repair = None
        self.extra_lock_fd = None
        self.max_body = int(cfg['max_body'])
        self.max_entry = int(cfg['max_entry'])

    # ---- startup ----
    def run(self):
        try:
            self._startup()
        except Exception as exc:                     # noqa: BLE001
            self.start_error = exc
            self.ready.set()
            return
        self.ready.set()
        while True:
            job = self.q.get()
            if job is None:
                break
            try:
                self._dispatch(job)
            except WatchError as exc:
                job['result'] = err(exc)
            except Exception as exc:                 # noqa: BLE001
                traceback.print_exc()
                job['result'] = err(WatchError('E_INTERNAL', str(exc)))
            finally:
                job['event'].set()
            post = job.get('post')
            if post is not None and job['result'].get('ok'):
                self._write_header(post)
        self._shutdown()

    def _startup(self):
        cfg = self.cfg
        # G2：额外锁（起居注为 .起居注落条.lock），终身持有
        if cfg.get('lock_file'):
            lf = os.path.abspath(os.path.expanduser(cfg['lock_file']))
            os.makedirs(os.path.dirname(lf), exist_ok=True)
            self.extra_lock_fd = os.open(lf, os.O_CREAT | os.O_RDWR, 0o644)
            try:
                fcntl.flock(self.extra_lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise WatchError('E_ALREADY_RUNNING', '额外锁已被占用：%s' % lf)
        # G2：safeio 根目录锁
        roots = {}
        for name, spec in cfg['volumes'].items():
            vs = Volume(name, spec['path'], spec['numbered'])
            os.makedirs(vs.dir, exist_ok=True)
            rt = safeio.Root._from_dir_path(vs.dir, 'watchd')
            key = rt.dev_ino
            if key not in roots:
                try:
                    lr = rt.lock(timeout=0)
                except TimeoutError:
                    rt.close()
                    raise WatchError('E_ALREADY_RUNNING', '账本根已被占用：%s' % vs.dir)
                roots[key] = (rt, lr)
            else:
                rt.close()
            vs.root, vs.lr = roots[key]
            self.volumes[name] = vs
        # G3：号卷必须有闸模块
        if cfg.get('gate_module'):
            spec = importlib.util.spec_from_file_location('watchd_gate', cfg['gate_module'])
            m = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(m)
            if not hasattr(m, 'permit'):
                raise WatchError('E_GATE_REQUIRED', '闸模块缺 permit()')
            self.gate = m
        if any(v.numbered for v in self.volumes.values()) and self.gate is None:
            raise WatchError('E_GATE_REQUIRED', '号卷必须配置 gate_module（G3）')
        self.journal = Journal(cfg['journal'])
        try:
            self.terminal = TerminalJournal(cfg['terminal'])
            self.terminal_anchor = Journal(cfg['terminal_anchor'])
        except OSError as exc:
            raise WatchError(
                'E_JOURNAL_WRITE',
                '终态账打开失败（%s）：本次未落条，可用原 idem 重试'
                % (getattr(exc, 'strerror', None) or type(exc).__name__)) from None
        self.repair = Journal(cfg['repair_journal'])
        intents, ticket_recs, aborted = self._load_journal()
        by_seq = {int(r.get('seq') or 0): r
                  for rows in intents.values() for r in rows}
        self._load_terminal(by_seq)
        for vs in self.volumes.values():
            vs.rel = vs.root.rel_of(vs.path, 'watchd')
            self._ensure_file(vs, bool(intents.get(vs.name)))
            self._scan(vs)
            self._recover(vs, intents.get(vs.name, []), aborted)   # 只读：只算不截
            self._load_header(vs)
        self._verify_journal_anchors()                             # 全部对账通过
        self._precheck_plans()                                     # 待截计划只读复核
        for vs in self.volumes.values():
            wrote_head = self._ensure_legacy_head(vs)              # 空号卷卷首（对账后）
            self._apply_plans(vs)                                  # 此时才允许 ftruncate
            self._scan(vs)
            if wrote_head:
                self._write_head_registration(vs)      # 元数据登记 head_len（非写账锚点）
        self._apply_writes()                                       # 收尾：主账/缓存尾修复+F
        for vs in self.volumes.values():
            for rec in ticket_recs.get(vs.name, []):
                self._apply_ticket(vs, rec)
            # 已落进卷的票号一律视为已用（防崩溃后复用旧票撞号）
            for no, t in vs.tickets.items():
                if t['state'] == 'reserved' and int(no) <= vs.max_no:
                    t['state'] = 'used'
            vs.last_no = max(vs.max_no, max([int(n) for n in vs.tickets] or [0]),
                             vs.last_no)

    def _journal_take(self, path, idx, raw, prev_hash, chained):
        """解析一行并校验链；返回 (记录, 本行链头, 是否链式)。坏行即 E_JOURNAL_CORRUPT。
        Parse one line and verify the chain; returns (record, line hash, chained)."""
        if not raw.strip():
            raise WatchError('E_JOURNAL_CORRUPT',
                             '账本 %s 第 %d 行：空行——疑似外部改动，需人工核对后再修'
                             '（watch_client.py repair 只报不修）' % (path, idx))
        try:
            rec = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise WatchError(
                'E_JOURNAL_CORRUPT',
                '账本 %s 第 %d 行：JSON 解析失败（%s）——疑似外部改动，需人工核对后再修'
                '（watch_client.py repair 只报不修）' % (path, idx, exc.msg)) from None
        if not isinstance(rec, dict):
            raise WatchError('E_JOURNAL_CORRUPT',
                             '账本 %s 第 %d 行：不是 JSON 对象——疑似外部改动，'
                             '需人工核对后再修' % (path, idx))
        if '_prev' in rec:
            if rec['_prev'] != prev_hash:
                raise WatchError(
                    'E_JOURNAL_CORRUPT',
                    '账本 %s 第 %d 行：链头不符（期望 %s，实得 %s）——疑似外部改动，'
                    '需人工核对后再修'
                    % (path, idx, prev_hash[:12] or '<genesis>',
                       str(rec['_prev'])[:12]))
            chained = True
        elif chained:
            raise WatchError('E_JOURNAL_CORRUPT',
                             '账本 %s 第 %d 行：旧格式记录出现在链式记录之后——疑似外部改动，'
                             '需人工核对后再修' % (path, idx))
        return rec, sha256_hex(raw), chained

    @staticmethod
    def _journal_index(intents, tickets, aborted, rec, seq):
        t = rec.get('t')
        if t == 'I':
            rec['seq'] = seq                 # 意图的账内行号：终态账据此绑定
            intents.setdefault(rec.get('vol'), []).append(rec)
        elif t == 'A':
            aborted.add((rec.get('vol'), rec.get('idem')))
        elif t in ('T', 'U', 'B'):
            tickets.setdefault(rec.get('vol'), []).append(rec)
        # 旧版 `t='F'` 行：不再解释为终态（终态已独立成账），但仍占原行号；
        # 由 repair 迁出，见 repair_config。

    def _load_journal(self):
        """读幂等账：只允许「末行无换行」这一种残缺；其余任何解析/链式失败 ⇒ 拒启。
        Journal load: only a final fragment without a trailing newline may be dropped; any
        other parse/chain failure refuses startup with E_JOURNAL_CORRUPT.
        ★ 链式校验：每行记 `_prev` = 前一行原文 sha256（首行为空串），中段删改/重排必露。
          Cost: ~90 B/line, and old-format rows in the middle are rejected; load stays O(n).
        ★ 读也走已打开的账 fd（pread），不按路径重开：根被换走时读的仍是同一 inode。"""
        intents, tickets, aborted = {}, {}, set()
        path = self.cfg['journal']
        fd = self.journal.fd
        size = os.fstat(fd).st_size if fd is not None else 0
        data = os.pread(fd, size, 0) if size else b''
        self.journal_count, self.journal_head, self.journal_chain = 0, '', ['']
        if not data:
            self.journal_count, self.journal_head, self.journal_chain = 0, '', ['']
            self.journal_count_load, self.journal_chain_load = 0, ['']
            self.journal_size_load = 0
            return intents, tickets, aborted
        raw_lines = data.split(b'\n')
        tail = b'' if data.endswith(b'\n') else raw_lines.pop()
        if not tail:
            raw_lines.pop()                      # split 的末段是空串
        chain, prev_hash, chained = [''], '', False
        valid_end = 0
        for idx, raw in enumerate(raw_lines, 1):
            rec, prev_hash, chained = self._journal_take(
                path, idx, raw, prev_hash, chained)
            chain.append(prev_hash)
            valid_end += len(raw) + 1
            self._journal_index(intents, tickets, aborted, rec, idx)
        if tail:
            lineno = len(raw_lines) + 1
            try:
                rec, nxt_hash, nxt_chained = self._journal_take(
                    path, lineno, tail, prev_hash, chained)
            except WatchError as exc:
                # 只登记待截：拒启路径上主账一个字都不写，收尾阶段（_apply_writes）才截。
                self.journal_cut = valid_end
                self._journal_tail_reason = (lineno, str(exc))
            else:
                chain.append(nxt_hash)
                self._journal_index(intents, tickets, aborted, rec, lineno)
                self.journal_pad_nl = True
        self.journal_count, self.journal_head = len(chain) - 1, chain[-1]
        self.journal_chain = chain
        # 锚点是「卷首头写下时」的账形；恢复期不再往主账追加任何记录，快照与实时一致。
        self.journal_count_load, self.journal_chain_load = len(chain) - 1, list(chain)
        self.journal_size_load = size
        return intents, tickets, aborted

    def _apply_journal_tail(self):
        """收尾：主账尾残片截回 / 缺换行补齐（对账全部通过后才执行）。"""
        if self.journal_cut is not None:
            lineno, why = self._journal_tail_reason
            size = os.fstat(self.journal.fd).st_size
            if size != self.journal_cut:
                os.ftruncate(self.journal.fd, self.journal_cut)
                os.fsync(self.journal.fd)
            sys.stderr.write('⚠ 幂等账尾行不完整：%s 第 %d 行（%s），已自动截回 %d B'
                             '（不可达态，可自动修复；显式处理：watch_client.py repair）\n'
                             % (self.cfg['journal'], lineno, why, self.journal_cut))
        elif self.journal_pad_nl:
            fd = self.journal._ensure_fd()
            os.write(fd, b'\n')
            os.fsync(fd)
            sys.stderr.write('⚠ 幂等账末行缺换行，已补齐：%s 第 %d 行\n'
                             % (self.cfg['journal'], self.journal_count))

    def _journal_append(self, rec):
        rec = dict(rec)
        rec['_prev'] = self.journal_head
        raw = json.dumps(rec, ensure_ascii=False, sort_keys=True).encode('utf-8')
        self.journal.append_raw(raw)
        self.journal_head = sha256_hex(raw)
        self.journal_count += 1
        self.journal_chain.append(self.journal_head)

    # ---- 终态账 ----
    def _load_terminal(self, by_seq):
        """读终态**缓存**：`_prev` 链逐行校验；每条 F 必须 `seq`+`intent_sha` 与意图行双验。
        末行无换行残片可截；有 F 无锚则拒启（需 repair --rebuild-term）；
        恢复的截断决定从不依赖本缓存。
        The terminal ledger is a derived cache: a trailing fragment is dropped, F rows
        without an anchor are refused, and truncation decisions never depend on it."""
        self.finalized = {}
        self.terminal_chain = ['']
        path = self.cfg['terminal']
        fd = self.terminal.fd
        size = os.fstat(fd).st_size if fd is not None else 0
        data = os.pread(fd, size, 0) if size else b''
        if not data:
            self.terminal.head = ''
            self.terminal.count = 0
            self._verify_terminal_anchor()
            return
        raw_lines = data.split(b'\n')
        tail = b'' if data.endswith(b'\n') else raw_lines.pop()
        if raw_lines and raw_lines[-1] == b'':
            raw_lines.pop()
        prev, valid_end = '', 0
        for idx, raw in enumerate(raw_lines, 1):
            rec = self._take_terminal(path, idx, raw, prev)
            prev = sha256_hex(raw)
            self.terminal_chain.append(prev)
            valid_end += len(raw) + 1
            self._bind_terminal(rec, by_seq, path, idx)
        if tail:
            lineno = len(raw_lines) + 1
            try:
                rec = self._take_terminal(path, lineno, tail, prev)
            except WatchError:
                # 只登记待截：对账不过时终态缓存一个字都不写（拒启＝零改动）。
                self.term_cut = valid_end
                self._term_cut_lineno = lineno
            else:
                prev = sha256_hex(tail)
                self.terminal_chain.append(prev)
                self._bind_terminal(rec, by_seq, path, lineno)
                self.term_pad_nl = True
        self.terminal.head = prev
        self.terminal.count = len(self.terminal_chain) - 1
        self._verify_terminal_anchor()

    def _read_terminal_anchor(self):
        """读终态账锚点（追加记录，取最后一条）；末行残片忽略。"""
        path = self.cfg['terminal_anchor']
        try:
            with open(path, 'rb') as f:
                data = f.read()
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise WatchError(
                'E_JOURNAL_WRITE',
                '终态账锚读取失败（%s）'
                % (getattr(exc, 'strerror', None) or type(exc).__name__)) from None
        rec = None
        for raw in data.split(b'\n'):
            if not raw.strip():
                continue
            try:
                row = json.loads(raw)
            except (ValueError, TypeError):
                continue
            if isinstance(row, dict) and 'count' in row:
                rec = row
        if rec is None:
            return None
        return int(rec['count']), rec.get('head') or ''

    def _verify_terminal_anchor(self):
        """终态账是**派生缓存**（不是出证物）：锚点只防「整份丢失」与「整段截短」。
        有 F 却无锚 ⇒ 无法判断这些 F 是否被截短（末行被删与从未写过锚不可区分），拒启；
        恢复路径：watch_client.py repair --rebuild-term（备份后按主账意图+卷上字节重算）。
        任何截断决定都不依赖终态账，另有「已回执覆盖」检查兜底。
        The terminal ledger is a derived cache; its anchor only guards wholesale loss and
        whole-segment truncation. F rows without an anchor are indistinguishable from a
        truncated last line, so refuse; recover via `repair --rebuild-term`."""
        m = self.terminal.count
        a = self._read_terminal_anchor()
        if a is None:
            if m > 0:
                raise WatchError(
                    'E_JOURNAL_CORRUPT',
                    '终态缓存有 %d 条记录却没有锚点：无法区分「末行被删」与「锚从未写成」，'
                    '故拒启（零字节改动）。终态账只是派生缓存，不影响已回执数据；'
                    '可执行 watch_client.py repair --rebuild-term 备份后按主账意图+卷上字节重算'
                    % m)
            return
        n, head = a
        if m == 0 and n > 0:
            sys.stderr.write('⚠ 终态账整份缺失（锚点记 %d 条）：按全损重建；'
                             '任何截断都会先核对是否覆盖已回执条目\n' % n)
            return
        if m < n:
            raise WatchError(
                'E_JOURNAL_CORRUPT',
                '终态缓存被整段截短：锚点记 %d 条，实际 %d 条。终态账只是派生缓存，'
                '不影响已回执数据；可执行 watch_client.py repair --rebuild-term 备份后重建' % (n, m))
        if self.terminal_chain[n] != head:
            raise WatchError(
                'E_JOURNAL_CORRUPT',
                '终态缓存锚点不符：第 %d 条链头应为 %s，实为 %s。终态账只是派生缓存，'
                '可执行 watch_client.py repair --rebuild-term 备份后重建'
                % (n, head[:12] or '<genesis>', self.terminal_chain[n][:12]))

    def _take_terminal(self, path, idx, raw, prev):
        try:
            rec = json.loads(raw)
        except (ValueError, TypeError) as exc:
            raise WatchError(
                'E_JOURNAL_CORRUPT',
                '终态缓存第 %d 行损坏（JSON 解析失败：%s）。终态账只是派生缓存，'
                '可执行 watch_client.py repair --rebuild-term 备份后重建' % (idx, exc)) from None
        if not isinstance(rec, dict) or rec.get('t') != 'F':
            raise WatchError('E_JOURNAL_CORRUPT',
                             '终态缓存第 %d 行不是 F 记录。终态账只是派生缓存，'
                             '可执行 watch_client.py repair --rebuild-term 备份后重建' % idx)
        if (rec.get('_prev') or '') != prev:
            raise WatchError(
                'E_JOURNAL_CORRUPT',
                '终态缓存第 %d 行链头不符。终态账只是派生缓存，'
                '可执行 watch_client.py repair --rebuild-term 备份后重建' % idx)
        return rec

    def _bind_terminal(self, rec, by_seq, path, idx):
        seq = int(rec.get('seq') or 0)
        if seq < 1 or seq >= len(self.journal_chain):
            raise WatchError(
                'E_JOURNAL_CORRUPT',
                '终态缓存第 %d 行 seq=%d 超出主账行数 %d。终态账只是派生缓存，'
                '可执行 watch_client.py repair --rebuild-term 备份后重建'
                % (idx, seq, len(self.journal_chain) - 1))
        if self.journal_chain[seq] != (rec.get('intent_sha') or ''):
            raise WatchError(
                'E_JOURNAL_CORRUPT',
                '终态缓存第 %d 行的 intent_sha 与主账第 %d 行不符。终态账只是派生缓存，'
                '可执行 watch_client.py repair --rebuild-term 备份后重建' % (idx, seq))
        irec = by_seq.get(seq)
        if not irec or irec.get('idem') != rec.get('idem'):
            raise WatchError(
                'E_JOURNAL_CORRUPT',
                '终态缓存第 %d 行的 idem 与主账第 %d 行不符。终态账只是派生缓存，'
                '可执行 watch_client.py repair --rebuild-term 备份后重建' % (idx, seq))
        self.finalized[seq] = rec.get('state') or 'aborted'

    def _ensure_file(self, vs, has_intents=False):
        """建卷并握住持久只读 fd：扫描/恢复/读尾/自检都走这个句柄，不按路径重开。
        用 O_RDONLY 是因为闸常态把号卷封成 444；写窗口内的写句柄单独在闸内开。
        ★ 卷文件缺失：账上有意图 ⇒ 拒启（零字节改动，连空文件都不建）；无意图才新建。
        Create the volume and hold one persistent read-only fd: scan/recover/tail/self-check all
        go through it, never reopened by path. O_RDONLY because the gate usually seals numbered
        volumes to 444; the write-capable fd is opened separately inside the gate window.
        ★ Missing volume: refuse if intents exist (zero write, not even an empty file)."""
        dfd, name = vs.root._fd, vs.rel.parts[-1]
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dfd)
        except FileNotFoundError:
            if has_intents:
                raise WatchError(
                    'E_LEDGER_INTEGRITY',
                    '卷 %s 文件缺失，但账上有意图——疑似回执后被删，零字节改动，拒启交人'
                    % vs.name)
            os.close(os.open(name, os.O_CREAT | os.O_WRONLY, 0o644, dir_fd=dfd))
            _fsync_dir(vs.dir)
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dfd)
        vs.fd = fd

    def _open_rw(self, vs):
        """闸内开写句柄（根 fd + 相对名，不拼绝对路径）。
        Open a write-capable handle inside the gate window, relative to the root fd."""
        return os.open(vs.rel.parts[-1], os.O_RDWR | os.O_NOFOLLOW,
                       dir_fd=vs.root._fd)

    def _ensure_legacy_head(self, vs):
        if not vs.numbered or os.fstat(vs.fd).st_size > 0:
            return False
        data = _empty_head_bytes(vs.name)
        vs.lr.write(vs.rel, data, mode=safeio.WriteMode.APPEND_CREATE, pad_newline=False)
        vs.head_len = len(data)
        vs.head_sha = sha256_hex(data)
        return True

    def _scan(self, vs):
        data = _read_fd(vs.fd)
        text = data.decode('utf-8', 'replace')
        lines = text.split('\n')
        vs.size = len(data)
        vs.total_nl = data.count(b'\n')
        vs.last_byte_nl = data.endswith(b'\n')
        vs.total_entries = vs.numbered_entries = 0
        vs.min_no, vs.max_no, vs.last_time = 0, 0, ''
        for line in lines:
            m = HEAD_RE.match(line)
            if not m:
                continue
            vs.total_entries += 1
            vs.last_time = m.group(2)
            if m.group(1):
                n = int(m.group(1))
                vs.numbered_entries += 1
                vs.min_no = n if vs.min_no == 0 else min(vs.min_no, n)
                vs.max_no = max(vs.max_no, n)
        vs.digest = sha256_hex(data)
        if (len(lines) >= 6 and 'QJ-HEAD-BEGIN' in lines[0]
                and 'QJ-HEAD-END' in lines[5]):
            vs.legacy_block_sha = sha256_hex(
                ('\n'.join(lines[:6]) + '\n').encode('utf-8'))

    def _root_replaced(self, vs):
        """路径现在是否仍指向持锁时打开的根 inode（mv 走并原地新建同名目录 ⇒ True）。
        Does the path still name the root inode we locked? Replaced/renamed ⇒ True."""
        try:
            st = os.stat(vs.root.label)
        except OSError:
            return True
        return (st.st_dev, st.st_ino) != vs.root.dev_ino

    def _volume_replaced(self, vs):
        """卷名在根 fd 下指向的 inode 是否仍是我们握着的那个文件。
        Does the volume name under the root fd still name the file we hold?"""
        try:
            st = os.stat(vs.rel.parts[-1], dir_fd=vs.root._fd, follow_symlinks=False)
        except OSError:
            return True
        cur = os.fstat(vs.fd)
        return (st.st_dev, st.st_ino) != (cur.st_dev, cur.st_ino)

    def _raise_replaced(self, vs):
        if self._root_replaced(vs):
            raise WatchError(
                'E_ROOT_REPLACED',
                '账本根（%s）已被 mv 走/替换：本进程的锁与句柄仍在旧 inode 上，'
                '按路径写入会把回执说成假话，故拒绝（零写）' % vs.root.label)
        if self._volume_replaced(vs):
            raise WatchError(
                'E_VOL_REPLACED', '卷 %s 的文件已被替换（根内 %s）·拒绝写入'
                % (vs.name, vs.rel.parts[-1]))

    def _rollback(self, vs, pre, why, idem, fd=None):
        """把未 ack 的残片截回 pre，并留修复账 + 废弃意图。
        fd 必须是**写窗口内开的那个句柄**（闸封 444 后仍可 ftruncate）；缺省视为无写权限，不截。
        Truncate an unacked residue back to `pre` via the write-window handle (still truncatable
        after the gate re-seals 444) and leave repair records. Without `fd`, nothing is cut."""
        size_now = os.fstat(vs.fd if fd is None else fd).st_size
        if fd is None:
            if size_now > pre:
                sys.stderr.write('⚠ 无法截回：%s 无写句柄（残片 %d B 未清）\n'
                                 % (vs.name, size_now - pre))
        elif size_now > pre:
            tail = os.pread(fd, size_now - pre, pre)
            os.ftruncate(fd, pre)
            os.fsync(fd)
            self.repair.append({
                't': 'R', 'vol': vs.name, 'at': _now_iso(),
                'from_size': size_now, 'to_size': pre,
                'tail_sha256': sha256_hex(tail), 'idem': idem,
            })
        self._journal_append({'t': 'A', 'vol': vs.name, 'idem': idem,
                              'at': _now_iso(), 'why': str(why)[:200]})

    def _finalize(self, vs, rec, state, why):
        """登记一条意图终态（**独立终态缓存**）：只入内存待写队列，不碰任何文件。
        ★ 拒启＝零改动：F 与锚点统一在 `_apply_writes` 写——只在全部对账通过后才落盘。
        终态账只是派生缓存，用于下次启动跳过重算；丢失时由主账意图 + 卷上字节重算。
        F 记录不写进幂等账，故永不占据意图的行号空间；`seq` + `intent_sha` 绑定到具体行。
        Queue the terminal state in memory. F rows and anchors are written only in
        `_apply_writes`, i.e. after every reconciliation passed (a refused startup writes
        nothing). The terminal ledger is a derived cache, never evidence."""
        seq = int(rec.get('seq') or 0)
        cur = self.finalized.get(seq)
        if cur == state:
            return
        if cur == 'committed' and state == 'aborted':
            raise WatchError(
                'E_LEDGER_INTEGRITY',
                '意图 #%d 已记 committed，拒绝再标作废（不允许撤销已回执条目的去重记忆）' % seq)
        if not (0 < seq < len(self.journal_chain)):
            raise WatchError('E_LEDGER_INTEGRITY',
                             '意图 #%d 缺账内行号，无法写终态' % seq)
        self.pending_term.append({
            't': 'F', 'vol': vs.name, 'idem': rec.get('idem'),
            'seq': seq, 'intent_sha': self.journal_chain[seq],
            'state': state, 'at': _now_iso(), 'why': str(why)[:120],
        })
        self.finalized[seq] = state

    def _commit_receipt(self, vs, rec):
        """按意图证据重建回执并记 committed 终态。Rebuild the receipt from intent evidence."""
        pre, ln = int(rec['pre_size']), int(rec['len'])
        self.receipts[(vs.name, rec['idem'])] = {
            'ok': True, 'v': PROTO_V, 'idem': rec['idem'], 'volume': vs.name,
            'no': rec.get('no'), 'line': rec.get('line'),
            'line_sha256': rec.get('line_sha256'),
            'entry_sha256': rec['entry_sha256'], 'entry_bytes': ln,
            'body_bytes': rec.get('body_bytes'),
            'body_sha256': rec.get('body_sha256'),
            'attachment': rec.get('attachment'),
            'vol_size': pre + ln,
            'vol_digest': 'sha256:' + rec['digest_after'],
            'vol_digest_prev': 'sha256:' + rec['digest_prev'],
            'fsync': True, 'dup': False,
            'committed_at': rec.get('at'),
        }
        self.idem_sha[(vs.name, rec['idem'])] = rec.get('body_sha256')
        if rec.get('ticket'):
            t = vs.tickets.get(int(rec['ticket']))
            if t:
                t['state'] = 'used'
        self._finalize(vs, rec, 'committed', '哈希相符，回执已补')

    def _truncation_victim(self, vs, intents, start, pre, size):
        """要截掉的 [pre,size) 是否覆盖任何「字节完整且哈希相符」的后续意图。
        An acked entry inside the region about to be truncated ⇒ never truncate silently."""
        for other in intents[start + 1:]:
            try:
                opre, oln = int(other['pre_size']), int(other['len'])
            except (KeyError, TypeError, ValueError):
                continue
            if opre < pre or opre >= size or opre + oln > size:
                continue
            if sha256_hex(os.pread(vs.fd, oln, opre)) == other.get('entry_sha256'):
                return other, opre, oln
        return None

    def _recover(self, vs, intents, aborted):
        """**只读**恢复：算清回执、落点与待截清单，绝不动卷字节。
        任何 ftruncate 都必须等全部对账（锚点条数/链头/卷长/覆盖检查/终态冲突）通过后，
        由 `_apply_plans` 作为收尾动作执行。Read-only recovery: compute everything first;
        truncation happens only after all reconciliation passes, in `_apply_plans`."""
        cursor = None
        size = os.fstat(vs.fd).st_size
        for idx, rec in enumerate(intents):
            seq = int(rec.get('seq') or 0)
            pre, ln = int(rec['pre_size']), int(rec['len'])
            idem = rec.get('idem')
            if (vs.name, idem) in aborted:
                continue
            if size < pre:
                # 卷短于已确认前缀：先前已回执的字节没了，宁可拒启也不动。
                raise WatchError(
                    'E_LEDGER_INTEGRITY',
                    '恢复：%s 卷长 %d 短于已确认前缀 %d——疑似回执后被删，拒启交人'
                    % (vs.name, size, pre))
            complete = (size >= pre + ln
                        and sha256_hex(os.pread(vs.fd, ln, pre)) == rec['entry_sha256'])
            fin = self.finalized.get(seq)
            if fin == 'committed' and not complete:
                # 终态缓存说已提交，卷上却不足/不符：冲突。先拒启，绝不先截后报。
                raise WatchError(
                    'E_LEDGER_INTEGRITY',
                    '恢复：%s 意图 #%d 的终态缓存记 committed，但卷上字节不足/不符'
                    '（卷长 %d，期望到 %d）——零字节改动，拒启交人；'
                    '若缓存确属错记，可 watch_client.py repair --rebuild-term 重建缓存'
                    % (vs.name, seq, size, pre + ln))
            if fin == 'aborted':
                # 终态说作废：只有「卷上这条字节完整且哈希相符」才推翻它（自愈并保留去重
                # 记忆）；否则跳过、**不截**——pre 之后的字节可能属于后续条目。
                if complete:
                    sys.stderr.write('⚠ 终态账说意图 #%d 作废，但卷上字节完好：撤销该终态，'
                                     '按已提交处理\n' % seq)
                    self._commit_receipt(vs, rec)
                    cursor = pre + ln if cursor is None else max(cursor, pre + ln)
                elif cursor is None:
                    cursor = pre
                continue
            if cursor is not None and pre != cursor:
                # 不因前一条被判作废就连坐：只看卷上字节，判不出就拒启。
                if pre > cursor:
                    raise WatchError(
                        'E_LEDGER_INTEGRITY',
                        '恢复：%s 意图 #%d 与前序之间 %d B 未记账——判不出，拒启交人'
                        % (vs.name, seq, pre - cursor))
                if not complete:
                    raise WatchError(
                        'E_LEDGER_INTEGRITY',
                        '恢复：%s 意图 #%d 与前序重叠且卷上字节不足/不符——拒启交人'
                        % (vs.name, seq))
                self._commit_receipt(vs, rec)      # 字节完整相符：保留去重记忆
                continue
            if cursor is None:
                cursor = pre
            if size == pre:
                self._finalize(vs, rec, 'aborted', '未写（卷长 == pre）')
                continue
            if size < pre + ln:
                if size > pre:
                    hit = self._truncation_victim(vs, intents, idx, pre, size)
                    if hit is not None:
                        other, opre, oln = hit
                        raise WatchError(
                            'E_LEDGER_INTEGRITY',
                            '恢复：%s 意图 #%d 需截回偏移 %d，但被截区段覆盖已回执条目 #%d'
                            '（idem %s，偏移 %d，%d B，共差 %d B）——拒绝静默截断，拒启交人'
                            % (vs.name, seq, pre, int(other.get('seq') or 0),
                               str(other.get('idem'))[:12], opre, oln, size - pre))
                    self.plans.setdefault(vs.name, []).append({
                        'pre': pre, 'from_size': size, 'idem': idem,
                        'tail_sha256': sha256_hex(os.pread(vs.fd, size - pre, pre)),
                    })
                    size = pre                     # 后续意图按「将截到 pre」模拟
                self._finalize(vs, rec, 'aborted', '残片待截回 pre')
                continue
            if not complete:
                raise WatchError(
                    'E_LEDGER_INTEGRITY',
                    '恢复：%s 偏移 %d 处字节与意图不符（意图 #%d）——拒启交人'
                    % (vs.name, pre, seq))
            self._commit_receipt(vs, rec)
            cursor = pre + ln
        # 可核对落点要包含「被作废尾意图的 pre」：残片截回后唯一意图已 aborted，
        # 若只看 receipts 会得到「未知」，反而把自己刚修好的卷判成异常拒启。
        self.vol_end[vs.name] = cursor
        self.plan_end[vs.name] = size

    def _apply_writes(self):
        """全部对账通过后的收尾写：主账尾修复 → 终态缓存尾修复 → 逐条 F + 锚点。
        拒启路径永远走不到这里；进入这里之前的任何失败都保证零字节改动。
        Final writes after every reconciliation passed: intent-journal tail repair, terminal
        cache tail repair, then F rows plus their anchors. A refused startup never gets here."""
        self._apply_journal_tail()
        if self.term_cut is not None:
            if self.terminal.fd is not None:
                os.ftruncate(self.terminal.fd, self.term_cut)
                os.fsync(self.terminal.fd)
            sys.stderr.write('⚠ 终态账末行残缺，已截回 %d B（终态可重算，不影响已回执字节）\n'
                             % self.term_cut)
        elif self.term_pad_nl:
            fd = self.terminal._ensure_fd()
            os.write(fd, b'\n')
            os.fsync(fd)
        try:
            for rec in self.pending_term:
                self.terminal.append_f(rec)
                # 外部锚点：条数 + 链头。掉电/丢行后据此判断「终态账被截短」。
                self.terminal_anchor.append({
                    't': 'TA', 'count': self.terminal.count,
                    'head': self.terminal.head, 'at': _now_iso(),
                })
        except OSError as exc:
            raise WatchError(
                'E_JOURNAL_WRITE',
                '终态账写入失败（%s）：本次未落条，可用原 idem 重试'
                % (getattr(exc, 'strerror', None) or type(exc).__name__)) from None
        self.pending_term = []

    def _recheck_plan(self, vs, plan, fd):
        """`ftruncate` 前就地复核：卷长必须仍等于规划时，待截区段哈希必须仍未变。
        计划是只读阶段算的；期间任何外部追加/缩短/改写都会让计划越权（多砍已回执字节、
        反向补零、留痕与实际不符），所以执行前必须重算。返回实截区段的哈希用于留痕。
        Re-check immediately before `ftruncate`: the size must still equal the planning-time
        size and the bytes in the cut segment must hash to the planned value. Anything else is
        external interference; refuse with zero writes. Also forbids ever extending the file."""
        pre, frm = plan['pre'], plan['from_size']
        now = os.fstat(fd).st_size
        if now != frm:
            raise WatchError(
                'E_LEDGER_INTEGRITY',
                '恢复：%s 计划截回 %d B（规划时卷长 %d B），执行前实际 %d B——'
                '期间被外部改动，零字节改动，拒启交人'
                % (vs.name, pre, frm, now))
        if now <= pre:
            raise WatchError(
                'E_LEDGER_INTEGRITY',
                '恢复：%s 计划截回 %d B，执行前卷长仅 %d B——ftruncate 绝不允许扩展文件，'
                '零字节改动，拒启交人' % (vs.name, pre, now))
        seg = os.pread(fd, now - pre, pre)
        got = sha256_hex(seg)
        if got != plan['tail_sha256']:
            raise WatchError(
                'E_LEDGER_INTEGRITY',
                '恢复：%s 待截区段 [%d,%d) 的字节哈希已变（规划 %s，实得 %s）——'
                '期间被外部改动，零字节改动，拒启交人'
                % (vs.name, pre, now, plan['tail_sha256'][:12], got[:12]))
        return got

    def _precheck_plans(self):
        """全部待截计划在执行前先只读复核一遍；任一不过 ⇒ 还没写任何字节就拒启。
        Read-only pre-check of every truncation plan; any failure refuses before any write."""
        for vs in self.volumes.values():
            for plan in self.plans.get(vs.name, []):
                tfd = self._open_rw(vs)
                try:
                    self._recheck_plan(vs, plan, tfd)
                finally:
                    os.close(tfd)

    def _apply_plans(self, vs):
        """全部对账通过后才执行：截尾 + 留痕。Truncate only after all checks passed.
        ★ 紧挨 ftruncate 前再复核一次（长修窗口内可能被外部改动）；留痕用实截哈希。"""
        for plan in self.plans.get(vs.name, []):
            pre, frm = plan['pre'], plan['from_size']
            tfd = self._open_rw(vs)
            try:
                actual = self._recheck_plan(vs, plan, tfd)   # 立刻，紧挨 ftruncate
                os.ftruncate(tfd, pre)
                os.fsync(tfd)
            finally:
                os.close(tfd)
            self.repair.append({
                't': 'R', 'vol': vs.name, 'at': _now_iso(),
                'from_size': frm, 'to_size': pre,
                'tail_sha256': actual, 'idem': plan['idem'],
            })
            sys.stderr.write('⚠ 恢复：%s 截去未 ack 残片 %d 字节'
                             '（可自动修复；显式处理：watch_client.py repair）\n'
                             % (vs.name, frm - pre))

    def _verify_journal_anchors(self):
        """卷首锚点对账：账被清空/中段删改/末条被删 ⇒ 拒启；仅最后一条丢失且可证未落卷 ⇒ 放行。
        ★ 两个分支都必须对账卷长：只比链无法发现「删掉一条完整意图行」——账还自洽，
          但卷上有账记不到的字节，同 idem 重投会落成两条。
        Both branches reconcile the volume length: chain equality alone cannot detect a
        deleted-but-complete intent line, which would silently drop dedup memory."""
        jsize = getattr(self, 'journal_size_load', 0)
        count_load = getattr(self, 'journal_count_load', self.journal_count)
        chain_load = getattr(self, 'journal_chain_load', self.journal_chain)
        for vs in self.volumes.values():
            rec = vs.header_last or {}
            if 'idem_count' not in rec:
                continue
            k = int(rec['idem_count'])
            head = rec.get('idem_head') or ''
            prev = rec.get('idem_prev') or ''
            # 可核对落点：恢复算出的 cursor（含作废意图回退到的 pre）；缺省再退回回执上限。
            end = self.vol_end.get(vs.name)
            if end is None:
                ends = [r['vol_size'] for (v, _), r in self.receipts.items()
                        if v == vs.name]
                end = max(ends) if ends else None
            if k <= count_load:
                if chain_load[k] != head:
                    raise WatchError(
                        'E_JOURNAL_CORRUPT',
                        '账本 %s：卷 %s 锚点 #%d 的链头不符（中段被改/删）——疑似外部改动，'
                        '需人工核对后再修（watch_client.py repair 只报不修）'
                        % (self.cfg['journal'], vs.name, k))
                # 红一：链对得上不等于卷对得上。幸存意图能核到的最后落点必须等于
                # 「按待截清单模拟后的卷长」；否则就是「删了一条完整意图行」。
                planned = self.plan_end.get(vs.name, vs.size)
                if end != planned:
                    raise WatchError(
                        'E_JOURNAL_CORRUPT',
                        '账本 %s：卷 %s 账尾可核对落点 %s B，恢复计划卷长 %d B（当前 %d B）——'
                        '疑似删掉一条完整意图行（卷上有账记不到的字节），同 idem 重投会重复；'
                        '需人工核对后再修：① 从备份恢复 %s；② 无备份则按卷尾条目重建该行意图'
                        '（pre_size/len/entry_sha256/digest_*）；③ 或把卷截回 %s B 并接受丢条目'
                        % (self.cfg['journal'], vs.name,
                           '未知' if end is None else end, planned, vs.size,
                           self.cfg['journal'],
                           '未知' if end is None else end))
            elif (k == count_load + 1 and jsize > 0
                  and chain_load[-1] == prev):
                # 末条账丢失：必须能证明「卷上没有它写的字节」才放行。
                # ★ 这里用**未截断**的实际卷长：若先截再比，删掉受害者意图行后证据就没了。
                # Use the *untruncated* size here: comparing after truncation would destroy
                # the very evidence that the lost line had already landed.
                if end is None or vs.size != end:
                    raise WatchError(
                        'E_JOURNAL_CORRUPT',
                        '账本 %s：卷 %s 锚点 %d 条，实际 %d 条（末条账丢失）；'
                        '卷大小 %d 与账尾 %s 不符，无法判定末条是否已落卷——'
                        '零字节改动，拒启交人（未先截断）'
                        % (self.cfg['journal'], vs.name, k, count_load,
                           vs.size, '未知' if end is None else end))
                sys.stderr.write(
                    '⚠ 幂等账尾记录丢失 1 条（卷 %s 锚点 #%d，实际 %d 条）；'
                    '卷尾 %d B 与账尾相符（末条未落卷），放行'
                    '（不可达态，可自动修复；显式处理：watch_client.py repair）\n'
                    % (vs.name, k, count_load, vs.size))
            else:
                raise WatchError(
                    'E_JOURNAL_CORRUPT',
                    '账本 %s：卷 %s 锚点 %d 条，实际 %d 条（被清空/截短/中段删除）——'
                    '疑似外部改动，需人工核对后再修（watch_client.py repair 只报不修）'
                    % (self.cfg['journal'], vs.name, k, count_load))

    def _load_header(self, vs):
        try:
            with open(vs.header_path, 'rb') as f:
                raw_lines = f.read().split(b'\n')
        except FileNotFoundError:
            return
        last, prev = None, ''
        for line in raw_lines:
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            last, prev = rec, sha256_hex(line)
        if last:
            vs.header_last = last
            vs.header_prev = prev
            vs.header_seq = int(last.get('seq', 0))
            try:
                hl = last.get('head_len')
                vs.head_len = int(hl) if hl is not None else None
            except (TypeError, ValueError):
                vs.head_len = None
            hs = last.get('head_sha')
            vs.head_sha = hs if isinstance(hs, str) and hs else None

    def _apply_ticket(self, vs, rec):
        no = int(rec['no'])
        cur = vs.tickets.setdefault(no, {
            'no': no, 'vol': vs.name, 'who': rec.get('who', ''),
            'title': rec.get('title', ''), 'state': 'reserved',
            'at': rec.get('at', ''),
        })
        if rec['t'] == 'U':
            cur['state'] = 'used'
        elif rec['t'] == 'B':
            cur['state'] = 'burned'

    # ---- dispatch ----
    def _dispatch(self, job):
        op, req = job['op'], job['req']
        if op == 'append':
            res = self._append(req)
            job['post'] = self.volumes[req['volume']]
        elif op == 'append_raw':
            res = self._append_raw(req)
            job['post'] = self.volumes[req['volume']]
        elif op == 'reserve':
            res = self._reserve(req)
        elif op == 'burn':
            res = self._burn(req)
        elif op == 'repair_state':
            res = self._repair_state(req)
        elif op == 'refresh_head':
            res = self._refresh_head(req)
        else:
            raise WatchError('E_BAD_FRAME', '未知写操作：%s' % op)
        job['result'] = res

    def _volume(self, req):
        name = req.get('volume')
        vs = self.volumes.get(name)
        if vs is None:
            raise WatchError('E_UNKNOWN_VOLUME', '卷不在配置卷表：%r' % name)
        return vs

    def _validate_common(self, req):
        for k in ('kind', 'title', 'author'):
            if not str(req.get(k) or '').strip():
                raise WatchError('E_BAD_FRAME', '缺字段 %s' % k)
        if not IDEM_RE.match(str(req.get('idem') or '')):
            raise WatchError('E_BAD_FRAME', 'idem 须 16–64 字符 [A-Za-z0-9_-]')

    def _validate_raw(self, req):
        if not str(req.get('entry') or ''):
            raise WatchError('E_BAD_FRAME', '缺字段 entry')
        if not IDEM_RE.match(str(req.get('idem') or '')):
            raise WatchError('E_BAD_FRAME', 'idem 须 16–64 字符 [A-Za-z0-9_-]')
        if not str(req.get('body_sha256') or ''):
            raise WatchError('E_BAD_FRAME', '缺字段 body_sha256')

    def _gate_state_path(self, vs):
        if self.gate is None or not vs.numbered or not self.gate_state:
            return None
        return self.gate_state

    def _file_sha(self, path):
        with open(path, 'rb') as f:
            return sha256_hex(f.read())

    def _chain_matches_disk(self, vs, want):
        """从 journal 重放 I 记录，按当前卷字节逐条核 entry_sha，再算链指纹。
        Replay I records against current volume bytes; aborted idem are skipped."""
        if not os.path.exists(self.journal.path):
            return False
        prev = None
        last_end = 0
        try:
            recs = []
            with open(self.journal.path, 'r', encoding='utf-8') as jf:
                for line in jf:
                    try:
                        recs.append(json.loads(line))
                    except Exception:                 # noqa: BLE001
                        continue
            # 按行序把 A 配到它前面的 I；同一 idem 的重试不能被全局误杀。
            for rec in recs:
                if rec.get('t') != 'A' or rec.get('vol') != vs.name:
                    continue
                idem = rec.get('idem')
                for j in range(len(recs) - 1, -1, -1):
                    cand = recs[j]
                    if (cand.get('t') == 'I' and cand.get('vol') == vs.name
                            and cand.get('idem') == idem
                            and not cand.get('_aborted')):
                        cand['_aborted'] = True
                        break
            # HA 作废它前面的 H（刷首账态写失败时补记）；与 append 的 A/I 分开。
            for i, rec in enumerate(recs):
                if rec.get('t') != 'HA' or rec.get('vol') != vs.name:
                    continue
                idem = rec.get('idem')
                for j in range(i - 1, -1, -1):
                    cand = recs[j]
                    if (cand.get('t') == 'H' and cand.get('vol') == vs.name
                            and cand.get('idem') == idem
                            and not cand.get('_aborted')):
                        cand['_aborted'] = True
                        break
            has_head = any(r.get('t') == 'H' and r.get('vol') == vs.name
                           and not r.get('_aborted') for r in recs)
            for rec in recs:
                if rec.get('vol') != vs.name or rec.get('_aborted'):
                    continue
                if rec.get('t') == 'H':
                    hsize = int(rec.get('size', -1))
                    after = str(rec.get('digest_after') or '')
                    if hsize < 0 or not after:
                        return False
                    with open(vs.path, 'rb') as vf:
                        prefix = vf.read(hsize)
                    if len(prefix) != hsize or sha256_hex(prefix) != after:
                        return False
                    prev = after
                    last_end = hsize
                    continue
                if rec.get('t') != 'I':
                    continue
                pre = int(rec.get('pre_size', -1))
                ln = int(rec.get('len', -1))
                if pre < 0 or ln < 0:
                    return False
                if prev is None:
                    prev = str(rec.get('digest_prev') or '')
                    # journal 首条之前不能有未核对的卷前缀：
                    # 首条 pre_size 处的前缀必须正是这条记录的 D_0。
                    # 刷首过的卷由 H 检查点整段核过前缀，不再拿旧 D_0 卡它。
                    if not has_head:
                        with open(vs.path, 'rb') as vf:
                            prefix = vf.read(pre)
                        if len(prefix) != pre or sha256_hex(prefix) != prev:
                            return False
                if str(rec.get('digest_prev') or '') != prev:
                    return False
                with open(vs.path, 'rb') as vf:
                    vf.seek(pre)
                    seg = vf.read(ln)
                if len(seg) != ln or sha256_hex(seg) != rec.get('entry_sha256'):
                    return False
                calc = chain_digest(prev, rec['entry_sha256'])
                if calc != rec.get('digest_after'):
                    return False
                prev = calc
                last_end = pre + ln
        except OSError:
            return False
        try:
            actual_size = os.path.getsize(vs.path)
        except OSError:
            return False
        return (prev is not None
                and 'sha256:' + prev == want
                and last_end == actual_size)

    def _seal_and_write_state(self, vs, note):
        """permit 内先封到 444，再整份覆写账态；temp+fsync+replace+目录 fsync。
        Seal to 444 inside the permit, then atomically overwrite the state file."""
        target = self._gate_state_path(vs)
        if not target:
            return None
        sealed = getattr(self.gate, 'SEALED_MODE', None)
        if sealed is not None:
            os.chmod(vs.path, int(sealed))
        d = os.path.dirname(target) or '.'
        fd, tmp = tempfile.mkstemp(prefix='.' + os.path.basename(target) + '.watchd.',
                                   dir=d)
        os.close(fd)
        try:
            self.gate.write_state(vs.path, note=note, state_path=tmp)
            f = os.open(tmp, os.O_RDONLY)
            try:
                os.fsync(f)
            finally:
                os.close(f)
            os.replace(tmp, target)
            _fsync_dir(d)
            return target
        finally:
            with contextlib.suppress(OSError):
                os.unlink(tmp)

    def _finish_entry(self, vs, intent, payload, rwfd, no, now, numbered_delta,
                      last_time):
        """写后自检 + 身份复核 + permit 内封闸写账态；失败时回滚到 pre_size。"""
        entry_sha = intent['entry_sha256']
        back = os.pread(rwfd, len(payload), intent['pre_size'])
        if sha256_hex(back) != entry_sha:
            vs.fatal_code = 'E_SELFCHECK'
            vs.fatal = '写后自检失败：%s 偏移 %d' % (vs.name, intent['pre_size'])
            self._rollback(vs, intent['pre_size'], vs.fatal, intent['idem'], fd=rwfd)
            raise WatchError('E_SELFCHECK', vs.fatal)

        if self._root_replaced(vs):
            why = '账本根（%s）在写入期间被 mv 走/替换' % vs.root.label
            self._rollback(vs, intent['pre_size'], why, intent['idem'], fd=rwfd)
            vs.fatal_code = 'E_ROOT_REPLACED'
            vs.fatal = why
            raise WatchError('E_ROOT_REPLACED', why)

        if self._root_replaced(vs) or self._volume_replaced(vs):
            why = '账本根/卷在回执发出前被替换：%s' % vs.name
            self._rollback(vs, intent['pre_size'], why, intent['idem'], fd=rwfd)
            self._scan(vs)
            vs.fatal_code = 'E_ROOT_REPLACED'
            vs.fatal = why
            raise WatchError('E_ROOT_REPLACED', why)

        if self._gate_state_path(vs):
            old_last_no = vs.last_no
            try:
                self._seal_and_write_state(vs, 'watchd idem=%s' % intent['idem'])
            except Exception as exc:                  # noqa: BLE001
                with contextlib.suppress(OSError):
                    os.chmod(vs.path, int(getattr(self.gate, 'OPEN_MODE', 0o644)))
                vs.last_no = old_last_no
                self._rollback(vs, intent['pre_size'],
                               '账态写失败（未落条）：%s' % exc, intent['idem'],
                               fd=rwfd)
                raise _GateStateFailure(
                    '账态写失败（未落条、账态未变）：%s' % exc, committed=False,
                    detail={'idem': intent['idem'], 'volume': vs.name,
                            'error': str(exc)}) from None

        vs.size = intent['pre_size'] + len(payload)
        vs.total_nl += payload.count(b'\n')
        vs.total_entries += 1
        vs.numbered_entries += numbered_delta
        vs.last_byte_nl = payload.endswith(b'\n')
        if last_time is not None:
            vs.last_time = last_time
        vs.digest = intent['digest_after']
        if no is not None:
            vs.min_no = no if vs.min_no == 0 else min(vs.min_no, no)
            vs.max_no = max(vs.max_no, no)
            vs.last_no = max(vs.last_no, no)

    def _gate_state_error(self, exc, intent, committed):
        detail = {
            'committed': bool(committed),
            'volume': intent.get('vol'),
            'idem': intent.get('idem'),
            'state_path': self.gate_state,
        }
        if committed:
            detail.update({
                'offset': intent.get('pre_size'),
                'length': intent.get('len'),
                'entry_sha256': intent.get('entry_sha256'),
                'vol_digest': 'sha256:' + intent.get('digest_after', ''),
            })
        detail.update(exc.detail or {})
        return WatchError('E_GATE_STATE', str(exc), **detail)

    def _append(self, req):
        vs = self._volume(req)
        if vs.fatal:
            raise WatchError(vs.fatal_code, vs.fatal)
        self._validate_common(req)
        idem = req['idem']
        if (vs.name, idem) in self.head_receipts:
            raise WatchError('E_IDEM_CONFLICT',
                             '同 idem 已用于 refresh_head·本次零写')
        body_b = str(req.get('body') or '').encode('utf-8')
        body_sha = sha256_hex(body_b)
        if req.get('body_sha256') and req['body_sha256'] != body_sha:
            raise WatchError('E_CHECKSUM', 'body_sha256 不符')
        dup = self.receipts.get((vs.name, idem))
        if dup:
            # ★ 先比正文再回 dup：同 idem 不同正文是冲突，不是「重复投递」。
            # ★ Compare the body before answering dup: same idem with a different body is a
            #   conflict, not a replay. Zero write either way.
            seen = dup.get('body_sha256') or self.idem_sha.get((vs.name, idem))
            if seen and seen != body_sha:
                raise WatchError(
                    'E_IDEM_CONFLICT',
                    '同 idem 不同正文（原 %s… 现 %s…）·本次零写' % (seen[:12], body_sha[:12]))
            out = dict(dup)
            out['dup'] = True
            return ok(out)
        old_sha = self.idem_sha.get((vs.name, idem))
        if old_sha and old_sha != body_sha:
            raise WatchError('E_IDEM_CONFLICT',
                             '同 idem 不同正文（原 %s… 现 %s…）·本次零写'
                             % (old_sha[:12], body_sha[:12]))
        if req.get('base_digest'):
            cur = 'sha256:' + vs.digest
            if req['base_digest'] != cur:
                raise WatchError('E_STALE', '卷指纹不符', current_digest=cur,
                                 current_size=vs.size)

        # 写前身份核对：路径看得见的根/卷还必须是持锁/持 fd 的那一个，否则零写拒绝。
        self._raise_replaced(vs)

        ticket = req.get('ticket')
        if ticket is not None and not vs.numbered:
            raise WatchError('E_TICKET', '无号卷不接受票')
        if vs.numbered:
            if ticket is not None:
                t = vs.tickets.get(int(ticket))
                if not t or t['state'] != 'reserved':
                    raise WatchError('E_TICKET', '票不可用：%r' % ticket)
                if t['who'] and t['who'] != req['author']:
                    raise WatchError('E_TICKET', '取票人与落条人不符')
                no = int(ticket)
            else:
                no = max(vs.last_no, vs.max_no) + 1
                vs.last_no = no
        else:
            no = None

        pad = 1 if (vs.size > 0 and not vs.last_byte_nl) else 0
        line = vs.total_nl + pad + (1 if vs.numbered else 0) + 1
        attachment, entry_body = self._attachment(vs, req, body_b, no, line)
        if len(entry_body.encode('utf-8')) > self.max_body and not attachment:
            raise WatchError('E_TOO_LARGE', '正文超 max_body=%d' % self.max_body)

        now = _now_str(vs.numbered)
        if vs.numbered:
            head = '[#%d] [%s] [%s] [%s] [%s]' % (
                no, now, req['kind'], req['title'], req['author'])
            if req.get('to'):
                head += ' [致=%s]' % req['to']
            if attachment:
                head += ' [附件=%s sha256=%s bytes=%d]' % (
                    attachment['path'], attachment['sha256'], attachment['bytes'])
            entry = ('\n' + head + '\n' + entry_body + '\n---\n').encode('utf-8')
        else:
            head = '[%s] [%s] [%s] [%s] ' % (
                now, req['kind'], req['title'], req['author'])
            if req.get('to'):
                head += '[致=%s] ' % req['to']
            if attachment:
                head += '[附件=%s sha256=%s bytes=%d] ' % (
                    attachment['path'], attachment['sha256'], attachment['bytes'])
            entry = (head + entry_body + '\n\n').encode('utf-8')
        if pad:
            entry = b'\n' + entry
        if len(entry) > self.max_entry:
            raise WatchError('E_TOO_LARGE', '整条超 max_entry=%d' % self.max_entry)

        entry_sha = sha256_hex(entry)
        head_sha = sha256_hex(head)
        digest_prev = vs.digest
        digest_after = chain_digest(digest_prev, entry_sha)
        at = _now_iso()
        intent = {
            't': 'I', 'idem': idem, 'vol': vs.name, 'no': no, 'line': line,
            'pre_size': vs.size, 'len': len(entry),
            'entry_sha256': entry_sha, 'line_sha256': head_sha,
            'digest_prev': digest_prev, 'digest_after': digest_after,
            'body_sha256': body_sha, 'body_bytes': len(body_b),
            'attachment': attachment, 'ticket': no if ticket is not None else None,
            'at': at,
        }
        self._journal_append(intent)                  # 第 2 步：先记意图并 fsync

        rwfd = None
        state_written = False
        try:
            with self._gate_scope(vs, no):
                rwfd = self._open_rw(vs)
                vs.lr.write(vs.rel, entry, mode=safeio.WriteMode.APPEND_CREATE,
                            pad_newline=False)
                self._finish_entry(vs, intent, entry, rwfd, no, now,
                                   1 if vs.numbered else 0, now)
                state_written = bool(self._gate_state_path(vs))
        except _GateStateFailure as exc:
            if rwfd is not None:
                with contextlib.suppress(OSError):
                    os.close(rwfd)
            raise self._gate_state_error(exc, intent, False)
        except WatchError:
            if rwfd is not None:
                with contextlib.suppress(OSError):
                    os.close(rwfd)
            raise
        except Exception as exc:                      # noqa: BLE001
            if state_written:
                if rwfd is not None:
                    with contextlib.suppress(OSError):
                        os.close(rwfd)
                raise self._gate_state_error(
                    _GateStateFailure('封闸失败：%s' % exc, True,
                                      {'error': str(exc)}), intent, True)
            self._rollback(vs, intent['pre_size'], exc, idem, fd=rwfd)
            if rwfd is not None:
                with contextlib.suppress(OSError):
                    os.close(rwfd)
            raise WatchError('E_VOL_READONLY', '写卷失败：%s' % exc)

        try:
            receipt = {
                'ok': True, 'v': PROTO_V, 'idem': idem, 'volume': vs.name,
                'no': no, 'line': line, 'line_sha256': head_sha,
                'offset': intent['pre_size'], 'length': len(entry),
                'entry_sha256': entry_sha, 'entry_bytes': len(entry),
                'body_bytes': len(body_b), 'attachment': attachment,
                'body_sha256': body_sha,
                'vol_size': vs.size,
                'vol_digest': 'sha256:' + digest_after,
                'vol_digest_prev': 'sha256:' + digest_prev,
                'fsync': True, 'dup': False, 'committed_at': at,
            }
            if no is not None:
                receipt['cite'] = '#%d @%s · %s' % (no, now, req['author'])
            self.receipts[(vs.name, idem)] = receipt
            self.idem_sha[(vs.name, idem)] = body_sha
            if ticket is not None:
                vs.tickets[int(ticket)]['state'] = 'used'
                self._journal_append({'t': 'U', 'vol': vs.name, 'no': int(ticket),
                                      'at': at})
            return ok(receipt)
        finally:
            if rwfd is not None:
                with contextlib.suppress(OSError):
                    os.close(rwfd)

    def _append_raw(self, req):
        """raw 透传：只写调用方给的整条字节，不拼头、不猜格式、不回条号。
        Raw passthrough: write the caller's full entry bytes; never render, parse, or report a number."""
        vs = self._volume(req)
        if vs.fatal:
            raise WatchError(vs.fatal_code, vs.fatal)
        self._validate_raw(req)
        idem = str(req['idem'])
        entry_b = str(req['entry']).encode('utf-8')
        if not entry_b.endswith(b'\n'):
            raise WatchError('E_BAD_FRAME', 'entry 必须以换行结尾')
        body_sha = sha256_hex(entry_b)
        if req['body_sha256'] != body_sha:
            raise WatchError('E_CHECKSUM', 'body_sha256 不符')
        if vs.size > 0 and not vs.last_byte_nl and not entry_b.startswith(b'\n'):
            raise WatchError(
                'E_BAD_FRAME',
                '卷尾无换行，raw 条目须以换行开头（补换行归调用方）；本次零写')
        dup = self.receipts.get((vs.name, idem))
        if dup:
            seen = dup.get('body_sha256') or self.idem_sha.get((vs.name, idem))
            if seen and seen != body_sha:
                raise WatchError(
                    'E_IDEM_CONFLICT',
                    '同 idem 不同整条字节（原 %s… 现 %s…）·本次零写'
                    % (seen[:12], body_sha[:12]))
            out = dict(dup)
            out['dup'] = True
            return ok(out)
        old_sha = self.idem_sha.get((vs.name, idem))
        if old_sha and old_sha != body_sha:
            raise WatchError('E_IDEM_CONFLICT',
                             '同 idem 不同整条字节（原 %s… 现 %s…）·本次零写'
                             % (old_sha[:12], body_sha[:12]))
        if req.get('base_digest'):
            cur = 'sha256:' + vs.digest
            if req['base_digest'] != cur:
                raise WatchError('E_STALE', '卷指纹不符', current_digest=cur,
                                 current_size=vs.size)

        self._raise_replaced(vs)
        payload = entry_b
        if len(payload) > self.max_entry:
            raise WatchError('E_TOO_LARGE', '整条超 max_entry=%d' % self.max_entry)
        entry_sha = sha256_hex(payload)
        digest_prev = vs.digest
        digest_after = chain_digest(digest_prev, entry_sha)
        at = _now_iso()
        intent = {
            't': 'I', 'idem': idem, 'vol': vs.name, 'no': None, 'line': None,
            'pre_size': vs.size, 'len': len(payload),
            'entry_sha256': entry_sha, 'line_sha256': None,
            'digest_prev': digest_prev, 'digest_after': digest_after,
            'body_sha256': body_sha, 'body_bytes': len(entry_b),
            'attachment': None, 'ticket': None, 'at': at,
        }
        self._journal_append(intent)

        rwfd = None
        state_written = False
        try:
            with self._gate_scope(vs, req.get('intent')):
                rwfd = self._open_rw(vs)
                vs.lr.write(vs.rel, payload, mode=safeio.WriteMode.APPEND_CREATE,
                            pad_newline=False)
                self._finish_entry(vs, intent, payload, rwfd, None, None, 0, None)
                state_written = bool(self._gate_state_path(vs))
        except _GateStateFailure as exc:
            if rwfd is not None:
                with contextlib.suppress(OSError):
                    os.close(rwfd)
            raise self._gate_state_error(exc, intent, False)
        except WatchError:
            if rwfd is not None:
                with contextlib.suppress(OSError):
                    os.close(rwfd)
            raise
        except Exception as exc:                      # noqa: BLE001
            if state_written:
                if rwfd is not None:
                    with contextlib.suppress(OSError):
                        os.close(rwfd)
                raise self._gate_state_error(
                    _GateStateFailure('封闸失败：%s' % exc, True,
                                      {'error': str(exc)}), intent, True)
            self._rollback(vs, intent['pre_size'], exc, idem, fd=rwfd)
            if rwfd is not None:
                with contextlib.suppress(OSError):
                    os.close(rwfd)
            raise WatchError('E_VOL_READONLY', '写卷失败：%s' % exc)

        try:
            receipt = {
                'ok': True, 'v': PROTO_V, 'idem': idem, 'volume': vs.name,
                'offset': intent['pre_size'], 'length': len(payload),
                'entry_sha256': entry_sha,
                'body_sha256': body_sha,
                'vol_size': vs.size,
                'vol_digest': 'sha256:' + digest_after,
                'vol_digest_prev': 'sha256:' + digest_prev,
                'fsync': True, 'dup': False, 'committed_at': at,
            }
            self.receipts[(vs.name, idem)] = receipt
            self.idem_sha[(vs.name, idem)] = body_sha
            return ok(receipt)
        finally:
            if rwfd is not None:
                with contextlib.suppress(OSError):
                    os.close(rwfd)

    def _repair_state(self, req):
        """把账态与闸一起收尾到与卷一致：核 digest、封 444、清残留哨兵、写账态。
        Finish both state and seal for an already-committed entry; never touch bytes."""
        vs = self._volume(req)
        if vs.fatal:
            raise WatchError(vs.fatal_code, vs.fatal)
        if not self.gate or not self.gate_state or not vs.numbered:
            raise WatchError('E_CONFIG', '未接真闸/账态，不能 repair_state')
        idem = str(req.get('idem') or '')
        want = str(req.get('vol_digest') or '')
        if not idem or not want:
            raise WatchError('E_BAD_FRAME', 'repair_state 须带 idem + vol_digest')
        actual_sha = self._file_sha(vs.path)
        chain_ok = self._chain_matches_disk(vs, want)
        if not chain_ok:
            raise WatchError(
                'E_STALE',
                '卷指纹不符；核对的是 journal 重放出的链指纹，不是当前文件哈希；'
                '当前文件 sha 仅作比对信息。拒绝写账态',
                current_digest='sha256:' + actual_sha,
                current_size=os.path.getsize(vs.path))
        issue = self.gate.sentinel_issue(vs.path)
        if issue and issue[0] == 'live':
            raise WatchError('E_BUSY', '开闸哨兵仍在：%s' % issue[1])
        try:
            self._seal_and_write_state(vs, 'watchd repair idem=%s' % idem)
        except Exception as exc:                      # noqa: BLE001
            raise self._gate_state_error(
                _GateStateFailure('repair_state 写账态失败：%s' % exc, True,
                                  {'error': str(exc), 'idem': idem}), {
                    'vol': vs.name, 'idem': idem, 'pre_size': None, 'len': None,
                    'entry_sha256': None, 'digest_after': vs.digest,
                }, True)
        if issue and issue[0] == 'stale':
            s = self.gate.read_sentinel(vs.path)
            if s:
                self.gate.archive_sentinel(vs.path, s, 'watchd repair_state')
            self.gate.clear_sentinel(vs.path)
        good, why = self.gate.verify(vs.path,
                                     state=self.gate.read_state(self.gate_state))
        if not good:
            raise self._gate_state_error(
                _GateStateFailure('repair_state 后 verify 仍不过：%s' % why, True,
                                  {'error': why, 'idem': idem}), {
                    'vol': vs.name, 'idem': idem, 'pre_size': None, 'len': None,
                    'entry_sha256': None, 'digest_after': vs.digest,
                }, True)
        rec = (self.receipts.get((vs.name, idem))
               or self.head_receipts.get((vs.name, idem)) or {})
        off = rec.get('offset')
        return ok({
            'ok': True, 'v': PROTO_V, 'volume': vs.name, 'idem': idem,
            'repaired': True,
            'offset': off,
            'length': rec.get('length', rec.get('entry_bytes')),
            'entry_sha256': rec.get('entry_sha256'),
            'vol_digest': want, 'vol_sha256': 'sha256:' + actual_sha,
            'state_path': self.gate_state,
            'offset_reason': None if off is not None else 'no_receipt',
        })

    def _refresh_head(self, req):
        """定长原位覆写卷首（offset 0）；只写字节、不解析卷首语义。
        Fixed-length in-place head overwrite at offset 0; never parses head semantics.
        ★ 只支持 `os.pwrite(fd, blk, 0)` 这一种模式。调用方若用「临时件 + os.replace」
          换了 inode，本进程持有的仍是旧 inode：写前写后都比 (dev,ino)，不等即拒。
        ★ Length must stay identical (`len(head) == head_len`); otherwise refuse with
          E_HEAD_LEN and zero writes. No variable-length whole-file replacement."""
        vs = self._volume(req)
        if vs.fatal:
            raise WatchError(vs.fatal_code, vs.fatal)
        idem = str(req.get('idem') or '')
        if not IDEM_RE.match(idem):
            raise WatchError('E_BAD_FRAME', 'idem 须 16–64 字符 [A-Za-z0-9_-]')
        head = req.get('head')
        if not isinstance(head, str) or not head:
            raise WatchError('E_BAD_FRAME', '缺字段 head')
        if req.get('head_len') is None:
            raise WatchError('E_BAD_FRAME', '缺字段 head_len')
        try:
            old_len = int(req['head_len'])
        except (TypeError, ValueError):
            raise WatchError('E_BAD_FRAME', 'head_len 须为整数') from None
        blk = head.encode('utf-8')
        reg = vs.head_len
        if reg is None or vs.head_sha is None:
            raise WatchError(
                'E_HEAD_UNKNOWN',
                '该卷卷首长度/指纹未登记，刷新卷首需先由人确认长度；'
                '本操作只支持值守端自己初始化过的卷，零写')
        if old_len != reg:
            raise WatchError(
                'E_HEAD_LEN',
                '卷首长度必须等于登记的卷首长度：登记 %d B，本次 %d B；零写'
                % (reg, old_len))
        if len(blk) != old_len:
            raise WatchError(
                'E_HEAD_LEN',
                '新卷首字节数必须等于登记的卷首长度：登记 %d B，新 %d B；零写'
                % (reg, len(blk)))
        if old_len > vs.size:
            raise WatchError(
                'E_HEAD_LEN',
                '登记的卷首长度 %d B 超过当前卷长 %d B；零写'
                % (old_len, vs.size))
        cur_head = os.pread(vs.fd, old_len, 0)
        if len(cur_head) != old_len or sha256_hex(cur_head) != vs.head_sha:
            raise WatchError(
                'E_HEAD_LEN',
                '当前卷首与登记的卷首指纹不符（可能被外部改过）；零写')

        head_sha = sha256_hex(blk)
        dup = self.head_receipts.get((vs.name, idem))
        if dup:
            if dup.get('head_sha256') != head_sha:
                raise WatchError('E_IDEM_CONFLICT',
                                 '同 idem 不同卷首内容·本次零写')
            out = dict(dup)
            out['dup'] = True
            return ok(out)
        if (vs.name, idem) in self.receipts:
            raise WatchError('E_IDEM_CONFLICT',
                             '同 idem 已用于 append·本次零写')

        self._raise_replaced(vs)
        old_head = os.pread(vs.fd, old_len, 0)
        if len(old_head) != old_len:
            raise WatchError('E_HEAD_LEN', '读不到 %d B 卷首；零写' % old_len)
        old_digest = vs.digest
        old_head_sha = vs.head_sha
        size0 = vs.size
        intent = {'vol': vs.name, 'idem': idem, 'pre_size': 0, 'len': len(blk),
                  'entry_sha256': head_sha, 'digest_after': None}

        rwfd = None
        state_written = False

        def restore():
            os.pwrite(rwfd, old_head, 0)
            os.fsync(rwfd)
            self._scan(vs)
            vs.head_sha = old_head_sha

        try:
            with self._gate_scope(vs, None):
                rwfd = self._open_rw(vs)
                a, b = os.fstat(rwfd), os.fstat(vs.fd)
                if (a.st_dev, a.st_ino) != (b.st_dev, b.st_ino):
                    raise WatchError(
                        'E_VOL_REPLACED',
                        '卷文件已被整档替换（inode 已变）：refresh_head 只支持定长 pwrite，'
                        '拒绝临时件 + os.replace，零写')
                os.pwrite(rwfd, blk, 0)
                os.fsync(rwfd)
                if os.pread(rwfd, len(blk), 0) != blk:
                    restore()
                    self._rollback(vs, size0, 'refresh_head 写后自检失败',
                                   idem, fd=rwfd)
                    vs.fatal_code = 'E_SELFCHECK'
                    vs.fatal = '写后自检失败：%s 卷首' % vs.name
                    raise WatchError('E_SELFCHECK', vs.fatal)
                if self._root_replaced(vs):
                    restore()
                    self._rollback(vs, size0, 'refresh_head 期间账本根被替换',
                                   idem, fd=rwfd)
                    raise WatchError(
                        'E_ROOT_REPLACED',
                        '刷首期间账本根被替换：%s·零回执' % vs.name)
                if self._volume_replaced(vs):
                    restore()
                    self._rollback(vs, size0, 'refresh_head 期间卷被替换',
                                   idem, fd=rwfd)
                    raise WatchError(
                        'E_VOL_REPLACED',
                        '刷首期间卷文件被替换：%s·零回执' % vs.name)
                self._scan(vs)
                vs.head_sha = head_sha
                intent['digest_after'] = vs.digest
                # H 是链检查点：repair_state 重放时据此把链基重锚到刷首后的整卷 sha。
                try:
                    self._journal_append({
                        't': 'H', 'vol': vs.name, 'idem': idem, 'at': _now_iso(),
                        'head_len': len(blk), 'head_sha256': head_sha,
                        'size': vs.size, 'digest_prev': old_digest,
                        'digest_after': vs.digest,
                    })
                except Exception as exc:                  # noqa: BLE001
                    restore()
                    raise WatchError('E_JOURNAL_WRITE',
                                     '刷首未落账：%s（卷首已回滚）' % exc) from None
                if self._gate_state_path(vs):
                    try:
                        self._seal_and_write_state(
                            vs, 'watchd refresh_head idem=%s' % idem)
                        state_written = True
                    except Exception as exc:              # noqa: BLE001
                        restore()
                        self._journal_append({
                            't': 'HA', 'vol': vs.name, 'idem': idem,
                            'at': _now_iso(), 'why': '账态写失败'})
                        raise _GateStateFailure(
                            '账态写失败（卷首已回滚、账态未变）：%s' % exc,
                            committed=False,
                            detail={'idem': idem, 'volume': vs.name,
                                    'error': str(exc)}) from None
                self._write_head_registration(vs)
        except _GateStateFailure as exc:
            if rwfd is not None:
                with contextlib.suppress(OSError):
                    os.close(rwfd)
            raise self._gate_state_error(exc, intent, False)
        except WatchError:
            if rwfd is not None:
                with contextlib.suppress(OSError):
                    os.close(rwfd)
            raise
        except Exception as exc:                          # noqa: BLE001
            if state_written:
                if rwfd is not None:
                    with contextlib.suppress(OSError):
                        os.close(rwfd)
                raise self._gate_state_error(
                    _GateStateFailure('封闸失败：%s' % exc, True,
                                      {'error': str(exc)}), intent, True)
            if rwfd is not None:
                with contextlib.suppress(Exception):
                    restore()
                with contextlib.suppress(OSError):
                    os.close(rwfd)
            raise WatchError('E_VOL_READONLY', '刷首失败：%s' % exc)

        receipt = {
            'ok': True, 'v': PROTO_V, 'idem': idem, 'volume': vs.name,
            'refreshed': True, 'head_bytes': len(blk), 'head_sha256': head_sha,
            'offset': 0, 'length': len(blk),
            'vol_size': vs.size,
            'vol_digest': 'sha256:' + vs.digest,
            'vol_digest_prev': 'sha256:' + old_digest,
            'state_path': self.gate_state if self._gate_state_path(vs) else None,
            'fsync': True, 'dup': False, 'committed_at': _now_iso(),
        }
        self.head_receipts[(vs.name, idem)] = receipt
        if rwfd is not None:
            with contextlib.suppress(OSError):
                os.close(rwfd)
        return ok(receipt)

    def _attachment(self, vs, req, body_b, no, line):
        if len(body_b) <= self.max_body:
            return None, body_b.decode('utf-8')
        summary = str(req.get('summary') or '')
        if not summary:
            raise WatchError('E_NEED_SUMMARY',
                             '正文 %d B 超 max_body=%d，须给 summary'
                             % (len(body_b), self.max_body))
        if len(summary.encode('utf-8')) > self.max_body:
            raise WatchError('E_NEED_SUMMARY', 'summary 超 max_body')
        yyyymm = time.strftime('%Y%m')
        rel_dir = '附件/%s' % yyyymm
        att_root = os.path.join(vs.dir, '附件')
        abs_dir = os.path.join(att_root, yyyymm)
        # 多级目录逐级落盘：新建「附件/」要 fsync 卷目录，新建月份目录要 fsync「附件/」；
        # 否则掉电可能丢整个月目录，条目在而附件指针悬空。已存在的层级不重复 fsync。
        # Persist each newly created level's *parent* entry; existing levels are not re-fsynced.
        if not os.path.isdir(att_root):
            os.makedirs(att_root, exist_ok=True)
            _fsync_dir(vs.dir)
        if not os.path.isdir(abs_dir):
            os.makedirs(abs_dir, exist_ok=True)
            _fsync_dir(att_root)
        base = '%s-%s' % (no if no is not None else 'L%d' % line, _slug(req['title']))
        name, n = base, 1
        while os.path.exists(os.path.join(abs_dir, name)):
            n += 1
            name = '%s-%d' % (base, n)
        rel = '%s/%s' % (rel_dir, name)
        tmp = os.path.join(abs_dir, '.tmp-%s-%d' % (os.urandom(4).hex(), os.getpid()))
        try:
            with open(tmp, 'wb') as f:
                f.write(body_b)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, os.path.join(abs_dir, name))
            _fsync_dir(abs_dir)
        except OSError as exc:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise WatchError('E_ATTACHMENT', '附件写失败：%s' % exc)
        return {'path': rel, 'sha256': sha256_hex(body_b), 'bytes': len(body_b)}, summary

    def _gate_scope(self, vs, no):
        if self.gate is not None and vs.numbered:
            return self.gate.permit(vs.path, intent=no)
        return contextlib.nullcontext()

    def _reserve(self, req):
        vs = self._volume(req)
        if not vs.numbered:
            raise WatchError('E_TICKET', '无号卷不发票')
        if not str(req.get('author') or '').strip():
            raise WatchError('E_BAD_FRAME', '缺 author')
        no = max(vs.last_no, vs.max_no) + 1
        vs.last_no = no
        at = _now_iso()
        rec = {'t': 'T', 'vol': vs.name, 'no': no, 'who': req['author'],
               'title': req.get('title', ''), 'at': at}
        self._journal_append(rec)
        vs.tickets[no] = {'no': no, 'vol': vs.name, 'who': req['author'],
                          'title': req.get('title', ''), 'state': 'reserved',
                          'at': at}
        return ok({'ticket': no, 'no': no,
                   'cite': '#%d @%s · %s' % (no, _now_str(True), req['author'])})

    def _burn(self, req):
        vs = self._volume(req)
        no = int(req.get('ticket') or 0)
        t = vs.tickets.get(no)
        if not t or t['state'] != 'reserved':
            raise WatchError('E_TICKET', '票不可废：%r' % req.get('ticket'))
        t['state'] = 'burned'
        self._journal_append({'t': 'B', 'vol': vs.name, 'no': no, 'at': _now_iso()})
        return ok({'ticket': no, 'state': 'burned'})

    # ---- header sidecar ----
    def _write_header(self, vs):
        try:
            if vs.header_fd is None:
                vs.header_fd = os.open(vs.header_path,
                                       os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
                _fsync_dir(vs.dir)    # 新建卷首 sidecar：目录项也落盘
            tail_n = min(4096, vs.size)
            tail = os.pread(vs.fd, tail_n, vs.size - tail_n)
            vs.header_seq += 1
            rec = {
                'v': 1, 'seq': vs.header_seq, 'at': _now_iso(),
                'vol_size': vs.size, 'total_lines': vs.total_nl + 1,
                'total_entries': vs.total_entries,
                'numbered': vs.numbered_entries,
                'unnum': vs.total_entries - vs.numbered_entries,
                'min_no': vs.min_no, 'max_no': vs.max_no,
                'last_no': vs.last_no, 'last_time': vs.last_time,
                'legacy_block_sha256': vs.legacy_block_sha,
                'head_len': vs.head_len,
                'head_sha': vs.head_sha,
                'tail_sha256': sha256_hex(tail),
                'vol_digest': 'sha256:' + vs.digest,
                'prev': vs.header_prev,
                'idem_count': self.journal_count,
                'idem_head': self.journal_head,
                'idem_prev': (self.journal_chain[-2]
                              if self.journal_count >= 2 else ''),
            }
            raw = json.dumps(rec, ensure_ascii=False, sort_keys=True).encode('utf-8')
            os.write(vs.header_fd, raw + b'\n')
            os.fsync(vs.header_fd)
            vs.header_prev = sha256_hex(raw)
            vs.header_last = rec
        except Exception as exc:                     # noqa: BLE001
            sys.stderr.write('⚠ 卷首头追加失败（%s）：%s\n' % (vs.name, exc))

    def _write_head_registration(self, vs):
        """登记卷首长度/指纹；不带 idem_* 锚点，恢复期不当写账锚点用。"""
        try:
            if vs.header_fd is None:
                vs.header_fd = os.open(vs.header_path,
                                       os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
                _fsync_dir(vs.dir)
            vs.header_seq += 1
            rec = {
                'v': 1, 'seq': vs.header_seq, 'at': _now_iso(),
                'kind': 'head_init', 'vol_size': vs.size,
                'head_len': vs.head_len,
                'head_sha': vs.head_sha,
                'legacy_block_sha256': vs.legacy_block_sha,
                'prev': vs.header_prev,
            }
            raw = json.dumps(rec, ensure_ascii=False, sort_keys=True).encode('utf-8')
            os.write(vs.header_fd, raw + b'\n')
            os.fsync(vs.header_fd)
            vs.header_prev = sha256_hex(raw)
            vs.header_last = rec
        except Exception as exc:                     # noqa: BLE001
            sys.stderr.write('⚠ 卷首头登记失败（%s）：%s\n' % (vs.name, exc))

    # ---- shutdown ----
    def stop(self):
        try:
            self.q.put_nowait(None)
        except queue.Full:
            self.q.put(None)

    def _shutdown(self):
        if self.journal:
            self.journal.close()
        if self.terminal:
            self.terminal.close()
        if self.terminal_anchor:
            self.terminal_anchor.close()
        if self.repair:
            self.repair.close()
        for vs in self.volumes.values():
            if vs.header_fd is not None:
                with contextlib.suppress(OSError):
                    os.close(vs.header_fd)
                vs.header_fd = None
            if vs.fd is not None:
                with contextlib.suppress(OSError):
                    os.close(vs.fd)
                vs.fd = None
        seen = set()
        for vs in self.volumes.values():
            if id(vs.lr) in seen:
                continue
            seen.add(id(vs.lr))
            with contextlib.suppress(Exception):
                vs.lr.release()
            with contextlib.suppress(Exception):
                vs.root.close()
        if self.extra_lock_fd is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(self.extra_lock_fd, fcntl.LOCK_UN)
                os.close(self.extra_lock_fd)
            self.extra_lock_fd = None


# ── server ────────────────────────────────────────────────────────────
def handle_request(app, req):
    if not isinstance(req, dict):
        raise WatchError('E_BAD_FRAME', '请求须是 JSON 对象')
    if req.get('v') != PROTO_V:
        raise WatchError('E_VERSION', '协议版本不支持：%r' % req.get('v'))
    if not hmac.compare_digest(str(req.get('token') or ''), app.token):
        raise WatchError('E_UNAUTH', 'token 缺失或错误')
    op = req.get('op')
    w = app.writer
    if op in ('append', 'append_raw', 'reserve', 'burn', 'repair_state',
              'refresh_head'):
        job = {'op': op, 'req': req, 'event': threading.Event(), 'result': None}
        try:
            w.q.put_nowait(job)
        except queue.Full:
            raise WatchError('E_BUSY', '队列满')
        if not job['event'].wait(60):
            raise WatchError('E_INTERNAL', 'writer 超时')
        res = job['result']
        if res.get('ok'):
            return res
        raise WatchError(res['code'], res['message'], **(res.get('detail') or {}))
    if op == 'ping':
        return ok({'pong': True})
    if op == 'stat':
        name = req.get('volume')
        if name:
            vs = w.volumes.get(name)
            if vs is None:
                raise WatchError('E_UNKNOWN_VOLUME', '卷不在配置卷表')
            return ok(_stat(vs))
        return ok({'volumes': {n: _stat(v) for n, v in w.volumes.items()}})
    if op == 'tail':
        vs = w.volumes.get(req.get('volume'))
        if vs is None:
            raise WatchError('E_UNKNOWN_VOLUME', '卷不在配置卷表')
        n = max(0, min(int(req.get('bytes', 4096)), 65536))
        off = vs.size - n if vs.size > n else 0
        data = os.pread(vs.fd, vs.size - off, off)   # 同一卷句柄，不按路径重开
        return ok({'volume': vs.name, 'offset': vs.size - len(data),
                   'size': vs.size, 'sha256': sha256_hex(data),
                   'text': data.decode('utf-8', 'replace')})
    raise WatchError('E_BAD_FRAME', '未知 op：%r' % op)


def _stat(vs):
    return {'volume': vs.name, 'path': vs.path, 'numbered': vs.numbered,
            'vol_size': vs.size, 'vol_digest': 'sha256:' + vs.digest,
            'last_no': vs.last_no, 'total_lines': vs.total_nl + 1,
            'total_entries': vs.total_entries,
            'recovering': False, 'header': vs.header_last}


class _Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.connection.settimeout(30)
        try:
            line = self.rfile.readline(MAX_FRAME + 1)
            if not line:
                return
            if len(line) > MAX_FRAME:
                raise WatchError('E_TOO_LARGE', '帧超限')
            try:
                req = decode_frame(line)
            except (json.JSONDecodeError, UnicodeDecodeError):
                raise WatchError('E_BAD_FRAME', 'JSON 解析失败')
            resp = handle_request(self.server.app, req)
        except WatchError as exc:
            resp = err(exc)
        except Exception as exc:                     # noqa: BLE001
            traceback.print_exc()
            resp = err(WatchError('E_INTERNAL', str(exc)))
        try:
            self.wfile.write(encode_frame(resp))
            self.wfile.flush()
        except OSError:
            pass


class _UnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    request_queue_size = 256          # 常态 100 并发；默认 backlog=5 会直接拒连


class _TCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 256


class App:
    def __init__(self, writer, token):
        self.writer = writer
        self.token = token


def make_server(cfg, app):
    if cfg.get('socket'):
        path = os.path.abspath(os.path.expanduser(cfg['socket']))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with contextlib.suppress(OSError):
            os.unlink(path)
        srv = _UnixServer(path, _Handler)
        os.chmod(path, 0o600)
        srv.app = app
        return srv, path, None
    host, port = cfg['listen'].rsplit(':', 1)
    if host not in ('127.0.0.1', '::1', 'localhost'):
        if not app.token:
            raise WatchError('E_UNAUTH', '非回环监听必须带 token')
    srv = _TCPServer((host, int(port)), _Handler)
    srv.app = app
    return srv, None, (host, int(port))


def _emit_err(exc):
    sys.stderr.write(json.dumps(err(exc), ensure_ascii=False) + '\n')


def main(argv=None):
    ap = argparse.ArgumentParser(description='daybook 值守端（唯一写者）')
    ap.add_argument('--config', required=True, help='JSON 配置')
    args = ap.parse_args(argv)
    try:
        cfg = load_config(args.config)
        token = read_token(cfg)
    except Exception as exc:                         # noqa: BLE001
        _emit_err(WatchError('E_INTERNAL', str(exc)))
        return 2
    writer = Writer(cfg)
    writer.start()
    if not writer.ready.wait(30):
        _emit_err(WatchError('E_INTERNAL', '启动超时'))
        return 2
    if writer.start_error is not None:
        exc = writer.start_error
        code = exc.code if isinstance(exc, WatchError) else 'E_INTERNAL'
        _emit_err(WatchError(code, str(exc)))
        writer.stop()
        return 2
    try:
        server, sock_path, addr = make_server(cfg, App(writer, token))
    except Exception as exc:                         # noqa: BLE001
        _emit_err(WatchError('E_INTERNAL', str(exc)))
        writer.stop()
        return 2

    def _stop(signum, frame):                        # noqa: ARG001
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)
    where = sock_path or ('%s:%d' % addr)
    sys.stderr.write('值守端就绪：%s（%d 卷）\n' % (where, len(writer.volumes)))
    sys.stderr.flush()
    try:
        server.serve_forever(poll_interval=0.2)
    finally:
        server.server_close()
        writer.stop()
        writer.join(10)
        if sock_path:
            with contextlib.suppress(OSError):
                os.unlink(sock_path)
    return 0


if __name__ == '__main__':
    sys.exit(main())
