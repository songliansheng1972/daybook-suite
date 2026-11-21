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


def session_idem(args):
    """本次会话的幂等号：给了 --idem 就原样复用；没给只生成一次，同一 args 上重试不换号。
    The session idempotency key: reuse --idem when given; otherwise generate exactly once and
    reuse it for retries on the same args object (a CLI process is one session).
    ★ 回执丢失后重试必须沿用同一个号，否则会落两条同文条目。
    ★ A retry after a lost receipt must reuse this key, or the volume gets two identical entries."""
    idem = getattr(args, 'idem', None) or getattr(args, '_idem_session', None)
    if not idem:
        idem = uuid.uuid4().hex
        setattr(args, '_idem_session', idem)
    return idem


def cmd_append(args):
    body = _body(args).rstrip('\n')
    req = {
        'op': 'append', 'idem': session_idem(args),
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
                out['hint'] = '重试请沿用原 --idem %s（不要换号）' % idem
        print(json.dumps(out, ensure_ascii=False))
        return exit_code(exc.code)
    print(json.dumps(resp, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
