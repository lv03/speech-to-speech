# VoiceMem 长期记忆模块详解

## 🤔 为什么这么复杂？

VoiceMem 不是一个简单的"存储对话"功能，而是一个**智能事实提取 + 语义检索**系统。它的复杂性来自于：

1. **需要独立进程**（112个依赖包与主环境冲突）
2. **需要云端 LLM**（提取结构化事实）
3. **需要本地嵌入**（语义搜索）
4. **需要向量数据库**（存储和检索）

---

## 🔄 完整工作流程

### 阶段 1️⃣：用户说话 → 记录
```
用户: "我对花生过敏"
  ↓
VAD → STT → 转写文本
  ↓
语音引擎: MemoryProvider.observe(text)
  ↓
批量队列（去重、敏感词过滤、防抖5秒）
```

### 阶段 2️⃣：事实提取（需要云端 LLM）
```
队列中的文本
  ↓ JSONL over stdio
Sidecar 进程（独立 venv）
  ↓
VoiceMem.ingest(text)
  ↓ HTTP POST
云端 LLM (deepseek-v4-flash)
  ← "从用户话语中提取事实"
  → 返回结构化事实: {"allergy": "peanuts"}
  ↓
存入 SQLite (mem0 历史)
```

### 阶段 3️⃣：向量化存储（本地）
```
提取的事实文本
  ↓ HTTP POST /embed
QMD 守护进程 (Qwen3-Embedding)
  ← 返回 1024-d 向量
  ↓
存入 SQLite (sqlite-vec)
```

### 阶段 4️⃣：检索注入（对话时）
```
用户开始说话
  ↓ 实时转写文本片段
prefetch_partial("我能吃...")
  ↓ 异步搜索（~140ms）
sqlite-vec 语义检索
  ← 找到相关记忆: "用户对花生过敏"
  ↓ 四重门控检查
  ✓ 启用记忆 ✓ 会话解锁 ✓ 有内容 ✓ 用户轮次
  ↓
注入到当前响应的系统消息
  ↓
LLM: "记住用户对花生过敏，避免推荐相关食物"
```

---

## 🔧 你的配置项详解

### 1. **启用长期记忆** (总开关)
- **关闭**: 语音引擎完全不加载记忆模块
- **开启**: 启动 sidecar 进程，连接到 VoiceMem

### 2. **允许云端事实抽取** (必需的云端步骤)
这是 VoiceMem 的**核心限制**：
- ✅ **开启**: 用户话语 → 云端 LLM 提取事实（有隐私风险）
- ❌ **关闭**: 记忆系统完全不工作（无法提取事实）

**为什么必须云端？**
- VoiceMem 0.2.3/main 没有本地提取路径
- 提取事实需要强大的 LLM 理解能力（18-25秒/utterance）
- 本地小模型效果差，且会拖垮语音流程

**隐私考虑**:
- 使用 `http://127.0.0.1:8080/v1` 本地端点 = 数据不出机器
- 使用 `https://api.deepseek.com` = 话语上传到 DeepSeek

### 3. **记忆解释器路径**
```
/Users/lzh/.cache/speech-to-speech/voicemem-venv/bin/python
```
- 这是**独立的 Python 虚拟环境**
- 里面安装了 voicemem + 112 个依赖包
- 不能用主项目的 `.venv`（会冲突）

### 4. **记忆 sidecar 脚本**
```
/Users/lzh/Documents/work/speech-to-speech/experiments/voicemem/sidecar.py
```
- 这是**进程边界的桥梁**
- 主进程通过 JSONL 与它通信
- 它负责调用 VoiceMem 库

### 5. **抽取端点**
```
https://api.deepseek.com
```
- 用于事实提取的 OpenAI 兼容 API
- 可以是:
  - 云端: `https://api.deepseek.com`, `https://api.openai.com`
  - 本地: `http://127.0.0.1:8080/v1` (vLLM/llama.cpp)

### 6. **抽取模型**
```
deepseek-v4-flash
```
- 发送给抽取端点的模型名称
- DeepSeek: `deepseek-v4-flash`, `deepseek-chat`
- OpenAI: `gpt-4o-mini`, `gpt-4o`
- 本地 vLLM: 任意你加载的模型名

### 7. **注入字符上限**
```
1200
```
- 检索到的记忆内容最多注入多少字符到 LLM
- 防止 token 爆炸

---

## 🌊 数据流图

```
┌─────────────────────────────────────────────────────────────┐
│                      语音引擎进程                             │
│  VAD → STT → LLM → TTS                                      │
│         ↓                                                    │
│    MemoryProvider (写入队列 + 读取注入)                      │
└────────────────┬────────────────────────────────────────────┘
                 │ JSONL over stdio
┌────────────────▼────────────────────────────────────────────┐
│              Sidecar 进程 (独立 venv)                        │
│  experiments/voicemem/sidecar.py                            │
│         ↓                                                    │
│    VoiceMemAdapter                                          │
│         ↓                                                    │
│    VoiceMem (leftbrain_only)                                │
│         ├─ 事实提取 ──HTTP──► 云端/本地 LLM                  │
│         ├─ 向量化 ──HTTP──► QMD /embed (本地)               │
│         └─ 存储 ──► SQLite (mem0 + sqlite-vec)              │
└─────────────────────────────────────────────────────────────┘
```

---

## 🔐 安全设计

### 四重门控（防止泄露记忆）
只有**同时满足**这4个条件，记忆才会注入到 LLM：

1. **用户启用** (`memoryEnabled: true`)
2. **会话解锁** (通过声纹/唤醒词验证)
3. **有记忆内容** (检索到相关记忆)
4. **用户轮次** (不是工具调用结果)

### Sidecar 默认锁定
- 启动时处于 `locked` 状态
- 主进程必须发送 `set_permission {"unlocked": true}` 解锁
- 与声纹门联动：只有你的声音能解锁

---

## 📂 存储位置

### 记忆数据
```
~/Library/Application Support/speech-to-speech-desktop/memory/
├── vectors/
│   └── voicemem.sqlite           # 向量存储 (sqlite-vec)
└── default.sqlite                # 对话历史 (mem0)
```

### QMD 嵌入模型（复用）
```
~/Library/Application Support/speech-to-speech-desktop/qmd/cache/qmd/index.sqlite
```
- VoiceMem 通过 QMD 的 `/embed` 端点获取向量
- 不需要额外下载 E5 模型

---

## 🚦 当前状态含义

你看到的 **"等待语音引擎启动…"** 意味着：
- 语音进程还没有启动
- 一旦启动，会尝试：
  1. 启动 sidecar 进程
  2. 连接到 `/Users/lzh/.cache/speech-to-speech/voicemem-venv/bin/python`
  3. 运行 `experiments/voicemem/sidecar.py`
  4. 发送 `health` 命令检查后端

**如果失败，会显示错误原因**，比如：
- "sidecar 进程无法启动"
- "voicemem 导入失败"
- "缺少依赖"

---

## 🎯 简化理解

### 记忆系统 = 三个独立组件

| 组件 | 在哪运行 | 做什么 |
|------|---------|--------|
| **写入** | 云端 LLM | 理解话语 → 提取事实 (18-25s) |
| **向量化** | QMD 本地 | 文本 → 1024-d 向量 (~10ms) |
| **检索** | 本地 SQLite | 语义搜索 → 返回相关记忆 (~1ms) |

### 为什么需要云端？
- VoiceMem 的**写入**路径需要强 LLM 理解用户意图
- 本地小模型理解不了 "我对花生过敏" → {"allergy": "peanuts"}
- **读取**路径完全本地（毫秒级）

### 完全本地的方案
如果想**完全避免云端**：
1. 在本地运行 vLLM/llama.cpp（如 Qwen-14B）
2. 抽取端点改为 `http://127.0.0.1:8080/v1`
3. 数据不会离开机器

---

## 🤷 为什么这么设计？

### 优点
1. **零延迟注入**：检索在用户说话时完成（~140ms）
2. **进程隔离**：不污染语音引擎环境
3. **语义理解**：不是简单的关键词匹配
4. **安全门控**：四重检查 + 声纹验证

### 缺点
1. **配置复杂**：需要独立 venv + 云端端点
2. **依赖云端**：写入路径必须有 LLM（除非本地部署）
3. **实验性**：默认关闭，文档在 `experiments/`

---

## 💡 推荐配置

### 方案 1：DeepSeek（你当前的）
```yaml
抽取端点: https://api.deepseek.com
抽取模型: deepseek-v4-flash
云端同意: ✅ (接受隐私风险)
```
- **优点**: 便宜、快速
- **缺点**: 话语上传到 DeepSeek

### 方案 2：完全本地
```yaml
抽取端点: http://127.0.0.1:8080/v1
抽取模型: Qwen/Qwen3-14B-Instruct
云端同意: ✅ (本地不离开机器)
```
- **前提**: 需要本地运行 vLLM/llama.cpp
- **优点**: 数据不出机器
- **缺点**: 需要 GPU + 额外配置

### 方案 3：关闭记忆
```yaml
启用长期记忆: ❌
```
- 最简单，不需要任何配置

---

## 🔍 检查你的环境

验证 voicemem 是否安装正确：

```bash
# 1. 检查 venv 是否存在
ls -la /Users/lzh/.cache/speech-to-speech/voicemem-venv/bin/python

# 2. 检查 voicemem 是否安装
/Users/lzh/.cache/speech-to-speech/voicemem-venv/bin/python -c "import voicemem; print(voicemem.__version__)"

# 3. 检查 sidecar 是否可运行
/Users/lzh/.cache/speech-to-speech/voicemem-venv/bin/python \
  /Users/lzh/Documents/work/speech-to-speech/experiments/voicemem/sidecar.py --help

# 4. 测试健康检查（fake 后端）
echo '{"id":"test","method":"health"}' | \
  /Users/lzh/.cache/speech-to-speech/voicemem-venv/bin/python \
  /Users/lzh/Documents/work/speech-to-speech/experiments/voicemem/sidecar.py --backend fake
```

---

## 📞 常见问题

### Q: 为什么不能关闭"云端事实抽取"？
A: VoiceMem 0.2.3/main 没有本地提取路径。关闭 = 无法写入 = 记忆无法工作。

### Q: 能用 OpenAI 的 API 吗？
A: 可以，改为 `https://api.openai.com/v1`, 模型 `gpt-4o-mini`

### Q: 记忆数据存在哪？
A: `~/Library/Application Support/speech-to-speech-desktop/memory/`

### Q: 如何清空记忆？
A: 删除 `memory/` 目录，或在设置界面点"清空记忆"（如有）

### Q: 检索是本地还是云端？
A: **完全本地**，只有写入（事实提取）需要云端。

### Q: 为什么启动这么慢？
A: Sidecar 进程首次启动需要加载 VoiceMem + mem0 + transformers（~5秒）

---

希望这能帮你理解整个系统！如有疑问随时问我。
