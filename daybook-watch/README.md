# daybook-watch · 值守端客户端

`watch_client.py` 只负责组包与收发，**从不本地写卷**：值守端（`watchd.py`）是唯一写者，
客户端连不上就报 `E_NO_DAEMON`，不会降级成 CLI 直写。

## 连接

```bash
# 本机（AF_UNIX）
python3 watch_client.py ping --socket /path/to/watchd.sock --token-file ~/.daybook/token

# 局域网（TCP，无 TLS：仅限可信网段，不得暴露到公网）
python3 watch_client.py ping --host 192.168.1.10 --port 7601 --token-file ~/.daybook/token
```

`--token-file` 与 `--token` 二选一；token 是全局一把，同网段可被嗅探。

## 子命令

```bash
# 落条
python3 watch_client.py append --socket S --token-file T \
  --volume yj --kind 报 --title '标题' --author 皮特 --body '正文'

# 正文从文件或 stdin
python3 watch_client.py append ... --body-file ./正文.txt
echo '正文' | python3 watch_client.py append ...

# 发票 / 废票（号卷）
python3 watch_client.py reserve ... --volume yj --author 皮特 --title '预留'
python3 watch_client.py burn    ... --volume yj --ticket 7

# 只读
python3 watch_client.py stat ... [--volume yj]
python3 watch_client.py tail ... --volume yj --bytes 4096
```

## 幂等与重试（重要）

每条 append 都带一个 `idem`（16–64 字符 `[A-Za-z0-9_-]`）：

- 给了 `--idem` 就原样复用。
- 没给则按「卷+类+标题+作者+正文+致+摘要+票」算载荷指纹，并在
  `~/.daybook/watch_idem.d/<指纹>` 上做 **`O_CREAT|O_EXCL` 原子占位**
  （`DAYBOOK_WATCH_IDEM_FILE` 可改基路径）：
  - 抢到占位的进程写自己生成的号；抢不到的进程读同一文件里的号——**双进程同时首投也只落一条**；
  - 占位**不主动清除**：同一载荷跨进程、跨时间默认沿用同号，重投即 `dup=true`；
    要再落一条**同文**，必须显式给一个新 `--idem`；
  - 占位文件损坏/为空：备份为 `<指纹>.bad.<时间戳>.<pid>` 后在 stderr 报
    「幂等号文件损坏已备份重建，可能产生重复，请核对最近一条」，然后重新抢占；
    绝不静默换号。
- 回执丢失后**不要手改正文或标题**：载荷变了就是新指纹，会被当成另一条。
- 同 `idem` 同正文 → 回执 `"dup": true`，条号/行号/哈希与原回执一致，**零写**。
- 同 `idem` 不同正文 → `E_IDEM_CONFLICT`，**零写**，旧内容一字不动（回执不会替第一条背书）。
- 失败回执里会带 `"idem"` 与 `"hint"`，可直接照抄重试：

```bash
python3 watch_client.py append ... --idem 3f2a9c0d8b7e4f61a2c3d4e5f6071829
```

示例：把同一个 `--idem` 投两次，第二次回执 `dup=true` 且卷大小不变。

> 跨进程沿用靠占位文件原子抢占，不靠读改写；占位超过 512 个时按 mtime 删最旧的。

## 离线修复 `repair`

值守端因 `E_JOURNAL_CORRUPT` 拒启时，**先停值守端**，再：

```bash
python3 watch_client.py repair --config /path/to/watchd.json
```

- 只修可判定的不可达态：幂等账「无换行的尾残片」、卷尾「没有终止行的残片」。
- 旧版写进幂等账的 `t='F'` 终态行：**迁出并重排 `_prev` 链**、追加修正后的卷首锚点
  （F 只是可重算的终态记忆，删掉它安全）。修前备份 → `<账>.bak.<时间戳>.legacyF`。
  **守卫**：终态账非空时拒绝迁移（行号位移会让既有 F 的 `seq` 绑定失效，账一字不动），
  报文给出「先备份并清空终态账，再 repair」的人工步骤。
- 修前备份：整本坏账 → `<账>.bak.<时间戳>`；本段卷尾 → `<卷>.tail.<时间戳>`。
- 修后打印前后字节/行数与备份路径，再跑一次启动自检。
- 中段坏行、链头不符、账被清空、末条账丢失但卷上有未记账字节——**疑似外部改动，
  一律不修、只报**，退出码 6，并按报文给出人工步骤（从备份恢复、按卷尾条目重建意图行、
  或把卷截回账尾落点并接受丢条目）。

## 退出码

| 退出码 | 含义 |
| --- | --- |
| 0 | 成功（含 `dup=true`） |
| 2 | 协议/参数错（`E_BAD_FRAME`、`E_VERSION`、未知卷、`E_IDEM_CONFLICT` 同键不同正文等） |
| 6 | 运行期拒绝（自检、校验和、附件、账本完整性、`E_JOURNAL_WRITE` 终态账写入失败等） |
| 69 | `E_NO_DAEMON`：值守端未启动或不可达，**不降级** |
| 75 | 忙/过期/等锁超时（`E_BUSY`、`E_STALE`、`E_LOCK_TIMEOUT`） |
| 77 | `E_UNAUTH`：token 缺失或错误 |

## 辅助文件

`watchd.py` 在卷目录旁维护四个可丢可重建的辅助件，均不入卷形：

- `.值守端.幂等账.jsonl`：意图/票，逐条 append + fsync，带 `_prev` 链；中段坏行拒绝启动。
  **只放意图与票**，恢复期不再往里追加任何记录（F 不占意图行号）。
- `.值守端.终态账.jsonl`：意图终态 `F`，独立成账；每条用 `seq` + `intent_sha` 绑定到具体
  意图行，载入时双验，伪造/错位即拒启。末行残片可截（终态可重算）。
- `.值守端.终态账.锚.jsonl`：终态账的**外部锚点**（条数 + 链头），每次写 `F` 后追加。
  缺锚或被截短一律拒启；整份缺失按全损重建。
- `.值守端.修复账.jsonl`：崩溃恢复截尾留痕。
- `.<卷名>.卷首头.jsonl`：卷首头追加记录，读时取最后一条。

## 支持边界

只支持「远程客户端 → 单台本机值守端」。两台值守端共写网络盘（NFS/SMB）时 `flock`
不保证互斥，单写者前提失效——不在支持范围。

**不防范（明说，不是「已加固」）：** 闸把号卷临时置 644 的写窗口内，同 uid 的其它进程
可以绕过 `flock` 劝告锁直接写卷；读者也可能在条目 fsync 之前就看到字节。本产品按**本地
单用户**设计，不承诺抵御同 uid 的并发/恶意进程。同理，**绕过值守端直接改卷首 sidecar**
（越权并发改头）不在契约内：卷首锚点只与**值守端载入时的账快照**比对（终态 `F` 在独立
终态账里，不占意图行号、不参与锚点），一旦对不上即按「疑似外部改动」拒启，不猜改头顺序。

## 持久化语义

条目、幂等账、卷首 sidecar、幂等号占位在**创建或改名后都会 fsync 所在目录**，避免本机
掉电出现「卷有字节、账整份消失」。这只覆盖**本机掉电**语义，不保证 NFS/SMB 等网络盘。

**终态账锚点与截断铁律：** 终态账另有独立锚点（条数+链头）。载入时条数少于锚点即拒启
（丢末行/外部改动），整份缺失按全损重建。**截回任何卷字节前，先核对被截区段是否覆盖
字节完整且哈希相符的后续意图**——覆盖即 `E_LEDGER_INTEGRITY` 拒启并点名条目与差多少
字节，绝不静默截断已回执数据。

**已知残余窗口：** 回执构造前的最终根/卷核对之后、回执真正发出之前，仍存在极窄的换根
窗口（协议层无法彻底消除）；此窗口内回执可能与旧 inode 不一致，概率极低。
