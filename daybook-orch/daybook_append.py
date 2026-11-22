#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 手艺人老宋 <songliansheng@vip.sina.com>
"""Daybook · 并发写入器（多写者安全）
Daybook · concurrent writer (multi-writer safe)
原理：O_APPEND + 单次 write ≤ PIPE_BUF ⇒ POSIX 保证原子 ⇒ 无需锁。
Principle: O_APPEND + single write ≤ PIPE_BUF ⇒ POSIX guarantees atomicity ⇒ no lock needed.
用法：
Usage:
  python3 daybook_append.py <卷文件> <类> <标题> <作者> "正文"   # 标准条目（作者必填·无默认占位）
                                                              # standard entry (author mandatory, no placeholder default)
  python3 daybook_append.py <卷文件> <类> <标题> <作者>          # 正文从 stdin 读 · body from stdin
  echo "正文" | python3 daybook_append.py <卷文件> [<类> <标题> <作者>]
所有写者对同一卷并发调用都安全（每条必须 ≤ PIPE_BUF）。
Concurrent calls by all writers to the same volume are safe (each entry must be ≤ PIPE_BUF).
PIPE_BUF 由 os.pathconf(path, 'PC_PIPE_BUF') 动态探测：
PIPE_BUF is probed dynamically via os.pathconf(path, 'PC_PIPE_BUF'):
  Linux 通常 4096，macOS 通常 512。探测失败退保守值 4096。
  Linux is typically 4096, macOS typically 512. On probe failure fall back to the conservative value 4096.
作者 ID 红线：每条必带作者，可审可验可追。
Author ID iron rule: every entry must carry an author, auditable, verifiable and traceable.
★ 唯一落盘入口：CLI 与 MCP 都走本件 append_one，不许各自拼行。
★ Single landing entry: both the CLI and MCP go through append_one; no one formats lines elsewhere.
★ 作者位＝显示名（人读）；注册表 id 降为 [id=ag-…] 附注。作者位出现机器 id 即判红。
★ The author slot holds the display name (human-readable); the registry id is demoted to an
  [id=ag-…] annotation. A machine id in the author slot is red.
★ 未注册的名字允许写入：stderr 警告 + 附注 [未注册]（人记账不该先登记才能记事）。
★ Unregistered names are allowed: a stderr warning plus an [未注册] annotation.
★ 同卷口径机检：check_author_consistency() 只按 head_regex 锚定条目头，抓机器 id 与混用。
★ Per-volume convention check: check_author_consistency() anchors entry heads by head_regex only,
  and flags machine ids / mixed conventions.
★ conf 边界：本件不解析整份 conf，但根仍走 ledger_root（与 daybook.py / MCP 同源）；
  坏 conf ⇒ 配置错 2 且零落盘，不会回落 conf 目录继续写。
★ conf boundary: this file does not parse the whole conf, but its root still comes from
  ledger_root (shared with daybook.py / the MCP); a broken conf is a config error (2) and lands
  nothing — it never falls back to writing beside the conf.
"""
import io, os, re, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))   # 脚本所在（不再用作账本根兜底）/ script dir (never a root fallback)

FALLBACK_LIMIT = 4096          # POSIX PIPE_BUF 之保守值（探测失败兜底）· conservative POSIX PIPE_BUF value (fallback on probe failure)
import errors
PROMPT_TEMPLATE = '★ 本条超 {limit} 字节：POSIX 只保证 ≤ PIPE_BUF 之单次 write 原子。请拆条或改用加锁写入。\n'

# ── 作者口径（作者位＝显示名·id 只作附注）──────────────────────
# ── Author convention (author slot = display name · id is annotation only). ──
AUTHOR_ID_RE = re.compile(r'^ag-[0-9a-f]{16}$')          # 注册表 id 形态 · registry-id shape
AUTHOR_PLACEHOLDERS = frozenset(('', '未标', '_', '（未标）'))  # 未标占位 · unmarked placeholders
ENTRY_NO_RE = re.compile(r'^#\d+$')                      # 可选的 [#N] 条号前缀 · optional [#N] entry number
REG_BRACKET_RE = re.compile(r'\[([^\]]*)\]')
# 条头之后的结构/附注段：作者位到此为止（防「旧三段条目正文里的 [致=…] 被当作者」）
# Structural/annotation tokens after the head: the author slot ends here, so a body-level
# [致=…] in a legacy 3-part entry can never be mistaken for an author.
STRUCT_PREFIXES = ('致=', 'id=', 're=', 'sig=', 'thread=', '名=')
DEFAULT_HEAD_RE = re.compile(r'^(?:\[#\d+\][ ]*)?\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}(?::\d{2})?)\]')


def _head_tokens(line):
    """取行首连续的 [..] 段（遇到结构/附注段或正文即停）。返回 token 列表。
    Take the leading [..] tokens (stop at a structural/annotation token or the body)."""
    tokens, rest = [], line
    while rest.startswith('['):
        end = rest.find(']')
        if end < 0:
            break
        tok = rest[1:end]
        if tok.startswith(STRUCT_PREFIXES):
            break
        tokens.append(tok)
        rest = rest[end + 1:].lstrip(' ')
    return tokens


# 条目头必填四位：时间/类别/标题/作者（正文可选）· four required head slots
REQUIRED_FIELDS = ('时间', '类别', '标题', '作者')
TIME_SHAPE_RE = re.compile(r'^\d{4}-\d{2}-\d{2} \d{2}:\d{2}(?::\d{2})?$')


def incomplete_fields(line, head_regex=None):
    """补换行前检查行内必填字段；返回缺失字段名列表（空 = 齐全）。
    只用于「卷末行不完整」的**报告**，不改内容、不拦截。
    Check the required fields of a line that is about to be newline-padded; return the
    missing field names (empty = complete). Reporting only: never edits or rejects content."""
    head_re = re.compile(head_regex) if head_regex else DEFAULT_HEAD_RE
    if not head_re.match(line):
        return list(REQUIRED_FIELDS)
    tokens = _head_tokens(line)
    if tokens and ENTRY_NO_RE.match(tokens[0]):
        tokens = tokens[1:]
    have_time = bool(tokens) and bool(TIME_SHAPE_RE.match(tokens[0].strip()))
    slot = tokens[1:] if have_time else tokens
    missing = []
    if not have_time:
        missing.append('时间')
    for name, idx in (('类别', 0), ('标题', 1), ('作者', 2)):
        val = slot[idx].strip() if len(slot) > idx else ''
        if not val:
            missing.append(name)
    return missing


def last_line_info(path):
    """卷末行信息 → (是否缺末换行, 行号, 行文本)。缺换行时才数行号（异常路径，平时零成本）。
    Info about the last line → (missing trailing newline, line number, text). The line number
    is counted only when the newline is missing (an abnormal path; zero cost otherwise)."""
    if not os.path.exists(path):
        return False, 0, ''
    with open(path, 'rb') as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        if size <= 0:
            return False, 0, ''
        f.seek(size - 1)
        if f.read(1) == b'\n':
            return False, 0, ''
        start = max(0, size - 65536)
        f.seek(start)
        chunk = f.read()
    cut = chunk.rfind(b'\n')
    line_start = start + (cut + 1)
    text = chunk[cut + 1:].decode('utf-8', 'replace')
    lineno = 0
    with open(path, 'rb') as f:
        left = line_start
        while left > 0:
            take = min(1 << 20, left)
            left -= take
            f.seek(left)
            lineno += f.read(take).count(b'\n')
    return True, lineno + 1, text


def line_ending_at(path, end_off):
    """取以 end_off 结尾的那一行 → (行号, 行文本)。end_off 是补换行前该行的末字节位置。
    The line that ends at `end_off` → (line number, text). `end_off` is the byte just past the
    line (where the pad newline was written)."""
    if end_off <= 0:
        return 0, ''
    with open(path, 'rb') as f:
        start = max(0, end_off - 65536)
        f.seek(start)
        chunk = f.read(end_off - start)
        cut = chunk.rfind(b'\n')
        line_start = start + cut + 1
        lineno = 0
        left = line_start
        while left > 0:
            take = min(1 << 20, left)
            left -= take
            f.seek(left)
            lineno += f.read(take).count(b'\n')
    return lineno + 1, chunk[cut + 1:].decode('utf-8', 'replace')


def pad_notice(path, head_regex=None):
    """卷末无换行时给出 (需要补换行, stderr 文案)。缺字段必须点名，不得静默升格。
    When the volume lacks a trailing newline, return (needs padding, notice). Missing fields
    must be named — a residue line is never silently promoted to a normal entry."""
    need, lineno, text = last_line_info(path)
    if not need:
        return False, ''
    vol = os.path.basename(path)
    miss = incomplete_fields(text, head_regex)
    if miss:
        return True, ('★ 卷末行不完整·已补换行：卷=%s 行=%d 缺字段=%s 原行=%r\n'
                      % (vol, lineno, '、'.join(miss), text[:80]))
    return True, ('★ 卷末行不完整·已补换行：卷=%s 行=%d 缺字段=无（行完整）\n'
                  % (vol, lineno))


def classify_author(author):
    """作者口径归类：显示名 / 机器id / 未标。
    Classify an author value: display / machine-id / unmarked."""
    a = (author or '').strip()
    if a in AUTHOR_PLACEHOLDERS:
        return '未标'
    if AUTHOR_ID_RE.match(a):
        return '机器id'
    return '显示名'


def head_author(line):
    """从条目头取 (作者位显示名, 注册表 id 附注或 None, 是否带 [未注册])。
    Parse an entry head into (author display name, registry-id annotation or None,
    unregistered flag).
    ★ 唯一解析入口：钩子/机检都走这里，`[id=ag-…]` 与 `[未注册]` 都不会再被丢掉。
    ★ The single parser: both the hook and the consistency check go through it, so neither
      the `[id=ag-…]` nor the `[未注册]` annotation can ever be dropped again."""
    tokens = _head_tokens(line)
    if tokens and ENTRY_NO_RE.match(tokens[0]):
        tokens = tokens[1:]
    author = tokens[3] if len(tokens) > 3 else ''
    m = re.search(r'\[id=(ag-[0-9a-f]{16})\]', line)
    return author, (m.group(1) if m else None), ('[未注册]' in line)


def scan_author_cache(path, head_regex=None, start_byte=0, seed=None):
    """扫条目头作者位，返回可复用的缓存（kinds/n/lines/samples）。
    给出 seed（前缀已扫结果）且 start_byte 落在换行边界时，只扫新增部分——
    单条追加后的机检因此与卷长无关，不再每跑一遍全卷重解析。
    Scan entry-head author slots into a reusable cache (kinds/n/lines/samples).
    With a `seed` (the prefix already scanned) and `start_byte` on a line boundary,
    only the delta is scanned, so the post-append check no longer re-parses the
    whole volume on every run."""
    head_re = re.compile(head_regex) if head_regex else DEFAULT_HEAD_RE
    if seed:
        kinds = set(seed.get('kinds') or [])
        samples = list(seed.get('samples') or [])
        n = int(seed.get('n') or 0)
        lines = int(seed.get('lines') or 0)
    else:
        kinds, samples, n, lines = set(), [], 0, 0
    with open(path, 'rb') as fb:
        if start_byte:
            fb.seek(max(0, start_byte - 1))
            if fb.read(1) != b'\n':
                start_byte = 0          # 不在行边界：前缀不可信，整卷重扫
                kinds, samples, n, lines = set(), [], 0, 0
        fb.seek(start_byte)
        text = fb.read().decode('utf-8', 'replace')
    for line in text.splitlines():
        lines += 1
        if not head_re.match(line):
            continue          # 非条目头（含正文行）· not an entry head (body lines included)
        tokens = _head_tokens(line)
        if tokens and ENTRY_NO_RE.match(tokens[0]):
            tokens = tokens[1:]
        if len(tokens) < 4:
            continue          # 旧三段条目无作者位 · legacy 3-part head has no author slot
        author, _aid, _unreg = head_author(line)
        kind = classify_author(author)
        kinds.add(kind)
        n += 1
        if len(samples) < 200:
            samples.append([lines, author, kind])
    return {'kinds': sorted(kinds), 'n': n, 'lines': lines, 'samples': samples}


def author_verdict(cache):
    """把扫描缓存转成 (ok, detail)。
    Turn a scan cache into (ok, detail)."""
    kinds = list(cache.get('kinds') or [])
    samples = list(cache.get('samples') or [])
    n = int(cache.get('n') or 0)
    if '机器id' in kinds:
        return False, {'kinds': kinds, 'samples': samples,
                       'summary': '作者位出现机器 id（应为显示名）'}
    if len(kinds) <= 1:
        return True, {'kinds': kinds, 'samples': [],
                      'summary': '%s × %d 条' % (kinds[0] if kinds else '无条目', n)}
    return False, {'kinds': kinds, 'samples': samples,
                   'summary': '%s 混用' % '＋'.join(kinds)}


def check_author_consistency(path, head_regex=None):
    """机检：作者位必须是显示名；出现机器 id、或同卷混两种形态即报红。
    Machine check: the author slot must hold a display name; a machine id, or two
    conventions mixed in one volume, is red.
    返回 (ok, detail)；detail = {kinds, samples, summary}。
    Returns (ok, detail); detail = {kinds, samples, summary}.
    条目头只由 head_regex 锚定——正文里的 [注][甲][乙][老宋] 不会被当成条目。
    Entry heads are anchored by head_regex only, so body lines like [注][甲][乙][老宋]
    are never mistaken for entries.
    旧三段条目无作者位，不参与判定。
    Legacy 3-part heads have no author slot and take no part in the verdict."""
    try:
        return author_verdict(scan_author_cache(path, head_regex))
    except OSError as exc:
        return False, {'kinds': ['读失败'], 'samples': [(0, str(exc), '读失败')],
                       'summary': '读失败'}


def get_pipe_buf(path):
    """探测目标文件系统的 PIPE_BUF（POSIX 原子写阈值）。
    Probe the target filesystem's PIPE_BUF (the POSIX atomic-write threshold).
    文件存在则探文件本身；不存在则探其所在目录（同分区即同阈值）。
    If the file exists, probe the file itself; otherwise probe its directory (same partition ⇒ same threshold).
    探测失败（不支持 PC_PIPE_BUF 或路径不存在）退保守值 4096。
    On probe failure (PC_PIPE_BUF unsupported or path missing), fall back to the conservative value 4096."""
    try:
        target = path if os.path.exists(path) else (os.path.dirname(path) or os.curdir)
        return os.pathconf(target, 'PC_PIPE_BUF')
    except (OSError, ValueError):
        return FALLBACK_LIMIT


def build_entry(kind, title, msg, author='未标', to=None,
                author_id=None, unregistered=False, msg_id=None,
                re_ref=None, sig=None, now=None, root=None):
    """只拼条目字节、不落盘（值守端 raw 透传与 append_one 共用同一格式）。
    Render the entry bytes without writing (shared by append_one and the watch raw path)."""
    now = now or time.strftime('%Y-%m-%d %H:%M:%S')
    head = '[%s] [%s] [%s] [%s] ' % (now, kind, title, author)
    if author_id:
        head += '[id=%s] ' % author_id
    try:
        from instance import token as _inst_token
        _inst = _inst_token(root)
    except Exception:                                # noqa: BLE001
        _inst = None
    if _inst:
        head += '[实例=%s] ' % _inst
    if unregistered:
        head += '[未注册] '
    if msg_id:
        head += '[id=%s] ' % msg_id
    if re_ref:
        head += '[re=%s] ' % re_ref
    if sig:
        head += '[sig=%s] ' % sig
    if to:
        if isinstance(to, (list, tuple)):
            to_str = ','.join(to)
        else:
            to_str = str(to)
        head += '[致=%s] ' % to_str
    return head + msg.rstrip('\n') + '\n\n'


def append_one(path, kind, title, msg, author='未标', to=None,
               msg_id=None, re_ref=None, sig=None, now=None, author_id=None,
               unregistered=False, root=None):
    """原子追加一条（**唯一落盘入口**：CLI 与 MCP 共用）。to 为收件人列表或字符串·写入 [致=...] 段·不填即广播。
    Atomically append one entry (**the single landing entry**: shared by the CLI and the MCP). `to` is a recipient list or string · writes a [致=...] segment · broadcasts when omitted.
    格式：[时间] [类] [标题] [作者显示名] [id=ag-…] [未注册] [id=<条号>] [re=…] [sig=…] [致=汤姆,老宋] 正文
    Format: the tokens above plus the body text.

    author：作者位写**显示名**（人读）。
    author: the author slot holds the **display name** (human-readable).
    author_id：注册表 id 只作 [id=ag-…] 附注，不占作者位。
    author_id: the registry id is only an [id=ag-…] annotation, never the author slot.
    unregistered：未注册作者仍写入，附注 [未注册]（并已由调用方在 stderr 警告）。
    unregistered: unregistered authors are still written, annotated [未注册]
                  (the caller has already warned on stderr).

    msg_id / re_ref / sig：消息总线字段（显式条号、显式回应引用、条目签名）。
    msg_id / re_ref / sig: message-bus fields (explicit entry id, explicit reply reference, entry signature).
    now：由调用方给出时间戳（签名须覆盖落盘时间，避免两次取时钟不一致）。
    now: timestamp supplied by the caller (the signature must cover the written time,
         avoiding a mismatch between two clock reads).

    多写者并发安全：O_APPEND + 单次 write ≤ PIPE_BUF ⇒ POSIX 原子；且所有写者先取账本根排他锁。
    Multi-writer safe: O_APPEND + single write ≤ PIPE_BUF ⇒ POSIX atomic; every writer also takes
    the ledger-root exclusive lock first.
    作者 ID 红线：必填·可审可验可追。
    Author ID iron rule: required · auditable, verifiable and traceable.
    收件人寻址（F1·跨 AI 消息平台）：to 字段·逗号分隔多收件人。
    Recipient addressing (F1 · cross-AI messaging platform): `to` field · comma-separated multiple recipients.
    """
    if os.path.isdir(path):
        # 卷配置指向目录 ⇒ 配置错（2），与 daybook.py index/baseline 同码（errors.py 唯一裁决）；
        # 运行期才有「不可写/权限/根被换」的 6，两者不许混为一谈。
        # A volume path that is a directory is a config error (2), the same code as
        # daybook.py index/baseline (the errors.py ruling); runtime refusals stay 6.
        raise errors.ConfigError('卷配置指向目录（%s）·不是卷文件' % path)
    limit = get_pipe_buf(path)
    rec = build_entry(kind, title, msg, author=author, to=to,
                      author_id=author_id, unregistered=unregistered,
                      msg_id=msg_id, re_ref=re_ref, sig=sig, now=now, root=root)
    b = rec.encode('utf-8')
    # 所有账本写路径统一锁账本根（子目录卷、软链卷也争同一把锁）
    # Every ledger write path locks the ledger root (sub-directory and symlinked volumes contend too)
    if not root:
        # 不知道账本根就不写：一条告警挡不住分裂锁，直接按配置错拒绝（统一出口给码）。
        # No ledger root means no write: a warning cannot prevent a split lock; refuse as a
        # config error (the single boundary assigns the code).
        raise errors.ConfigError('未能确定账本根（请在账本目录下调用或设置 DAYBOOK_HOME）')
    from safeio import root_scope, WriteMode, exclusive_held, held, lock_timeout
    # ★ 步骤 2：根句柄由入口给出（Root）或由本函数临时打开；锁与写共用同一 inode。
    # ★ Step 2: the root handle comes from the entry (Root) or is opened here; the lock and
    #   the write share one inode.
    with root_scope(root, 'daybook_append.append_one') as rt:
        def _emit(lr):
            if len(b) > limit:
                # W-75 修③：超 PIPE_BUF 走账本根排他锁 + 整文件原子换入（读者不取锁也不撕裂）
                # W-75 fix ③: over PIPE_BUF takes the ledger-root exclusive lock and swaps the whole
                # file in atomically, so a lock-free reader never observes a torn entry.
                sys.stderr.write('★ 超限 %d 字节·走加锁写入路径\n' % len(b))
                old = b''
                if os.path.exists(path):
                    with open(path, 'rb') as f:
                        old = f.read()
                # 卷末无换行 ⇒ 先补一个换行再追加：既不把既有字节（合法正文）截掉，也不让新条目
                # 粘在旧行行尾造出「增量 2 条 / 全量 1 条」和幻影行号。
                # 残渣行必须在 stderr 点名（卷名/行号/缺失字段），不得静默升格为正常条目。
                # Volume not ending in a newline ⇒ prepend one: never truncate legal bytes, and never
                # glue a new entry onto the old line (which caused incremental 2 / rebuild 1 and
                # phantom line numbers). A residue line is named on stderr (volume/line/missing
                # fields); it is never silently promoted to a normal entry.
                if old and not old.endswith(b'\n'):
                    _need, _notice = pad_notice(path)
                    if _notice:
                        sys.stderr.write(_notice)
                    old += b'\n'
                lr.write(rt.rel_of(path, 'daybook_append.append_one'), old + b,
                         mode=WriteMode.REPLACE)
                return 0
            _need, _notice = pad_notice(path)
            if _notice:
                sys.stderr.write(_notice)
            lr.write(rt.rel_of(path, 'daybook_append.append_one'), b,
                     mode=WriteMode.APPEND_CREATE, pad_newline=_need)
            return 0

        # 已在同一账本根的临界区内（如司南持租约锁后记日志）⇒ 复用已持凭证，
        # 不重复取锁（同线程重入必自死锁）；否则正常取锁。
        # Already inside a critical section on this root (e.g. Sinan logging while holding a
        # lease) ⇒ reuse the held token; never re-acquire (same-thread re-entry deadlocks).
        if exclusive_held(rt):
            return _emit(held(rt, 'daybook_append.append_one'))
        # 有界等锁：值守端持根锁时本机 CLI 直写必须明确失败，不许无限挂死。
        # 超时是「有人在写」而不是「配置错」：抛专用错，由 errors.run_entry 给 E_ALREADY_RUNNING(2)。
        # Bounded wait: while the watch daemon holds the root lock, a local CLI write must fail
        # loudly instead of hanging. A timeout means "someone else is writing", not a bad conf:
        # a dedicated error → errors.run_entry maps it to E_ALREADY_RUNNING (2).
        try:
            lr_ctx = rt.lock(lock_timeout())
        except TimeoutError:
            raise errors.AlreadyRunning(
                'E_ALREADY_RUNNING: 账本根（%s）已被占用——值守端在跑，本机 CLI 直写不再绕过它；'
                '请改走值守端客户端（watch_client.py append --socket …）·重试请沿用原 --idem'
                % rt.label) from None
        with lr_ctx as lr:
            return _emit(lr)


def check_pipe_buf(path):
    """打印目标路径所在文件系统的 PIPE_BUF，供部署前置检查。
    Print the PIPE_BUF of the filesystem holding the target path, for pre-deployment checks."""
    limit = get_pipe_buf(path)
    print('路径: %s' % path)
    print('PIPE_BUF: %d 字节' % limit)
    if sys.platform == 'darwin':
        print('系统: macOS（典型 512，APFS 实测此值）')
    elif sys.platform.startswith('linux'):
        print('系统: Linux（典型 4096）')
    else:
        print('系统: %s' % sys.platform)
    print('提示: 跨平台安全阈值建议 ≤ %d；超此值请拆条或加锁写入。' % limit)
    return 0


def _read_registry(path):
    """读注册卷 → (id 集合, 名→id 映射)。缺/坏文件返回空集合。
    Read the registry volume → (set of ids, name→id map). Missing/broken returns empty."""
    by_id, by_name = set(), {}
    try:
        with io.open(path, encoding='utf-8', errors='replace') as f:
            for line in f:
                parts = REG_BRACKET_RE.findall(line)
                if len(parts) < 3:
                    continue
                if parts[1] == '注册':
                    by_id.add(parts[2])
                    if len(parts) > 3 and parts[3]:
                        by_name[parts[3]] = parts[2]
                elif parts[1] == '吊销':
                    by_id.discard(parts[2])
    except OSError:
        return set(), {}
    # 已吊销的名字不再解析 · revoked names no longer resolve
    for name, aid in list(by_name.items()):
        if aid not in by_id:
            del by_name[name]
    return by_id, by_name


def _registry_for(vol_path):
    """找与卷同目录的注册卷.txt（再退当前目录）。无则 None＝独立模式。
    Find 注册卷.txt next to the volume (then the cwd). None = standalone mode."""
    for cand in (os.path.join(os.path.dirname(os.path.abspath(vol_path)), '注册卷.txt'),
                 os.path.join(os.getcwd(), '注册卷.txt')):
        if os.path.isfile(cand):
            return cand
    return None


def resolve_cli_author(author, vol_path):
    """CLI 作者解析：作者位写显示名，注册表 id 只作附注。返回 (作者位, id 附注或 None, 是否未注册)。
    CLI author resolution: the author slot holds the display name; the registry id is annotation
    only. Returns (author slot, id annotation or None, unregistered flag).
    · 已注册显示名 ⇒ 原样作作者位，id 作附注
    · 注册表 id     ⇒ 反查显示名作作者位，id 作附注
    · 未注册的名字   ⇒ 仍写入，打 stderr 警告并标 [未注册]（人记账不该先登记才能记事）
    · 未注册的机器 id⇒ 拒写（无法反查显示名，且作者位不许出现 id）
    · 无注册表      ⇒ 独立模式，名字原样落盘
    """
    a = (author or '').strip()
    if a in AUTHOR_PLACEHOLDERS:
        return a or '未标', None, False
    # 机器 id 一律拒写（独立模式也一样）：作者位只许显示名
    # Machine ids are refused even in standalone mode: the author slot is a display name only
    if AUTHOR_ID_RE.match(a):
        reg = _registry_for(vol_path)
        if reg is not None:
            name = next((n for n, i in _read_registry(reg)[1].items() if i == a), None)
            if name:
                return name, a, False
        raise ValueError('作者位写显示名；不接受机器 id（%s，未注册或无注册表）' % a)
    reg = _registry_for(vol_path)
    if reg is None:
        return a, None, False
    by_id, by_name = _read_registry(reg)
    if a in by_name:
        return a, by_name[a], False
    sys.stderr.write('★ 警告：作者「%s」未在 %s 注册·仍写入并标 [未注册]\n' % (a, reg))
    return a, None, True


def _cli_root(override=None):
    """CLI 的账本根句柄：与 daybook.py / MCP 同源（ledger_root 唯一解析）。
    override = --home（conf 所在目录）。
    The CLI's ledger-root handle: the same source as daybook.py / the MCP (one resolver in
    ledger_root). `override` is --home (the conf directory).
    配置错直接 raise ConfigError（退出码由唯一出口给）；conf 只查两级（显式 > 当前目录），
    找不到即报错。A config error raises ConfigError (the single boundary owns the code); the
    conf is looked up in two levels only (explicit > cwd) and a miss fails immediately."""
    from safeio import Root
    try:
        return Root.open(override)
    except RuntimeError as exc:
        raise errors.ConfigError(str(exc))


def _main():
    from ledger_root import take_home
    _args, _home, _herr = take_home(sys.argv[1:])
    if _herr:
        raise errors.ConfigError(_herr)
    if _args and _args[0] in ('-h', '--help'):
        print(__doc__); return 0
    if _args and _args[0] in ('--check', '-c'):
        path = _args[1] if len(_args) >= 2 else os.curdir
        return check_pipe_buf(path)
    if len(_args) < 2:
        print(__doc__)
        raise errors.ConfigError('缺参数：至少要有 <卷文件> 与 <类>')
    path = _args[0]
    # --name=显示名：显式指定作者位的显示名（作者位本就写显示名，此参作覆盖）
    # 作者必填、无后门：· The author is mandatory and there is no back door:
    #   卷 类 标题 作者 "正文"
    # 三参/四参旧形态（作者默认「未标」）一律拒写：不给绕过作者口径的入口
    # Legacy 3/4-arg forms (author defaulting to 未标) are refused: no path around the author check
    argv = _args[1:]
    bad = [a for a in argv if a.startswith('--')]
    if bad:
        raise errors.ConfigError('不支持的选项：%s（作者位只接受显示名，不再有 --name= 后门）'
                                 % ' '.join(bad))
    if len(argv) < 4:
        raise errors.ConfigError('用法：daybook_append.py <卷文件> <类> <标题> <作者> "正文"'
                                 '（作者必填；没有默认「未标」，也没有 --name= 覆盖入口）')
    kind, title, author, msg = argv[0], argv[1], argv[2], argv[3]
    if (author or '').strip() in AUTHOR_PLACEHOLDERS:
        raise errors.ConfigError('作者必填：不许用空值/「未标」占位绕过作者口径')
    if not msg.strip():
        raise errors.ConfigError('空消息，未写')
    # 先过 conf（根解析）：坏 conf 必须在任何「作者…仍写入」预告之前归 2。
    # Resolve the root (conf) first: a broken conf must exit 2 before any "will write" notice.
    root = _cli_root(_home)
    try:
        author_slot, author_id, unregistered = resolve_cli_author(author, path)
    except ValueError as exc:
        raise errors.ConfigError(str(exc))
    return append_one(path, kind, title, msg, author_slot,
                      author_id=author_id, unregistered=unregistered, root=root)


def main():
    """CLI 收口：RuntimeError（写原语拒绝等）打一条文案并退 6，不抛裸 traceback。
    CLI boundary: RuntimeError (write-primitive refusals included) becomes one message and
    exit 6 — never a bare traceback."""
    return errors.run_entry(_main)


if __name__ == '__main__':
    sys.exit(main())
