#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: MIT
"""值守端协议常量与纯函数（客户端与服务端共用·零第三方依赖）
Shared constants and pure helpers for the watch daemon and its clients.
本件**不得** import safeio / 落条 / append_one：客户端只靠它组包，绝不本地写。
"""
import hashlib
import json
import re

PROTO_V = 1
DEFAULT_MAX_BODY = 4096
DEFAULT_MAX_ENTRY = 1024 * 1024
DEFAULT_QUEUE_MAX = 256
MAX_FRAME = DEFAULT_MAX_ENTRY + 65536

IDEM_RE = re.compile(r'^[A-Za-z0-9_-]{16,64}$')
HEAD_RE = re.compile(
    r'^(?:\[#(\d+)\][ ]*)?\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}(?::\d{2})?)\]')

# 协议码 → CLI 退出码（2/6 沿用 errors.py，69/75/77 为 sysexits）
EXIT_CODES = {
    'E_NO_DAEMON': 69,
    'E_UNAUTH': 77,
    'E_LOCK_TIMEOUT': 75,
    'E_STALE': 75,
    'E_BUSY': 75,
    'E_RECOVERING': 75,
    'E_INTERNAL': 6,
    'E_GATE_STATE': 6,
    'E_VOL_READONLY': 6,
    'E_VOL_REPLACED': 6,
    'E_CHECKSUM': 6,
    'E_ATTACHMENT': 6,
    'E_SELFCHECK': 6,
    'E_ROOT_REPLACED': 6,
    'E_LEDGER_INTEGRITY': 6,
    'E_JOURNAL_CORRUPT': 6,
    'E_JOURNAL_WRITE': 6,
    'E_IDEM_CONFLICT': 2,
    'E_HEAD_LEN': 2,
    'E_HEAD_UNKNOWN': 2,
}


class WatchError(Exception):
    """协议错误：码 + 文案 + 附加字段。服务端转 JSON，客户端映射退出码。"""

    def __init__(self, code, message, **detail):
        self.code = code
        self.message = message
        self.detail = detail
        super().__init__('%s: %s' % (code, message))


def exit_code(code):
    return EXIT_CODES.get(code, 2)


def sha256_hex(data):
    if isinstance(data, str):
        data = data.encode('utf-8')
    return hashlib.sha256(data).hexdigest()


def chain_digest(prev_hex, entry_hex):
    """D_k = sha256(D_{k-1} || entry_sha256_k)，按追加序。
    D_0 是整卷字节的 sha256；客户端拿回执逐条续算即可验连续。"""
    return hashlib.sha256(bytes.fromhex(prev_hex) + bytes.fromhex(entry_hex)).hexdigest()


def encode_frame(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True).encode('utf-8') + b'\n'


def decode_frame(line):
    if isinstance(line, bytes):
        line = line.decode('utf-8', 'replace')
    return json.loads(line)


def ok(payload=None):
    out = {'ok': True, 'v': PROTO_V}
    if payload:
        out.update(payload)
    return out


def err(exc):
    out = {'ok': False, 'v': PROTO_V, 'code': exc.code, 'message': exc.message}
    if exc.detail:
        out['detail'] = exc.detail
    return out
