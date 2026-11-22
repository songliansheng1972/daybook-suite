#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: MIT
"""值守端进程内客户端（只发请求，不写本地卷）。
In-process watch client: sends requests only; it never writes a local volume.

与 `daybook-watch/watch_client.py` 的 CLI 客户端同协议；本件供 MCP／落条在进程内调用，
因此不依赖 sys.argv，也不做任何本地直写回退。
Same protocol as the CLI client; this module is for in-process MCP/落条 callers, so it has
no sys.argv dependency and no local-write fallback.
"""
import hashlib
import json
import os
import socket

PROTO_V = 1
MAX_FRAME = 1024 * 1024 + 65536


class WatchError(Exception):
    def __init__(self, code, message):
        self.code = code
        self.message = message
        super().__init__('%s: %s' % (code, message))


def _token(token_file):
    p = os.path.expanduser(token_file or '')
    if not p:
        raise WatchError('E_UNAUTH', '缺 token_file')
    try:
        with open(p, encoding='utf-8') as f:
            tok = f.read().strip()
    except OSError as exc:
        raise WatchError('E_UNAUTH', '读不到 token_file：%s' % exc)
    if not tok:
        raise WatchError('E_UNAUTH', 'token_file 为空')
    return tok


def send_request(socket_path, token_file, req, timeout=30):
    """发一请求、收一回执；连不上即 E_NO_DAEMON，绝不回落本地直写。
    Send one request; unreachable daemon ⇒ E_NO_DAEMON, never fall back to a local write."""
    body = dict(req)
    body.setdefault('v', PROTO_V)
    body.setdefault('token', _token(token_file))
    s = None
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(float(timeout))
        s.connect(os.path.expanduser(socket_path))
        s.sendall(json.dumps(body, ensure_ascii=False, sort_keys=True).encode('utf-8') + b'\n')
        line = s.makefile('rb').readline(MAX_FRAME + 1)
    except (FileNotFoundError, ConnectionRefusedError, socket.timeout, OSError) as exc:
        raise WatchError('E_NO_DAEMON', '值守端未启动或不可达：%s' % exc)
    finally:
        if s is not None:
            s.close()
    if not line:
        raise WatchError('E_INTERNAL', '值守端未回执')
    if len(line) > MAX_FRAME:
        raise WatchError('E_TOO_LARGE', '回执帧超限')
    try:
        resp = json.loads(line.decode('utf-8', 'replace'))
    except ValueError as exc:
        raise WatchError('E_INTERNAL', '回执不是 JSON：%s' % exc)
    if not resp.get('ok'):
        raise WatchError(resp.get('code', 'E_INTERNAL'), resp.get('message', ''))
    return resp


def append_raw(socket_path, token_file, volume, entry, idem=None, timeout=30):
    """整条字节 raw 透传：idem／body_sha256 都按整条字节算。
    Raw passthrough: idem/body_sha256 are both derived from the full entry bytes."""
    b = entry.encode('utf-8')
    h = hashlib.sha256(b).hexdigest()
    return send_request(socket_path, token_file, {
        'op': 'append_raw', 'volume': volume, 'idem': idem or h,
        'entry': entry, 'body_sha256': h,
    }, timeout=timeout)


def reserve(socket_path, token_file, volume, author, title='', timeout=30):
    return send_request(socket_path, token_file, {
        'op': 'reserve', 'volume': volume, 'author': author, 'title': title,
    }, timeout=timeout)


def burn(socket_path, token_file, volume, ticket, timeout=30):
    return send_request(socket_path, token_file, {
        'op': 'burn', 'volume': volume, 'ticket': int(ticket),
    }, timeout=timeout)


def refresh_head(socket_path, token_file, volume, head, head_len, idem, timeout=30):
    """定长原位刷卷首：head 字节数必须等于 head_len（原卷首占用）。
    Fixed-length head refresh; `head` must encode to exactly `head_len` bytes."""
    return send_request(socket_path, token_file, {
        'op': 'refresh_head', 'volume': volume, 'idem': idem,
        'head': head, 'head_len': int(head_len),
    }, timeout=timeout)


def repair_state(socket_path, token_file, volume, idem, vol_digest, timeout=30):
    return send_request(socket_path, token_file, {
        'op': 'repair_state', 'volume': volume, 'idem': idem,
        'vol_digest': vol_digest,
    }, timeout=timeout)
