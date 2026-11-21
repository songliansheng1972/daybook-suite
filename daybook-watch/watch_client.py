#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: MIT
"""值守端客户端（v2）· 只组包，不写文件
Watch client: builds requests only; it never touches a volume.
★ 本件不得 import safeio / 落条 / append_one 去写卷（规格 §1 禁止自动降级）；
  唯一的本机写路径是显式 `repair` 子命令（离线维护，须先停值守端）。
★ No safeio/append_one volume writes here (spec §1: no automatic fallback); the only local
  write path is the explicit `repair` maintenance subcommand (offline; stop the daemon first).
"""
import argparse
import json
import os
import re
import socket
import sys
import time
import uuid

from watch_proto import (
    MAX_FRAME, PROTO_V, WatchError, decode_frame, encode_frame, err, exit_code,
    sha256_hex,
)


def _token(args):
    if getattr(args, 'token', None):
        return args.token
    if getattr(args, 'token_file', None):
        with open(os.path.expanduser(args.token_file), encoding='utf-8') as f:
            return f.read().strip()
    raise WatchError('E_UNAUTH', '缺 token：给 --token 或 --token-file')


def request(args, req, timeout=30):
    """发一请求、收一回执。连接失败 → E_NO_DAEMON（客户端绝不本地写）。"""
    req = dict(req)
    req.setdefault('v', PROTO_V)
    req.setdefault('token', _token(args))
    try:
        if getattr(args, 'socket', None):
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(timeout)
            s.connect(os.path.expanduser(args.socket))
        else:
            s = socket.create_connection(
                (args.host, int(args.port)), timeout=timeout)
            s.settimeout(timeout)
    except (FileNotFoundError, ConnectionRefusedError, socket.timeout, OSError) as exc:
        raise WatchError('E_NO_DAEMON', '值守端未启动或不可达：%s' % exc)
    try:
        s.sendall(encode_frame(req))
        f = s.makefile('rb')
        line = f.readline(MAX_FRAME + 1)
    except socket.timeout:
        raise WatchError('E_INTERNAL', '等待回执超时（结果未知：可能已落也可能未落）'
                                       '·重试请沿用原 --idem，不要换号')
    finally:
        s.close()
    if not line:
        raise WatchError('E_INTERNAL', '值守端未回执')
    if len(line) > MAX_FRAME:
        raise WatchError('E_TOO_LARGE', '回执帧超限')
    resp = decode_frame(line)
    if not resp.get('ok'):
        raise WatchError(resp.get('code', 'E_INTERNAL'),
                         resp.get('message', ''), **(resp.get('detail') or {}))
    return resp


def _body(args):
    if args.body is not None:
        return args.body
    if args.body_file:
        with open(os.path.expanduser(args.body_file), encoding='utf-8') as f:
            return f.read()
    return sys.stdin.read()


_IDEM_ENV = 'DAYBOOK_WATCH_IDEM_FILE'
_IDEM_KEEP = 512
_IDEM_RE = re.compile(r'^[A-Za-z0-9_-]{16,64}$')


def _idem_base(args):
    """幂等号占位目录的基路径：默认 ~/.daybook/watch_idem，环境变量可覆盖。
    Base path of the per-fingerprint claim dir; ~/.daybook/watch_idem by default, env-overridable."""
    return (os.environ.get(_IDEM_ENV)
            or os.path.join(os.path.expanduser('~'), '.daybook', 'watch_idem'))


def _claim_path(args, fingerprint):
    return os.path.join(_idem_base(args) + '.d', fingerprint)


def _read_claim(path, tries=60):
    """读到有效号为止（赢家可能正在写）。返回 '' 表示存在但坏/空。
    Read until a valid key appears (the winner may still be writing); '' means bad/empty."""
    for i in range(tries):
        try:
            with open(path, encoding='utf-8') as f:
                v = f.read().strip()
        except (OSError, ValueError):
            return ''
        if _IDEM_RE.match(v):
            return v
        if i == tries - 1:
            return ''
        time.sleep(0.01)
    return ''


def _fsync_dir(path):
    """目录项落盘（创建/改名后）；只覆盖本机掉电语义，不保证网络盘。
    Persist a directory entry after create/rename; local power-loss semantics only, never a
    guarantee on network filesystems."""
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


def _backup_bad(path):
    stamp = time.strftime('%Y%m%d_%H%M%S')
    dst = '%s.bad.%s.%d' % (path, stamp, os.getpid())
    try:
        os.replace(path, dst)
        _fsync_dir(os.path.dirname(path))
        return dst
    except OSError:
        return None


def _prune_claims(d):
    """占位只增不减会撑爆目录：超过上限按 mtime 删最旧的（失败忽略）。
    Claims only grow; past the cap, drop the oldest by mtime (best effort)."""
    try:
        names = os.listdir(d)
    except OSError:
        return
    if len(names) <= _IDEM_KEEP:
        return
    rows = []
    for n in names:
        p = os.path.join(d, n)
        try:
            rows.append((os.stat(p).st_mtime, p))
        except OSError:
            pass
    rows.sort()
    for _m, p in rows[:len(rows) - _IDEM_KEEP]:
        try:
            os.unlink(p)
        except OSError:
            pass


def session_idem(args, fingerprint=None):
    """按载荷指纹**原子占位**取幂等号：O_CREAT|O_EXCL 抢到的人写号，抢不到的人读它。
    Atomically claim one key per payload fingerprint: the O_EXCL winner writes its key, the
    loser reads it. No read-modify-write of a shared table.
    ★ 占位不清：同载荷跨进程/跨时间默认沿用同号（重投即 dup）。要再落一条同文，
      必须显式给新的 --idem。这是为「双进程同时首投不重复」付的代价。
    ★ Claims persist: the same payload reuses the same key across processes and time. To
      append identical text again, pass a fresh --idem."""
    idem = getattr(args, 'idem', None) or getattr(args, '_idem_session', None)
    if idem:
        return idem
    if not fingerprint:
        idem = uuid.uuid4().hex
        setattr(args, '_idem_session', idem)
        return idem
    path = _claim_path(args, fingerprint)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
    except OSError as exc:
        idem = uuid.uuid4().hex
        sys.stderr.write('⚠ 幂等号目录不可用（%s），改用临时号 %s\n' % (exc, idem))
        setattr(args, '_idem_session', idem)
        return idem
    for _attempt in range(5):
        mine = uuid.uuid4().hex
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            seen = _read_claim(path)
            if seen:
                setattr(args, '_idem_session', seen)
                return seen
            bak = _backup_bad(path)        # 键存在但坏/空：备份后重抢，绝不静默绕过
            if bak:
                sys.stderr.write(
                    '⚠ 幂等号文件损坏已备份重建：%s → %s；'
                    '可能产生重复，请核对最近一条\n' % (path, bak))
                continue
            time.sleep(0.02)
            continue
        try:
            os.write(fd, mine.encode('ascii'))
            os.fsync(fd)
        finally:
            os.close(fd)
        _fsync_dir(os.path.dirname(path))     # 占位文件目录项也落盘
        setattr(args, '_idem_session', mine)
        _prune_claims(os.path.dirname(path))
        return mine
    idem = uuid.uuid4().hex
    sys.stderr.write('⚠ 幂等号占位连续失败，改用临时号 %s；重试请显式 --idem\n' % idem)
    setattr(args, '_idem_session', idem)
    return idem


def cmd_append(args):
    body = _body(args).rstrip('\n')
    fp = sha256_hex('\x00'.join(str(x if x is not None else '') for x in (
        args.volume, args.kind, args.title, args.author, body,
        getattr(args, 'to', None), getattr(args, 'summary', None),
        getattr(args, 'ticket', None))))
    args._idem_fp = fp
    req = {
        'op': 'append', 'idem': session_idem(args, fp),
        'volume': args.volume, 'kind': args.kind, 'title': args.title,
        'author': args.author, 'body': body,
        'body_sha256': sha256_hex(body),
    }
    for k in ('to', 'summary'):
        if getattr(args, k, None):
            req[k] = getattr(args, k)
    if args.ticket is not None:
        req['ticket'] = args.ticket
    if args.base_digest:
        req['base_digest'] = args.base_digest
    return request(args, req)


def cmd_reserve(args):
    return request(args, {'op': 'reserve', 'volume': args.volume,
                          'author': args.author, 'title': args.title or ''})


def cmd_burn(args):
    return request(args, {'op': 'burn', 'volume': args.volume, 'ticket': args.ticket})


def cmd_stat(args):
    req = {'op': 'stat'}
    if args.volume:
        req['volume'] = args.volume
    return request(args, req)


def cmd_tail(args):
    return request(args, {'op': 'tail', 'volume': args.volume, 'bytes': args.bytes})


def cmd_ping(args):
    return request(args, {'op': 'ping'})


def cmd_repair(args):
    """离线修复：不连值守端，直接按配置修可判定的截尾（值守端须先停）。
    `--rebuild-term`：备份后清空终态缓存（派生缓存）与其锚点，按主账意图+卷上字节重算。
    Offline repair: no daemon call; fixes only provable truncations (stop the daemon first).
    --rebuild-term backs up and clears the derived terminal cache and its anchor, then
    recomputes every F from the intent journal plus on-volume bytes."""
    import watchd
    return watchd.repair_config(args.config, rebuild_term=args.rebuild_term)


def build_parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument('--socket', help='AF_UNIX 套接字路径')
    common.add_argument('--host', help='TCP 主机（与 --port 同用）')
    common.add_argument('--port', type=int, default=0)
    common.add_argument('--token')
    common.add_argument('--token-file')
    ap = argparse.ArgumentParser(description='daybook 值守端客户端')
    sub = ap.add_subparsers(dest='cmd', required=True)

    p = sub.add_parser('append', parents=[common])
    p.add_argument('--volume', required=True)
    p.add_argument('--kind', required=True)
    p.add_argument('--title', required=True)
    p.add_argument('--author', required=True)
    p.add_argument('--body')
    p.add_argument('--body-file')
    p.add_argument('--summary')
    p.add_argument('--to')
    p.add_argument('--idem')
    p.add_argument('--ticket', type=int)
    p.add_argument('--base-digest')
    p.set_defaults(func=cmd_append)

    p = sub.add_parser('reserve', parents=[common])
    p.add_argument('--volume', required=True)
    p.add_argument('--author', required=True)
    p.add_argument('--title')
    p.set_defaults(func=cmd_reserve)

    p = sub.add_parser('burn', parents=[common])
    p.add_argument('--volume', required=True)
    p.add_argument('--ticket', type=int, required=True)
    p.set_defaults(func=cmd_burn)

    p = sub.add_parser('stat', parents=[common])
    p.add_argument('--volume')
    p.set_defaults(func=cmd_stat)

    p = sub.add_parser('tail', parents=[common])
    p.add_argument('--volume', required=True)
    p.add_argument('--bytes', type=int, default=4096)
    p.set_defaults(func=cmd_tail)

    p = sub.add_parser('ping', parents=[common])
    p.set_defaults(func=cmd_ping)

    p = sub.add_parser('repair')
    p.add_argument('--config', required=True, help='值守端配置文件；离线修复用，须先停值守端')
    p.add_argument('--rebuild-term', action='store_true',
                   help='备份后清空终态缓存（派生缓存）与其锚点，按主账意图+卷上字节重算')
    p.set_defaults(func=cmd_repair)
    return ap


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.cmd != 'repair' and not args.socket and not (args.host and args.port):
        print(json.dumps(err(WatchError('E_BAD_FRAME', '须给 --socket 或 --host/--port')),
                         ensure_ascii=False))
        return 2
    try:
        resp = args.func(args)
    except WatchError as exc:
        out = err(exc)
        if args.cmd == 'append':
            idem = getattr(args, '_idem_session', None) or getattr(args, 'idem', None)
            if idem:
                out['idem'] = idem
                out['hint'] = ('重试请沿用原 --idem %s，或原样重跑本命令'
                               '（同载荷会自动沿用同号）' % idem)
        print(json.dumps(out, ensure_ascii=False))
        return exit_code(exc.code)
    if args.cmd == 'repair':
        print(json.dumps(resp, ensure_ascii=False))
        return 0 if resp.get('boot') == 'ok' and not resp.get('unrepairable') else 6
    if args.cmd == 'append':
        idem = getattr(args, '_idem_session', None) or getattr(args, 'idem', None)
        if idem:
            resp.setdefault('idem', idem)
    print(json.dumps(resp, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
