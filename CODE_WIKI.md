# WeChat CLI Code Wiki

`wechat-cli` 是一个用于解析和导出微信（macOS 版）本地聊天记录的命令行工具。

## 项目结构
- `bin/`: 存放命令行执行脚本。
- `commands/`: 包含所有支持的 CLI 命令（如 `history`, `export`, `search`, `stats` 等）。
- `core/`: 核心业务逻辑，包括数据库连接、消息查询、解密、类型解析。
  - `messages.py`: 处理消息记录查询、解析、媒体文件路径推断。
  - `contacts.py`: 处理联系人信息。
  - `decrypt.py`: 处理 SQLite 数据库的 SQLCipher 解密逻辑。
- `keys/`: 负责获取微信的加密密钥（通过内存搜索或 keychain）。
- `output/`: 控制终端文本和 JSON 格式的输出。

## 消息查询机制 (`wechat_cli/core/messages.py`)

1. **查询入口**: `collect_chat_history()` 会循环遍历消息数据库，执行 SQL 查询 `_query_messages()` 获取消息；返回 `(lines, failures, metas)` 三元组。
2. **格式化逻辑**: 每条记录通过 `_build_history_line()` 组装，并调用 `_format_message_text()` 解析正文。
3. **媒体路径解析**: 若使用 `--media` 参数，会调用 `_resolve_media_path()` 去推测对应的图片/文件位置。

### history JSON 的小程序 meta 字段（消费方对齐约定，单一落点）

`wechat-cli history --format json` 在原有键之外新增顶层 `meta` 数组，供 MCP/Node 侧消费：

- **对齐规则**: `meta[i]` 与 `messages[i]` 按下标一一对应（同长度、同分页顺序）；非小程序行为 `null`。在无解析失败行的窗口内，`messages` 文本行、`failures`、`count/offset/limit` 及 `--format text` 输出与本约定引入前逐字节一致（expand 式，旧消费方零感知）；若窗口内存在解不开/XML 解析失败的小程序行，`failures` 会按下面的降级策略追加 warning——这是契约内行为，不属于兼容性破坏。
- **触发条件**: `local_type` base=49 且 sub ∈ {33, 36, 44}，且解压后 XML 的 `appmsg/type` 同属该集合（`_extract_miniapp_meta()`，字段来源见 `docs/research/2026-12-09-wechat-miniapp-message-raw-content.md` 实测表）。注意：文本行对 `[小程序]` 的判定以 XML `appmsg/type` 为准，而 meta 触发额外把 `local_type` sub ∈ {33, 36, 44} 当硬门，两者不一致时会出现 kind=miniapp 而 `meta=null` 且**不追加告警**的形态（概率低）；消费方必须按 meta 缺失容错，不能把 `meta=null` 当成“这不是小程序消息”的判定依据。
- **字段形状**（固定 7 键，取不到即为 `null`，不省略键）:

  | 键 | 来源 XML 路径 | 说明 |
  |---|---|---|
  | `gh_id` | `appmsg/sourceusername`（回退 `weappinfo/username`） | 小程序原始 ID `gh_…@app`，稳定标识 |
  | `appid` | `weappinfo/appid`（回退 `appmsg/@appid`） | wx 形式 AppID，样本中常为空 |
  | `title` | `appmsg/title` | 分享卡片标题 |
  | `des` | `appmsg/des` | 描述（常为小程序名） |
  | `pagepath` | `weappinfo/pagepath` | 落地页面路径 |
  | `version` | `weappinfo/version` | 小程序包版本号（字符串） |
  | `icon_url` | `weappinfo/weappiconurl` | 图标公开直链 |

- **降级策略**: 小程序行内容解不开/XML 解析失败 → `meta[i]=null` 并向 `failures` 追加一条 `local_id=…` warning，不中断整次查询。
- `search` 输出本次不含 meta（另一张票的范围）。

### search 关键词匹配与压缩 BLOB（票 03 修复）

- **策略**：明文通路保持 SQL `message_content LIKE` 原行为不变；压缩行（`typeof(message_content)='blob'`，zstd/WCDB 存储，LIKE 恒不命中）走 `_collect_blob_keyword_entries` 互补通路：SQL 先按时间窗/类型过滤/`LIMIT _SEARCH_BLOB_SCAN_LIMIT=5000`（每表取最近 5000 条 blob 候选，实测 76k 行/16.8k blob 分片约 0.15–0.25s）收窄，再复用 `decompress_content` 候选内解压，Python 侧对解压后**原始内容**做大小写不敏感子串比对（对齐 LIKE 语义；`des`/`sourcedisplayname` 等 XML 非展示字段也可命中）；与 LIKE 通路已收的行按 local_id 去重后并入原有分页。search 行格式与 JSON schema 不变。
- **已知盲区（会如实出现在 `failures` 告警里，不谎称全覆盖）**：无时间窗且压缩消息超出每表 5000 行扫描上限时，更早的压缩行不参与关键词匹配（建议加时间窗翻页）；解压失败的行（损坏 blob，或 ct=10 lz4 行——当前 venv 未装 lz4 模块）无法命中。

### 媒体文件匹配缺陷 (Bug 分析)
工具在解析图片(`Type=3`)、视频(`Type=43`)或语音(`Type=34`)时，并没有真正从消息的 XML 中解析出文件名或哈希值，而是采用了一种非常粗暴的**目录枚举匹配**策略：

```python
# _resolve_media_path 中:
for d in search_dirs:
    sub = os.path.join(attach_dir, d, date_prefix, sub_dir_name)
    if os.path.isdir(sub):
        files = [f for f in os.listdir(sub) if not f.endswith("_h.dat")]
        if files:
            # 返回目录路径（具体是哪个文件无法从 XML 精确匹配）
            sample = files[0]
            return os.path.join(sub, sample), True
```

**这导致了一个严重的问题**：只要匹配到了 `YYYY-MM` 的对应聊天目录，它就会直接返回该目录下的**第一个文件** (`files[0]`)。因此，不论你在该月发了多少张图片，或者在同一秒内发了多少张图片，它查出来的图片路径永远是同一个（即 `os.listdir()` 返回的第一个文件）。

## 结论
该工具目前无法做到图片消息和物理文件的精确 1:1 映射。要修复此问题，需要解析 `Type=3` 消息的 XML（或根据 `msgId` 从其他表进行关联查询），获取真实的文件 MD5/文件名称，再拼接绝对路径。
