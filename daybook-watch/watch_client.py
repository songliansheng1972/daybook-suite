#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: MIT
"""值守端客户端（v2）· 只组包，不写文件
Watch client: builds requests only; it never touches a volume.
★ 本件不得 import safeio / 落条 / append_one（规格 §1 禁止自动降级）。
"""
import argparse
import json
import os
import socket
import sys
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
_IDEM_KEEP = 32


def _idem_state_path(args):
    """跨进程幂等号暂存：默认 ~/.daybook/watch_idem.json，可用环境变量覆盖。
    Cross-process pending-idem store: ~/.daybook/watch_idem.json by default, env-overridable."""
    return (os.environ.get(_IDEM_ENV)
            or os.path.join(os.path.expanduser('~'), '.daybook', 'watch_idem.json'))


def _load_idem_state(path):
    try:
        with open(path, encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_idem_state(path, state):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    tmp = '%s.tmp-%d' % (path, os.getpid())
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(state, f, ensure_ascii=False, sort_keys=True)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def session_idem(args, fingerprint=None):
    """本次会话的幂等号：有 --idem 原样用；没给则同一载荷跨进程沿用同一个号。
    The session idempotency key: use --idem when given; otherwise reuse one key per payload
    across processes, so a rerun after a lost receipt lands only once.
    ★ 号在发请求**之前**落盘；拿到回执才清。失败/超时保留，下一次同载荷重跑照抄。
    ★ The key is persisted **before** sending and cleared only on a receipt. A failure/timeout
      keeps it, so the next identical run from any process reuses it."""
    idem = getattr(args, 'idem', None) or getattr(args, '_idem_session', None)
    if idem:
        return idem
    path = _idem_state_path(args)
    state = _load_idem_state(path) if fingerprint else {}
    idem = state.get(fingerprint) if fingerprint else None
    if not isinstance(idem, str) or not idem:
        idem = uuid.uuid4().hex
        if fingerprint:
            state[fingerprint] = idem
            if len(state) > _IDEM_KEEP:
                for k in list(state)[:-_IDEM_KEEP]:
                    state.pop(k, None)
            try:
                _save_idem_state(path, state)
            except OSError:
                pass
    setattr(args, '_idem_session', idem)
    return idem


def forget_idem(args):
    """拿到回执后清掉该载荷的待重试号；异常路径不清（重跑沿用）。
    Drop the pending key once a receipt is in hand; never clear it on the failure path."""
    fp = getattr(args, '_idem_fp', None)
    if not fp or getattr(args, 'idem', None):
        return
    path = _idem_state_path(args)
    state = _load_idem_state(path)
    if fp in state:
        state.pop(fp, None)
        try:
            _save_idem_state(path, state)
        except OSError:
            pass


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
    return ap


def main(argv=None):
    args = build_parser().parse_args(argv)
    if not args.socket and not (args.host and args.port):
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
    if args.cmd == 'append':
        forget_idem(args)
    print(json.dumps(resp, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
