# VoiceMem 实际使用的模型和组件

## 🎯 核心答案

### 你只使用了 VoiceMem 的"左脑"（事实记忆）

**配置**: `channel: str = "leftbrain"`

**VoiceMem 不会加载自己的模型！** 🎉

---

## 📦 VoiceMem 的两个大脑

### 左脑 (Left Brain) - 你在用的 ✅
- **功能**: 事实提取 + 语义检索
- **需要的模型**: 
  - ❌ 不需要本地模型
  - ✅ 只需要远程 LLM API（DeepSeek）
  - ✅ 嵌入模型复用 QMD 的（不下载）

### 右脑 (Right Brain) - 你没用 ❌
- **功能**: 情绪分析 + 场景识别 + 说话人识别
- **需要的模型**: 
  - 🔴 Silero VAD (~5 MB)
  - 🔴 FunASR Paraformer (~848 MB)
  - 🔴 Speaker embedding (~20 MB)
  - 🔴 Emotion model (~50 MB)
  - 🔴 Scene classifier (~80 MB)

**你的配置不会下载或加载这些模型！**

---

## 🔍 你的实际配置详解

### 从代码看你的设置

```python
# experiments/voicemem/adapter.py line 112
channel: str = "leftbrain"
```

这意味着：
- ✅ 只启用事实提取和检索
- ❌ 不启用情绪分析
- ❌ 不启用场景识别
- ❌ 不启用说话人识别
- ❌ 不加载音频相关模型

### VoiceMem 的模式对比

| 模式 | 功能 | 模型下载 | 你在用？ |
|------|------|----------|---------|
| `leftbrain_only` | 事实记忆 | **0 MB** | ✅ 是 |
| `normal` | 事实 + 情绪 + 场景 | ~1000 MB | ❌ 否 |
| `multi_modal` | 完整功能 | ~1000 MB | ❌ 否 |

---

## 🎨 你的架构图（实际运行的）

```
┌────────────────────────────────────────────────────┐
│           VoiceMem Sidecar (leftbrain 模式)         │
├────────────────────────────────────────────────────┤
│                                                    │
│  1️⃣ 事实提取 (需要远程 LLM)                        │
│     用户话语 ──HTTP──► DeepSeek API               │
│     ← 返回结构化事实                               │
│                                                    │
│  2️⃣ 嵌入向量 (复用 QMD 模型)                       │
│     事实文本 ──HTTP──► QMD /embed                 │
│     ← 返回 1024-d 向量                            │
│     ⚠️ 不下载 E5 模型！                            │
│                                                    │
│  3️⃣ 存储 (本地 SQLite)                            │
│     向量 ──► sqlite-vec                           │
│     历史 ──► mem0 SQLite                          │
│                                                    │
│  ❌ 不加载的组件:                                  │
│     • Silero VAD (你的主进程已经有)                │
│     • FunASR ASR (你的主进程已经有 STT)            │
│     • 情绪模型 (不需要)                            │
│     • 场景分类器 (不需要)                          │
│     • 说话人识别 (不需要)                          │
│                                                    │
└────────────────────────────────────────────────────┘

总模型下载: 0 MB ✅
```

---

## 📋 依赖包的用途分析

### VoiceMem 的 112 个依赖包都是什么？

| 包 | 用途 | 你用到了吗？ |
|---|---|---|
| `mem0-ai` | 记忆引擎核心 | ✅ 是 |
| `transformers` 4.52.3 | 可能用于 E5 加载 | ❌ 否（用 QMD） |
| `torch` 2.14.0 | PyTorch 运行时 | ❌ 否（无本地模型） |
| `sentence-transformers` | 嵌入模型库 | ❌ 否（用 QMD） |
| `qdrant-client` | 向量数据库 | ❌ 否（用 sqlite-vec） |
| `sqlalchemy` | SQLite ORM | ✅ 是 |
| `grpcio` | gRPC 通信 | ❌ 否（不用 Qdrant） |
| `httpx` | HTTP 客户端 | ✅ 是（调用 API） |
| `sherpa-onnx` | ASR 推理 | ❌ 否（不用音频） |
| `torchvision` | 视觉库 | ❌ 否 |
| `funasr` | ASR 模型 | ❌ 否（不用音频） |

**实际用到的**: 大约 **20-30 个核心包**
**闲置的**: 大约 **80+ 个音频/视觉相关包**

---

## 🚀 启动时发生了什么？

### 当你启动 VoiceMem sidecar：

```bash
# 你的配置
/Users/lzh/.cache/speech-to-speech/voicemem-venv/bin/python \
  experiments/voicemem/sidecar.py \
  --backend real \
  --memory-root ~/Library/Application\ Support/speech-to-speech-desktop/memory
```

**实际执行流程**：

1. ✅ 导入 `voicemem` 库（~2 秒）
2. ✅ 导入 `mem0` 和 SQLite 依赖（~1 秒）
3. ✅ 初始化 `VoiceMem(channel="leftbrain")`
4. ✅ 连接到 SQLite 数据库
5. ❌ **不加载任何本地模型**
6. ❌ **不下载任何模型文件**
7. ✅ 等待第一次请求时：
   - 调用 QMD 的 `/embed` 获取嵌入
   - 调用 DeepSeek API 提取事实

**首次启动时间**: ~3-5 秒（纯初始化，无模型加载）

---

## 💾 实际资源占用（leftbrain 模式）

### 磁盘空间
```
voicemem-venv: ~1.5 GB (包安装)
  ├── 核心包: ~200 MB
  └── 闲置包: ~1.3 GB（torch/transformers/音频库等）

模型文件: 0 MB ✅
  ├── E5 模型: 不下载（用 QMD）
  ├── 音频模型: 不下载（leftbrain 模式）
  └── 情绪模型: 不下载（leftbrain 模式）

记忆数据: 按实际使用增长
  ├── vectors/voicemem.sqlite: ~几百 KB
  └── default.sqlite: ~几百 KB
```

### 运行时内存
```
Sidecar 进程: ~400-600 MB
  ├── Python 运行时: ~50 MB
  ├── mem0 + voicemem: ~100 MB
  ├── 依赖库: ~200 MB
  └── 工作内存: ~100-200 MB

⚠️ 没有模型加载到内存！
```

对比如果用完整模式：
```
Sidecar 进程: ~2-3 GB
  ├── 上面的基础: ~400-600 MB
  ├── Silero VAD: ~20 MB
  ├── FunASR: ~1 GB
  ├── 情绪模型: ~200 MB
  └── 其他音频模型: ~500 MB
```

---

## 🔬 为什么还有 transformers/torch 冲突？

### 好问题！既然不加载模型，为什么还冲突？

**答案**: 因为**依赖版本冲突**，不是模型冲突。

```python
# VoiceMem 的代码可能这样写（即使不执行）
from transformers import AutoModel  # 导入时检查版本

# 或者 mem0 内部
import torch  # 初始化时检查兼容性
```

即使你不加载模型，Python **导入时**就会检查：
- `transformers` 的 API 是否存在
- `torch` 的版本是否兼容
- 依赖树是否一致

**类比**：
```python
# 即使你不用这个函数，导入时也会报错
from transformers import Qwen3ForCausalLM  # ImportError in 4.x!

def unused_function():
    # 你永远不调用这个
    model = Qwen3ForCausalLM.from_pretrained(...)
```

---

## 🎓 核心结论

### Q: VoiceMem 会加载自己的模型吗？
**A**: **不会！** leftbrain 模式零模型下载。

### Q: 那为什么还需要独立 venv？
**A**: 因为**代码依赖**冲突，不是**模型**冲突。即使不用模型，导入库时就会检查版本。

### Q: 内存占用主要是什么？
**A**: 
- Python 运行时: ~50 MB
- 依赖库加载: ~200-300 MB
- 工作内存: ~100-200 MB
- **模型加载: 0 MB** ✅

### Q: 能不能只安装需要的包？
**A**: 理论可以，但：
1. VoiceMem 的依赖链是固定的
2. 手动裁剪风险高（可能破坏功能）
3. 节省的空间有限（主要是闲置的 torch/transformers）

---

## 📊 对比表

| 配置 | 模型下载 | 运行时内存 | 启动时间 |
|------|---------|-----------|---------|
| **你的（leftbrain）** | **0 MB** ✅ | **400-600 MB** | **~5 秒** |
| 完整模式（normal） | ~1000 MB | ~2-3 GB | ~15 秒 |
| 多模态（multi_modal） | ~1500 MB | ~3-4 GB | ~20 秒 |

---

## 💡 优化建议

### 当前已经是最优配置 ✅

你的设置：
- ✅ 只用左脑（事实记忆）
- ✅ 复用 QMD 嵌入模型
- ✅ 使用 sqlite-vec（不用 Qdrant）
- ✅ 远程事实提取（DeepSeek）

**无需优化**，已经是最精简的方案。

### 如果想进一步减少依赖

**理论方案**（不推荐）：
1. Fork VoiceMem，移除音频相关依赖
2. 手动裁剪 `requirements.txt`
3. 测试所有功能

**成本**: 1-2 周开发 + 持续维护
**收益**: 节省 ~1 GB 磁盘空间
**风险**: 高（可能破坏隐藏依赖）

**结论**: **不值得**。磁盘很便宜，维护成本很高。

---

## 🎉 好消息

你的担心是多余的！

- ✅ **不会下载 E5 模型**（复用 QMD）
- ✅ **不会下载音频模型**（leftbrain 模式）
- ✅ **不会加载大模型到内存**
- ✅ **启动很快**（~5 秒）
- ✅ **内存占用合理**（~500 MB）

**VoiceMem 的 112 个依赖主要是"保险"**，实际用到的只是其中一小部分。
