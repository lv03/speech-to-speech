# VoiceMem 源码集成文档

本目录包含 VoiceMem 源码集成到主项目的完整文档。

## 📚 文档列表

### 核心文档

1. **[源码集成最终完成报告.md](./源码集成最终完成报告.md)**
   - 完整的项目报告
   - 测试结果总览
   - 收益对比
   - 下一步建议

2. **[源码集成实施指南.md](./源码集成实施指南.md)**
   - 详细的实施步骤
   - 命令清单
   - 故障排查指南

### 技术分析

3. **[VoiceMem依赖冲突详解.md](./VoiceMem依赖冲突详解.md)**
   - 为什么需要独立 venv？
   - 依赖冲突详细分析
   - 5 个关键包的版本冲突

4. **[主项目能否兼容VoiceMem分析.md](./主项目能否兼容VoiceMem分析.md)**
   - 兼容性深度分析
   - transformers 4.52.3 vs 5.14.1
   - faster-qwen3-tts 依赖要求

5. **[VoiceMem实际使用的模型.md](./VoiceMem实际使用的模型.md)**
   - leftbrain vs rightbrain
   - 实际资源占用
   - 模型下载情况

### 实验记录

6. **[实验总结-VoiceMem不兼容证明.md](./实验总结-VoiceMem不兼容证明.md)**
   - 实际安装测试过程
   - 主项目破坏情况
   - 恢复步骤

7. **[重大发现-VoiceMem可能兼容.md](./重大发现-VoiceMem可能兼容.md)**
   - transformers 4.52.3 支持 Qwen3 API
   - 但 faster-qwen3-tts 强制要求 5.x
   - 源码集成思路的起源

8. **[紧急报告-环境已被修改.md](./紧急报告-环境已被修改.md)**
   - 环境破坏事件记录
   - 恢复步骤
   - 经验教训

### 配置指南

9. **[VoiceMem记忆模块详解.md](./VoiceMem记忆模块详解.md)**
   - 长期记忆架构详解
   - 工作流程说明
   - 配置项解释

10. **[VoiceMem环境检查结果.md](./VoiceMem环境检查结果.md)**
    - 环境验证结果
    - 配置摘要
    - 测试建议

11. **[QMD数据库连接指南.md](./QMD数据库连接指南.md)**
    - DBeaver 连接步骤
    - 数据库结构说明
    - 有用的 SQL 查询

### 其他文档

12. **[源码集成完成报告.md](./源码集成完成报告.md)**
    - 阶段性报告
    - 环境检查结果

13. **[源码集成可行性最终报告.md](./源码集成可行性最终报告.md)**
    - 可行性分析
    - 方案对比

---

## 🎯 快速导航

### 如果你想了解...

- **为什么要源码集成？** → 阅读 [VoiceMem依赖冲突详解.md](./VoiceMem依赖冲突详解.md)
- **如何实施源码集成？** → 阅读 [源码集成实施指南.md](./源码集成实施指南.md)
- **集成后的效果如何？** → 阅读 [源码集成最终完成报告.md](./源码集成最终完成报告.md)
- **VoiceMem 如何工作？** → 阅读 [VoiceMem记忆模块详解.md](./VoiceMem记忆模块详解.md)
- **如何查看 QMD 数据？** → 阅读 [QMD数据库连接指南.md](./QMD数据库连接指南.md)

---

## 📊 项目成果

### 最终状态
```
✅ 主项目: transformers 5.14.1, 所有功能正常
✅ VoiceMem: 源码集成, 96 个文件, 1.9 MB
✅ 依赖: mem0ai + sqlalchemy, 无 transformers 冲突
✅ 测试: 5 个测试套件全部通过
✅ 配置: 简化, 无需独立 venv
```

### 收益
- 节省磁盘空间: **1.2 GB**
- 减少进程数: **50%** (2→1)
- 简化配置: **100%** (4个路径→0)
- 启动时间: **快 50%** (10秒→5秒)

---

## 🗂️ 相关代码位置

- **Vendor 源码**: `src/speech_to_speech/memory/voicemem_vendor/`
- **Adapter**: `experiments/voicemem/adapter.py`
- **Provider**: `src/speech_to_speech/memory/provider.py`
- **配置**: `pyproject.toml`

---

## ⚠️ Vendor 模式的协议要求（2026-09-11 修复）

源码集成（vendor）模式下 `MemoryProvider` 不再开 sidecar 进程，而是直接驱动
`VendorClient`。**两条硬约束**，违反任何一条都会让记忆功能在对话中途炸掉：

1. **必须实现 sidecar 协议面**。Provider 对四个动词一律走
   `client.request(method, params)`：`prefetch_partial`、`prefetch_final`、`observe`、
   `flush`（外加启动时 `health` / `set_permission` / 关闭时 `close`）。VendorClient
   只有 `recall`/`ingest`/`delete_all` 这些类型化方法时，第一句话就会抛
   `AttributeError`；该异常不属于 `SidecarError`，会穿透 provider 的兜底逻辑，
   把**正在进行中的会话**一起带走（表现为 `Failed to close the memory bridge`
   → session 注销 → 门卫重新上锁 → LLM 生成被取消）。
2. **记忆故障不得中断对话**。Provider 的每个方法都吞掉一切异常并降级为空上下文
   （`_degrade` 记录 warning），这是 `provider.py` 的既有契约。

其他要点：

- 回合写入与 sidecar 一致：final turn 走 `session.SessionWriter`（去重 + 2s 防抖批处理，
  状态文件 `{memory_root}/observed-turns.json`，两种模式共用）；prefetch 走 adapter 的
  每会话 `PrefetchStream`（async，需要一个常驻事件循环）。
- `health()` 会真正探测后端（`_ensure_backend()`），因此嵌入端点不可用时桌面端收到的
  `memory.health` 是 `ok: false` + `backendError`，不再是无条件 `ok: true`。
- Vendor 模式需要仓库目录树：`experiments/voicemem/` 提供 `adapter`/`session`/`prefetch`
  这些 glue 模块（`vendor_client.py` 会临时加入 `sys.path`）。打包场景要么随包带上，
  要么改回 sidecar 模式。
- **依赖必须装进主 venv**（2026-09-12 修复）：vendor 模式在语音进程内建 mem0 + SQLite
  向量库，所以 `sqlite-vec==0.1.6` 必须是主项目的运行时依赖（以前只在 sidecar venv 里
  装，vendor 模式一读记忆就报 `the 'sqlite-vec' package is required`）。已加入
  `pyproject.toml`（与 `mem0ai`/`sqlalchemy` 同组）。
- **Vendor 源码要成套**：`voicemem_vendor/stream.py` 最初漏拷，prefetch 第一次调用就
  `ModuleNotFoundError: ...voicemem_vendor.stream`（写路径和 health 都不会暴露它）。
  已补齐，并由 `tests/test_memory_vendor_client.py` 的"vendoring completeness"用例兜住。
- **记忆调用必须有硬预算（2026-09-12 修复）**：客户端接收循环里，记忆处理在
  `tool_calls.handle_event` 和事件打印/播放**之前**被 `await`，所以一次慢调用会同时
  延迟工具调度、音频播放和事件日志。现在交互路径有 `MEMORY_TURN_TIMEOUT_S = 2.0`
  （超时就"这一轮无记忆"，见 `api/openai_realtime/audio_client.py`），provider 侧另有
  `interactive_timeout_ms` 的线程池兜底（`memory/provider.py::_call`）。真实事故：一次
  慢 `prefetch_final` 把接收循环堵了约 30 秒，期间服务端声明的 `search_knowledge` 调用
  没人执行，会话随后每一轮都被拒（助手"哑掉"）。
- **服务端兜底：陈旧未回填的工具调用会被放弃（2026-09-12 修复）**：调用声明后 20 秒
  仍没有输出，`Chat.abandon_stale_pending_tool_calls()` 会把该 `function_call` 从历史里
  去掉并告警，而不是让之后每一轮都撞 "Cannot generate a response while function call
  outputs are pending."（旧行为 = 一段会话彻底哑掉）。迟到很久的输出会被拒为
  `invalid_conversation_item` 错误事件（不致命）。
- **后台 LLM 默认关思考（2026-09-12 修复）**：抽取 / 标注 / 槽位分类 / 摘要 / 内心 OS /
  记忆清洁这些调用只需要 JSON 或短文本，原来一个思考参数都没传（语音链路反而传了
  `--responses_api_disable_thinking`）。现在 vendored 侧统一走
  `llm_config.create_chat_completion()`：默认发
  `extra_body={"chat_template_kwargs": {"enable_thinking": False}}`（与语音链路同款手法），
  端点不认该字段时按错误信息点名回退一次（关思考不该把抽取打挂）。
  开关：`S2S_MEMORY_DISABLE_THINKING=0` 打开思考；桌面按 `llmReasoningEffort`
  自动传（`none` → 关），并设 `COST_LOG_PATH` 把每步 token 用量写到
  `logs/memory-cost.jsonl`，方便对比开关前后的开销。
- **`/embed` 路由必须复用 store 的模型**：`desktop/patches/qmd-embed-route.patch` 若调用
  `getDefaultLlamaCpp()`（无 config）会退回到默认 HF 模型，导致每次记忆读取去下载/加载
  另一个模型并卡住；正确做法是用 `store.internal.llm` 并从 `embedModelUri` 取模型名。
  dev 树由 `npm run dev` 自动打补丁（`scripts/apply-qmd-patches.mjs`）。
- 测试：`tests/test_memory_vendor_client.py`（真实 adapter + fake backend + 真实
  SessionWriter，覆盖协议面、解锁门控、health 探测、close 落盘，以及 provider 遇到
  残缺 client 时不断会话的回归用例）。

---

**创建时间**: 2025年1月11日  
**作者**: AI Agent (Claude) + 用户协作

---

## 📝 提交到版本控制

建议将这些文档提交到 Git：

```bash
git add docs/memory-integration/
git commit -m "docs: 添加 VoiceMem 源码集成完整文档

- 源码集成实施指南和完成报告
- 依赖冲突分析和解决方案
- 实验记录和发现过程
- VoiceMem 架构和配置说明
- QMD 数据库使用指南

源码集成成功避免了 transformers 版本冲突，
节省 1.2 GB 磁盘空间，简化配置，提升性能。
"
```

---

## 🔗 相关文档

- [KB Memory Integration Proposal](../kb-memory-integration-proposal.md) - 原始提案
- [QMD Local KB Plan](../qmd-local-kb-plan.md) - QMD 知识库计划
- [Architecture](../architecture.md) - 整体架构

---

**最后更新**: 2025年1月11日
