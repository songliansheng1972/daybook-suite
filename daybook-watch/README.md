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
- 没给则按「卷+类+标题+作者+正文+致+摘要+票」算载荷指纹，**号在发请求前落盘**到
  `~/.daybook/watch_idem.json`（`DAYBOOK_WATCH_IDEM_FILE` 可改路径）：
  - **没拿到回执**（失败/超时/网络中断）→ 号保留；从任何进程原样重跑同一载荷，自动沿用同号；
  - **拿到回执** → 该载荷的待重试号清除（下一次同样的请求就是新的一条）。
- 回执丢失后也**不要手改正文或标题**：载荷变了就是新指纹，会被当成另一条。
- 同 `idem` 同正文 → 回执 `"dup": true`，条号/行号/哈希与原回执一致，**零写**。
- 同 `idem` 不同正文 → `E_IDEM_CONFLICT`，**零写**，旧内容一字不动（回执不会替第一条背书）。
- 失败回执里会带 `"idem"` 与 `"hint"`，可直接照抄重试：

```bash
python3 watch_client.py append ... --idem 3f2a9c0d8b7e4f61a2c3d4e5f6071829
```

示例：把同一个 `--idem` 投两次，第二次回执 `dup=true` 且卷大小不变。

> 跨进程沿用是「按载荷指纹的尽力而为」：同一载荷同时并发重跑可能各生成一个号；
> 需要严格唯一时显式传 `--idem`。

## 退出码

| 退出码 | 含义 |
| --- | --- |
| 0 | 成功（含 `dup=true`） |
| 2 | 协议/参数错（`E_BAD_FRAME`、`E_VERSION`、未知卷、`E_IDEM_CONFLICT` 同键不同正文等） |
| 6 | 运行期拒绝（自检、校验和、附件、账本完整性等） |
| 69 | `E_NO_DAEMON`：值守端未启动或不可达，**不降级** |
| 75 | 忙/过期/等锁超时（`E_BUSY`、`E_STALE`、`E_LOCK_TIMEOUT`） |
| 77 | `E_UNAUTH`：token 缺失或错误 |

## 辅助文件

`watchd.py` 在卷目录旁维护三个可丢可重建的辅助件，均不入卷形：

- `.值守端.幂等账.jsonl`：意图/票，逐条 append + fsync，带 `_prev` 链；中段坏行拒绝启动。
- `.值守端.修复账.jsonl`：崩溃恢复截尾留痕。
- `.<卷名>.卷首头.jsonl`：卷首头追加记录，读时取最后一条。

## 支持边界

只支持「远程客户端 → 单台本机值守端」。两台值守端共写网络盘（NFS/SMB）时 `flock`
不保证互斥，单写者前提失效——不在支持范围。

**不防范（明说，不是「已加固」）：** 闸把号卷临时置 644 的写窗口内，同 uid 的其它进程
可以绕过 `flock` 劝告锁直接写卷；读者也可能在条目 fsync 之前就看到字节。本产品按**本地
单用户**设计，不承诺抵御同 uid 的并发/恶意进程。
