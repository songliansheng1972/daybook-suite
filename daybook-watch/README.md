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

- 给了 `--idem` 就原样复用；**没给只生成一次**，同一进程（同一会话）内重试不换号。
- 回执丢失 / 超时 / 网络中断后重试，**必须沿用原 `--idem`**；换号会落两条同文条目。
- 复用成功时回执带 `"dup": true`，条号、行号、哈希与原回执一致，不会重复写卷。
- 失败回执里会带 `"idem"` 与 `"hint"`，可直接照抄重试：

```bash
python3 watch_client.py append ... --idem 3f2a9c0d8b7e4f61a2c3d4e5f6071829
```

示例：把同一个 `--idem` 投两次，第二次回执 `dup=true` 且卷大小不变。

## 退出码

| 退出码 | 含义 |
| --- | --- |
| 0 | 成功（含 `dup=true`） |
| 2 | 协议/参数错（`E_BAD_FRAME`、`E_VERSION`、未知卷等） |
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
