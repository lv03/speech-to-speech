# QMD 知识库数据库连接指南 - DBeaver

## 📍 数据库位置

```
/Users/lzh/Library/Application Support/speech-to-speech-desktop/qmd/cache/qmd/index.sqlite
```

**文件大小**: 4.3 MB  
**当前文档数**: 20 个活跃文档  
**知识库**: 农业产业化相关文档（来自 `/Users/lzh/Downloads/speechKB/wiki`）

---

## 🔧 在 DBeaver 中连接步骤

### 1️⃣ 创建新连接
1. 打开 DBeaver
2. 点击 **Database** → **New Database Connection** (或点击工具栏的 ⚡ 图标)
3. 选择 **SQLite**
4. 点击 **Next**

### 2️⃣ 配置连接
在 **Main** 选项卡中填写：

- **Path**: 
  ```
  /Users/lzh/Library/Application Support/speech-to-speech-desktop/qmd/cache/qmd/index.sqlite
  ```
  
  💡 提示：点击 **Browse** 按钮，按 `Cmd+Shift+G` 粘贴路径直接跳转

- **Connection name** (可选): `QMD Knowledge Base`

### 3️⃣ 测试连接
1. 点击 **Test Connection** 按钮
2. 如果成功，会显示 "Connected" 消息
3. 如果 DBeaver 提示下载驱动，点击 **Download** 下载 SQLite JDBC 驱动
4. 点击 **Finish** 完成

---

## 📊 数据库结构

### 核心表

| 表名 | 说明 | 记录数 |
|------|------|--------|
| `documents` | 文档元数据（路径、标题、哈希） | 20 |
| `content` | 文档实际内容 | ~20 |
| `documents_fts` | 全文搜索索引 (FTS5) | 20 |
| `vectors_vec` | 向量嵌入 (vec0, 1024维) | ~20+ |
| `store_collections` | 知识库集合配置 | 1 |
| `content_vectors` | 嵌入元数据 | ~20+ |
| `llm_cache` | LLM 调用缓存 | 变动 |

### 表关系
```
content (hash) ←── documents (hash) ──→ content_vectors (hash)
                         ↓
                   documents_fts (FTS5)
                         ↓
                   vectors_vec (向量搜索)
```

---

## 🔍 有用的查询

### 1. 查看所有文档
```sql
SELECT 
    collection,
    path,
    title,
    datetime(created_at) as created,
    datetime(modified_at) as modified
FROM documents 
WHERE active = 1
ORDER BY modified_at DESC;
```

### 2. 查看知识库配置
```sql
SELECT 
    name as collection_name,
    path as source_path,
    pattern,
    ignore_patterns,
    include_by_default
FROM store_collections;
```

### 3. 全文搜索示例（搜索"农业"）
```sql
SELECT 
    rowid,
    filepath,
    title,
    snippet(documents_fts, 2, '<b>', '</b>', '...', 64) as snippet
FROM documents_fts 
WHERE documents_fts MATCH '农业'
LIMIT 10;
```

### 4. 查看文档内容
```sql
SELECT 
    d.path,
    d.title,
    c.doc as content,
    datetime(c.created_at) as indexed_at
FROM documents d
JOIN content c ON d.hash = c.hash
WHERE d.active = 1
LIMIT 1;
```

### 5. 检查向量嵌入状态
```sql
SELECT 
    cv.hash,
    cv.model,
    cv.total_chunks,
    datetime(cv.embedded_at) as embedded_time,
    d.path
FROM content_vectors cv
JOIN documents d ON cv.hash = d.hash
WHERE d.active = 1;
```

### 6. 统计信息
```sql
SELECT 
    'Total Documents' as metric, 
    COUNT(*) as value 
FROM documents WHERE active = 1
UNION ALL
SELECT 
    'Total Content Blocks', 
    COUNT(*) 
FROM content
UNION ALL
SELECT 
    'Vector Embeddings', 
    COUNT(*) 
FROM vectors_vec
UNION ALL
SELECT 
    'FTS Index Size', 
    COUNT(*) 
FROM documents_fts;
```

---

## 🎯 当前知识库信息

**Collection ID**: `kb_col_efe426175f62585d1b9f48bcc4527bd7`  
**Source Path**: `/Users/lzh/Downloads/speechKB/wiki`  
**Pattern**: `**/*.md`  
**Documents**: 20 个活跃文档

**示例文档**:
- 2018年农业产业化项目申报指南.md
- 三品一标.md
- 农业产业化重点龙头企业.md
- 公益性岗位托底安置.md
- 农村劳动力转移就业.md
- 等等...

---

## 🛡️ 注意事项

1. **只读访问**: 建议以只读模式连接，避免意外修改数据
   - 在 DBeaver 连接设置中，可以在 **Connection settings** → **Edit Connection** → **Connection** 选项卡勾选 **Read-only**

2. **备份**: 在进行任何实验前，先备份数据库文件
   ```bash
   cp "/Users/lzh/Library/Application Support/speech-to-speech-desktop/qmd/cache/qmd/index.sqlite" \
      ~/Desktop/qmd-index-backup-$(date +%Y%m%d).sqlite
   ```

3. **应用占用**: 如果 speech-to-speech 桌面应用正在运行，数据库可能被锁定
   - 关闭应用后再用 DBeaver 连接
   - 或者使用只读连接

4. **向量数据**: `vectors_vec` 表使用 sqlite-vec 扩展，向量字段可能无法直接查看
   - 使用 `SELECT rowid, hash_seq FROM vectors_vec LIMIT 10;` 查看索引
   - 向量维度: 1024 维 (Qwen3-Embedding)

---

## 🔬 高级：向量检索

如果你想测试向量搜索，需要 sqlite-vec 扩展：

```sql
-- 查看向量表结构
SELECT * FROM vectors_vec_info;

-- 查看向量索引
SELECT 
    rowid, 
    hash_seq,
    LENGTH(embedding) as vector_size_bytes
FROM vectors_vec 
LIMIT 5;
```

---

## 📚 相关文件位置

- **配置**: `/Users/lzh/Library/Application Support/speech-to-speech-desktop/qmd/config/qmd/index.yml`
- **数据库**: `/Users/lzh/Library/Application Support/speech-to-speech-desktop/qmd/cache/qmd/index.sqlite`
- **源文档**: `/Users/lzh/Downloads/speechKB/wiki/*.md`

---

**快速连接命令（命令行）**:
```bash
sqlite3 "/Users/lzh/Library/Application Support/speech-to-speech-desktop/qmd/cache/qmd/index.sqlite"
```

祝你探索愉快！🚀
