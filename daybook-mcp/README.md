# daybook MCP · 璇玑

**账不变，只换一个面朝外。** 把 daybook 的 append-only 卷，以 MCP 服务器暴露给任意客户端——  
不新建存储、不新协议、不新依赖。纯文本，人机可读。

> 名号「璇玑」：《尚书·舜典》「在璇玑玉衡，以齐七政」——古之观星、换算、读出的器具。  
> **璇玑＝观／换算／读出**，正合 MCP 之职。

> **升级须知（v4.0.7 接口面变更，必读） / Upgrade notes (v4.0.7 surface change)**
> 1. **璇玑缩到存储面 4 个工具**：`daybook_query`（含原 `daybook_multi_query` 的层级下钻）、
>    `daybook_list`、`daybook_append`、`cross_ref_verify`。原 `daybook_unread` /
>    `daybook_mark_read` / `daybook_heartbeat` / `daybook_alive` 移到司南 CLI；
>    `daybook_index` / `cross_ref_make` 归维护面（`daybook.py index`、`cross_ref.py make`）。
>    **MCP 面净减 4 项**：这四项不再经 MCP 暴露；替代品是
>    `orchestrator.py unread|mark_read|heartbeat|alive`。**纯 MCP 客户端会失去这四项**
>    （必须走 CLI 或外壳才能调用）。
> 2. **随包签名代理**：`setup/daybook-setup install` 一条命令完成运行副本、密钥、代理与三家
>    客户端配置；密钥本机生成、只落 `.daybook_keys/` 600，用户不需要手算 HMAC。
> 3. **写权限口径**：本机同 uid 可信 + 本机签名代理留痕；不是「持有密钥才能写」，
>    也不是密钥轮换。边界与撤回条件见 `mcp-clients/README.md`。
> 4. **密钥登记指纹是绊线，不是防篡改**：能改注册卷的人已经能直接 `join`，不在
>    这条判据的防守面内；它挡的是**误拷**（把另一 BASE 的 key 复制进来）。

## 特点

- **薄接口** —— 真相仍在卷里，它只把卷**读出去、写回来**。
- **零依赖** —— 只 Python 3 标准库；自实现 JSON-RPC，不引 MCP SDK。
- **卷即资源** —— 每一卷都是 `daybook://<卷名>`，支持行范围读、可订阅（mtime 轮询推更新）。
- **写必验签** —— HMAC-SHA256，作者须为已注册 agent（**防冒名**）；审计卷 append-only。

## 四个工具 · 资源 · 提示

- **tools（4）**：`daybook_query`（字段查询 + 四库式下钻）、`daybook_list`、`daybook_append`、`cross_ref_verify`
- **resources**：`daybook://<卷名>`（list / read 行范围 / subscribe）＋ **`daybook://catalog/<卷>`、`daybook://catalog/catalog`**（四库式多级目录·text/markdown）
- **prompts（4）**：`daily_journal` `weekly_review` `cross_ref_audit` `agent_handover`

### 多级目录 · 按需下钻（4.0.7 并入 query）

账本侧 `python3 daybook.py multiindex` 生成**部(卷)→类→属(条目)** 的层级目录（派生件·可删可重建）后，
本包即可把它**当资源读**、**按下钻查**：

```
daybook_query(level='volume')                  # 各卷概览（条数／二级组数）
daybook_query(volume='协作', level='category')  # 该卷二级分组计数
daybook_query(cls='核', limit=20)               # 命中条目提要行（每条附互见引用 ↪[卷#L行-SHA8]）
daybook_query(volume='协作', full=True)         # 需要时取全文
```

⇒ **LLM 不必拉全卷**：上下文限制转成「按需查询」。未生成目录时，资源不列、工具给友好指引（不崩）。

## 怎么跑

```bash
cd daybook-mcp
python3 mcp_server.py        # JSON-RPC 2.0 over stdio
```

把 `mcp_server.py` 配成任意 MCP 客户端的 **stdio server** 即可。`DAYBOOK_ROOT` 指定 **conf 所在目录**（默认当前工作目录；账本根由 conf 的 `[index] root` 决定，找不到 conf 即 rc=2）。

## 可选：值守端写路径

`daybook.conf` 新增 `[watch]` 节；**只有 `socket` 非空才启用**，不填就是单机直写：

```ini
[watch]
socket=/path/to/watchd.sock
token_file=~/.daybook/token
timeout=30
```

启用后，`daybook_append` 仍在璇玑侧完成**验签、拼头、审计**，再把整条字节 raw 透传给值守端；值守端只代持单写者身份与锁，负责幂等、journal、fsync、digest、gate，**不解析条目格式、不回报条号**。回执字段是
`offset` / `length` / `entry_sha256` / `vol_digest`；幂等键按整条字节的 `body_sha256`，不再按标题+正文这类语义字段。

**没有自动降级**：`[watch].socket` 配了但值守端不可达或报错，`daybook_append` 返回 `isError`（如 `E_NO_DAEMON`），**零写、不回落本地直写**。要回到单机直写，删掉 `socket`，这是人的动作，不是进程自动选择。

- **票务（格 4b）**：`发号器.py` 客户端模式 `取票` 走值守端 `reserve`、`废票` 走 `burn`；`落条.py --ticket N` 把票号传给值守端，校验「在途 ∧ 取票人一致」，成功后 journal 记 `U`。本地票簿**不写、不镜像**，权威只有值守端 T/B/U。
- **本地旧票门禁**：客户端模式启动（取票/废票）时若本地票簿仍有「在途」票 ⇒ 退 2 并列出号，要求人先临时删 `[watch].socket`、在本地模式 `--burn`，或先把它落条/手工登记后再启用；**绝不自动合流**。只读 `--list` 仍可看本地旧票。
- **dup 的真实前提**：值守端 `append` **先按 `idem` 查重，dup 路径在取票人与票状态校验之前**。因此跨机、无本地在途凭证、只要 idem 相同且正文相同，也会 `dup=true`：不新增条目、不重复写入，且同文重放会跳过「取票人一致」校验。换正文同 idem ⇒ `E_IDEM_CONFLICT`；同票换正文 ⇒ `E_TICKET`。本机在途凭证只是本地闸，不是 dup 的前提。

支持边界：

- `(PIPE_BUF, 1MiB]` 区间走就地追加；无锁读者可能看到半条。
- raw 只受 `max_entry=1MiB` 约束，不受 `max_body=4096` 约束。
- raw 写 `total_entries` 只加 1、不解析格式；重启后 `_scan` 对非单条字节的计数可能与运行态不同（仅显示面）。
- 换行归调用方：调用方负责在卷尾残渣后补一个 `\n`；值守端不再补，`entry` 不以 `\n` 结尾直接 `E_BAD_FRAME`。
- raw 调用方必须保证：卷尾无换行时条目以换行开头；否则值守端 `E_BAD_FRAME` 拒写，不替调用方补字节。
- **单写者前提被破时**：check 读的是内存 `vs.size/last_byte_nl`，到真正写入之间隔着 `_journal_append` 的 fsync；外部同 uid 绕过锁追加／截断会被 `E_SELFCHECK` 拦下，但**同大小就地改尾换行不会触发自检**，新条目头可能静默粘进上一行。单写者不是可选优化，是 raw 换行判断的前提。

值守端自己的 JSON 配置（不是 `daybook.conf`）可配 `gate_module` 与 `gate_state`：`gate_module` 指向真实的 `工具/起居注闸.py`；`gate_state` 指向 `--verify` 读的同一账态文件（默认 `工具/.起居注账态.json`），相对路径按 watchd 配置文件目录解析。有号卷且配了 `gate_module` 却不配 `gate_state`，启动直接 `E_CONFIG`，不许半接线。账态在 permit 内、封 444 之后整份原子覆写；写账态失败回滚到 `pre_size` 并报 `E_GATE_STATE`（未落条），封闸失败保留条目并报 `E_GATE_STATE`（detail 带 offset/length/entry_sha256/vol_digest/idem），用 `repair_state` 幂等收尾。

支持边界（续）：

- **窗口 A**：`chmod 444` 之后、账态写入之前被 `kill -9`，重启照常服务，`--verify` 会报红；已落条目由意图账＋卷字节自愈（同 idem 重放 `dup=true`），下一条 append 或手动 `repair_state` 才重立账态。窗口 A 没有落条回执，但 journal 末条 `I` 自带 `digest_after`，用它调 `repair_state` 可 `repaired=True`——该值出自值守端自己的账，不构成外部独立证据。启动时**不自动重立账态**。
- `refresh_head`：**定长原位覆写卷首**（offset 0）。请求带 `head`（新卷首字节）与 `head_len`；值守端只写字节、不解析卷首语义。`head_len` **必须严格等于值守端自己登记的卷首长度**，且 `head` 字节数等于该值；当前卷首前 `head_len` 字节的 sha256 也必须等于登记的 `head_sha`（`.<卷名>.卷首头.jsonl` 里的 `head_len`/`head_sha`）。不等 ⇒ `E_HEAD_LEN`，卷／journal／账态／闸态零改动。每次刷首成功后，登记里的 `head_sha` 按新卷首重算并重写；`legacy_block_sha256` 语义不变，不参与刷首校验。
- **老卷边界**：元数据里没有 `head_len`/`head_sha` 登记的卷（接入值守端之前就有内容、卷首不是它写的）一律拒绝，返回 `E_HEAD_UNKNOWN`，报文「该卷卷首长度/指纹未登记，刷新卷首需先由人确认长度」。**本格只支持值守端自己初始化过的卷**；不会为了让它能用而退化成 `<=`，也不会解析卷首来推断长度。
- `refresh_head` 与 append 共用同一 permit 窗口：写前开闸、写后 fsync、封 444、账态在 permit 内封 444 之后原子写。账态写失败回滚卷首并报 `E_GATE_STATE`（未提交）；封闸失败保留字节与账态并报 `E_GATE_STATE`（已提交，用 `repair_state` 收尾）。成功的刷首会向 journal 追加 `H` 检查点（刷首后整卷 sha），`repair_state` 重放链时据此重锚；`H` 同样不解析卷首内容。
- **只支持定长覆写，不支持整档替换**：`工具/刷卷首.py` 的「临时件 + `os.replace`」会换掉 inode；watchd 持有原 inode 的 fd，写前写后都核 `(dev, ino)`。路径已指向别的 inode ⇒ **`E_VOL_REPLACED`**（与 `E_ROOT_REPLACED` 对称，表示有人在值守端背后整档换过、需人工介入，不是权限问题），且不向旧 inode 写任何字节。变长整档替换一律拒绝。
- **`刷卷首.py` 的边界**：`[watch].socket` 非空时它**直接拒绝执行（退 2）**，报文「值守端已启用，卷首刷新须走值守端（客户端模式）；本命令直调可能整档重写换 inode，故拒绝」。原因是自动钩子会调它，而整档重写 + `os.replace` 会换 inode，与值守端持有的 fd 冲突；`[watch]` 缺省时行为不变。
- **客户端模式卷首头**：值守端新初始化卷按 **576 B** 写 6 行统计头（空卷 0 条 · 号域 `#0..#0` · 卷身按实际字节）；老卷既有 411/412 头不迁移、不重写。`刷卷首.plan()` 的派生块长度与登记长度**相等**时才发 `refresh_head`（定长原位覆写）；不等则明确跳过并打印，不整档替换。按**登记值**分两路：登记 411/412（老格式定长头）由 `刷卷首` 渲染**固定指路文案**——只换第 3/4 行、不含任何统计数字，整块保持原长；登记 576（新格式）载真实统计（末号/条目数/号域/卷身）。两路长度都不变，故都能等长刷新；同一卷可连续刷新（内容不同亦不报 `E_HEAD_LEN`）。无登记时才退回实际头长判断。
- 老卷统计以正文与 `建索引` 为准，卷首头只指路；`--verify` 只核账态 `path/size/sha/mode` 与哨兵，不读卷首数字，头内容需另测。老 412 B 头**不迁移**：轮转 journal 会清空旧 idem 记忆、终态账需重建，旧 idem 重试会在新账里变成新条目；以后若确需老卷载数字，另立项按备份与三方 hash 重谈。
- **guard 扫描面**：`daybook-watch/` 不在源树 guard 的 `BASE`（盒内是 `daybook/`）内；watchd 的写路径（含新增 `.<卷名>.卷首头.jsonl`）靠 `watch_test` 与人工复核把关。**`guard 0 红` 不等于「watchd 无未登记写路径」**。
- `repair_state` 的合法输入是 **journal 重放出的链值**：必须等于 `_chain_matches_disk` 按 journal 的 `digest_prev/entry_sha256` 重算出的末链。正常来自落条回执的 `vol_digest`；窗口 A 取自 journal 末条 `digest_after`。`E_STALE` 的 `current_digest` 只是当前文件 sha，供人比对，不是通行证；外部改卷后自己算当前文件 sha 递进来，仍需 `E_STALE`。
- `repair_state` 核对的是**当前卷字节 + journal 链条是否自洽**，不证明回执之后没被外部改过；**journal 与卷一起被改也会自洽通过**。单写者前提照旧；`repair_state` **不是防篡改机制**，只保证账态与当前卷字节、journal 链条自洽。
- 老卷前缀：journal 首条 `pre_size > 0` 时，只有该条 `digest_prev` 等于**当前前缀字节的 sha** 才可修（接入前 300 B 未变即可）；前缀被改、或 journal 从半截链开始而没有卷首 D_0，返回 `E_STALE`。`repair_state` 不覆盖 journal 没回溯到的历史。
- `repair_state` 回执的 `offset`：重启重建回执或没有回执时为 `null`，并带 `offset_reason=no_receipt`；`length` 可能同为 `null`。**`null` 不等于没落条**。

## 边界（诚实）

- 查询是**字段＋子串**匹配，不是语义 / 向量检索。
- stdio 单机；跨主机须另配传输。
- 订阅是**尽力推送**（内存表、重启即清）；**权威永远在卷里**。

## 许可

MIT。见 `LICENSE`。

## 作者

- **纵贯线**：斯坦森、皮特、汤姆、史泰龙
- **手艺人老宋**
- <songliansheng@vip.sina.com>
