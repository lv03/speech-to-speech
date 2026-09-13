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
- **读取慢的真凶：mem0 在检索路径里联网下载 spaCy 模型（2026-09-12 修复）**：读取（prefetch）
  的动作是 `vm.classify(text)` + `vm.search(...)`。曾怀疑是查询分类那一次 LLM 调用
  （`QuerySlotClassifier(timeout=15.0)` + SDK `max_retries=2` ≈ 30s），**这个判断是错的**：
  桌面走的是 QMD 嵌入模式，`adapter.py` 给 vendored 侧注入的是**嵌入式**的
  `LocalQueryClassifier`，读路径根本不发 LLM 请求（这也对上了"`memory LLM call` 一行都没有、
  `memory-cost.jsonl` 根本没生成"）。
  真凶用 `faulthandler` 抓线程栈抓出来：

  ```
  mem0/utils/lemmatization.py:30 lemmatize_for_bm25
   → mem0/utils/spacy_models.py:82 get_nlp_lemma
    → mem0/utils/spacy_models.py:35 _ensure_model_available
     → spacy/cli/download.py:141 get_compatibility → requests.get(...) → ssl do_handshake   ← 卡死
  ```

  mem0 的 `_search_vector_store()` 每次都先 `lemmatize_for_bm25(query)`；模型 `en_core_web_sm`
  没装时它会**在读路径里**调 `spacy.cli.download()`，而那是 GitHub releases 下载——GitHub 不通的
  机器上请求一直挂在 socket 上（实测 `curl https://github.com` 6s 超时、返回 000），于是**每一次**
  读取都卡到硬预算（4s / 30s）才被放弃；更糟的是"挂住"不会抛异常，mem0 的
  `_load_failed_lemma` 永远不会置位，所以下一轮再下一次。
  修法两层：`mem0_backend_store._never_download_spacy_models()` 在没有模型时直接把 mem0 的
  两个加载器标记为"已失败"（词形还原退化为原文匹配、实体抽取返回空，都能跑），并留一行 warning
  说清怎么恢复；模型装了则完全不走这条路（PyPI 上的 `en-core-web-sm` 是空占位、真包只在 GitHub，
  所以离线机器上就是走降级）。**任何"读路径里出现网络下载"都是 bug，不是配置问题。**

  中文模型这条路也试过了（2026-09-12，`zh_core_web_sm` 3.8.0，48MB，走本机代理从 GitHub 下），
  结论是**不能直接给 mem0 用**：

  - 它把模型名写死在 `spacy_models.py` 四处（`is_package` / `download` / 两个 `spacy.load`），
    没有语言开关；
  - 更硬的一条：它的实体抽取会遍历 `doc.noun_chunks`，而 spaCy 对中文没有实现这个迭代器，直接
    抛 `NotImplementedError: [E894] The 'noun_chunks' syntax iterator is not implemented for
    language 'zh'`；`extract_entities()` 外面没有 try/except → **每次检索都会失败**，比"没有实体
    加成"糟得多；
  - 它的"词形还原"要求 `token.lemma_.isalnum()`，中文模型没有 lemmatizer、`lemma_` 是空串，
    整个查询会被过滤成空字符串。

  **模型从哪装**（PyPI 上 `en-core-web-sm` 是空壳项目、一个 release 都没有，真 wheel 只在
  GitHub releases；GitHub 直连在墙内不通，但下面两条实测都通）：

  ```bash
  # ① 官方 3.8.0（与 spaCy 3.8.x 配套，~12.8MB）——经 GitHub 代理；慢，务必 -C - 续传
  curl -L -C - -o /tmp/en_core_web_sm-3.8.0-py3-none-any.whl \
    "https://ghproxy.net/https://github.com/explosion/spacy-models/releases/download/en_core_web_sm-3.8.0/en_core_web_sm-3.8.0-py3-none-any.whl"
  uv pip install /tmp/en_core_web_sm-3.8.0-py3-none-any.whl

  # ② huggingface.co/spacy/en_core_web_sm 也有，但那份是 3.7.1（meta 要求 spaCy >=3.7.2,<3.8.0），
  #    与本项目的 spaCy 3.8.x **不配套**；直连 huggingface.co 不通时用镜像 hf-mirror.com，
  #    或让请求走系统代理（requests/httpx 会读 macOS 系统代理设置）。
  ```

  装上之后 `spacy.util.is_package("en_core_web_sm")` 为真、上面那行 warning 消失、读路径依旧
  不碰网络。**但实测它对中文内容没有收益**：

  | 输入 | 词形还原 | 实体 |
  | --- | --- | --- |
  | `I am allergic to running mice and better peanuts` | `allergic run running mouse well peanut` | `[('TOPIC', 'better peanuts')]` |
  | `我对花生过敏，上次吃了花生酱脸就肿了` | **空字符串**（英语还原器给不出中文 token 的 lemma，全被丢掉） | `[]` |

  而 BM25 那一路在本项目的 sqlite-vec store 上本来就是关闭的（见 `sqlite_vec.py` 里"故意不覆盖
  `keyword_search`"的注释），所以对中文检索质量没有影响；两种状态下写入的 payload 也完全相同
  （`text_lemmatized` 都是空）。差别只有冷启动：不装 → 冷读 1.7s / 热读 0.10–0.38s；装了 → 首次
  记忆调用多 ~0.9s 加载模型（2.6s → 3.5s），之后一样。所以桌面上**默认两个模型都不装**——护栏
  已经把"缺模型"变成确定性降级（上面那条 warning 就是它的输出；`_chinese_model_note()` 用来劝退
  "顺手装个中文模型"的人），装不装只是可选取舍；仓库 venv（dev 用的 `.venv`）保持不装，要装就照
  上面的命令。**打包版**另说：它的运行时是从 wheelhouse 装的只读环境，要让打包版也走正常路径得
  把这份 12.8MB wheel 一起发（签名 manifest / ModelStore 那条路），否则打包版走降级——降级是能
  跑的，只是没有词形还原/实体。
  中文内容要真吃到实体加成（mem0 的 entity boost，每条命中最多 +0.5），得**先给 mem0 那一步打补丁**
  （中文跳过 noun_chunks）再换模型——实测跳过之后能抽出 `阿里巴巴` / `花生过敏`，但 `杭州` / `张三`
  仍会被它偏 ASCII 的启发式漏掉。
- **QMD 的回环请求被系统代理劫持（2026-09-12 修复）**：httpx 默认 `trust_env=True`，它会读
  **macOS 系统代理设置**（`_scproxy`，不看环境变量）。于是 `http://[::1]:PORT/embed` 也被送到
  本机代理（Clash，实测 127.0.0.1:7890），代理对回环地址回 **502**，embedder 如实翻译成
  `QMD embed endpoint failed: HTTPStatusError`：守护进程明明好好的，记忆却被判成"嵌入不可用"
  而整个降级——系统代理一抖，记忆跟着坏，而且 `env | grep -i proxy` 里什么都看不到。
  现在 `embedder.trust_env_for(base_url)` 对回环地址（`localhost` / `127.*` / `::1` / `0.0.0.0`）
  关掉 `trust_env`，远程端点仍照系统设置走。
- **sqlite-vec 连接必须按线程各一条（2026-09-12 修复）**：`stores/sqlite_vec.py` 原来在
  `__init__` 里建一条连接给所有线程共用，而读取由 provider 线程池（2 个 worker）执行、写入走
  vendor 自己的线程 → 换线程的第二读必炸 `sqlite3.ProgrammingError: SQLite objects created in a
  thread can only be used in that same thread`（表现为"第一轮读成功，之后每轮
  `prefetch_final failed`"）。现在连接是 `threading.local()` 的、按需创建，`close()` 统一收尾
  （`check_same_thread=False` 只用来让收尾不受线程限制，安全性靠"每线程一条连接"）。
- **这套东西曾经一条记忆都没存下来（2026-09-12 验收）**：上面两个读路径问题同时也卡住写入
  （mem0 的 `add()` 一样会 `lemmatize_for_bm25` / `extract_entities`），再加上抽取调用开着思考
  时 `max_tokens` 被思维链吃光、内容为空 → 抽取"成功"但没东西可存。桌面上那次的
  `memory.sqlite`：`memories / messages / entities / history / right_brain / slot_summaries` **全是 0 行**，
  所以每轮读取都是 `0 hits`、助手说"我什么都不记得"。修完之后的验收（`S2S_MEMORY_ROOT=/tmp/…`
  的真实写入 + 读取）：

  ```
  observe -> accepted 2 turns
  memory LLM call model=deepseek-v4-flash thinking=off(thinking) elapsed=2.20s
  [ingest] 入库 2 条：['用户对花生过敏，上次吃花生酱后脸肿了', '用户下周三要去杭州出差，拜访阿里']
  我对什么过敏     -> 2 hits, 2.60s（进程内第一次，冷）   context: - 用户对花生过敏…
  我下周有什么安排 -> 2 hits, 0.38s
  我住在哪里       -> 2 hits, 0.22s
  花生             -> 2 hits, 0.10s
  ```

  冷启动那次 2.6s 略超 client 的 2s 交互预算（第一次读会被丢），之后 0.1–0.4s，靠说话过程中的
  partial prefetch 预热即可，预算不必再放宽。
- **读取路径的 LLM 必须在 timeout 之内（2026-09-12 定位）**：读取（prefetch）只做两件事——
  `vm.classify(text)`（一次查询分类，QMD 模式下是嵌入式的，**不是** LLM）和 `vm.search(...)`
  （嵌入 + 检索）。若换成 LLM 分类器（配置里注入 `QuerySlotClassifier`），它带着
  `timeout=15.0` 与 SDK 默认 `max_retries=2`，开着思考时一次分类就能吃掉几十秒；而 client 只等
  2s、provider 只给 4s → 每轮都是"超时放弃 + 两条 warning"，记忆等于不可用。所以后台调用默认
  关思考且**验真**（见下一条），并且每次记忆 LLM 调用都会打一行
  `memory LLM call model=… thinking=off(<手法>) elapsed=…s`，超时/失败各打一行 warning——下次
  同类问题直接看数值。
- **读取预算是收紧的（2026-09-12 修复）**：读取是投机的，client 只等 2s，所以 provider 侧
  把 `prefetch_*` 的预算压到 `min(interactive_timeout_ms, 4000ms)`，且同一 session 同时只跑
  一个 partial（新 partial 直接丢弃而不是排队）——否则被放弃的读会继续占着线程池和事件
  循环，把后续每一轮都拖慢。
- **服务端兜底：陈旧未回填的工具调用会被放弃（2026-09-12 修复）**：调用声明后 20 秒
  仍没有输出，`Chat.abandon_stale_pending_tool_calls()` 会把该 `function_call` 从历史里
  去掉并告警，而不是让之后每一轮都撞 "Cannot generate a response while function call
  outputs are pending."（旧行为 = 一段会话彻底哑掉）。迟到很久的输出会被拒为
  `invalid_conversation_item` 错误事件（不致命）。
- **后台 LLM 默认关思考，而且要"验真"（2026-09-12 修复）**：抽取 / 标注 / 槽位分类 / 摘要 /
  内心 OS / 记忆清洁这些调用只需要 JSON 或短文本，原来一个思考参数都没传（语音链路反而传了
  `--responses_api_disable_thinking`）。现在 vendored 侧统一走
  `llm_config.create_chat_completion()`：**发一种手法 → 用响应里的 `reasoning_tokens` 验真 →
  不生效就换下一种 → 把赢家按「端点 + 模型」记住**。手法顺序
  `thinking={"type":"disabled"}` → `reasoning_effort="none"` →
  `chat_template_kwargs={"enable_thinking":False}`（都走 `extra_body`）。

  同一个分类请求打到 `api.deepseek.com` 的 `deepseek-v4-flash`（`max_tokens=512`）实测：

  | 手法 | 结果 |
  | --- | --- |
  | `thinking={"type":"disabled"}` | 0.5–1.2s，无 reasoning token ✔ |
  | `reasoning_effort="none"` | 0.7s，无 reasoning token ✔ |
  | `chat_template_kwargs={"enable_thinking":False}` | 4.0s，512/512 token 全进思维链、`finish_reason=length`、内容为空 ✘ |

  最后那种是本地 vLLM/SGLang/Qwen 的标准写法，在 DeepSeek 上**不报错也不生效**：错误信息里
  一个字都看不出原因，调用方只看到"慢 + 空内容"。所以判据只能是响应本身
  （`thinking_took_effect()`），不能是"我们发了什么"；端点若报错点名该字段同样换下一种，
  三种都关不掉时退回不带载荷地调用一次并留一行 warning（关思考是优化，不该把抽取打挂）。
  试错只发生在一个端点第一次调用。
  开关：`S2S_MEMORY_DISABLE_THINKING=0` 打开思考；`S2S_MEMORY_THINKING_MECHANISM` 可手工
  指定手法（`thinking` / `reasoning_effort` / `chat_template_kwargs` / `off`），桌面会把它从
  继承的环境里清掉。桌面按 `llmReasoningEffort` 自动传（`none` → 关），并设
  `COST_LOG_PATH` 把每步 token 用量写到 `logs/memory-cost.jsonl`，方便对比开关前后的开销。
- **第二人称语句的主语不许被翻到用户头上（2026-09-12 修复）**：转写里只有用户说的话、
  没有说话人标签，所以「你」永远是助手。事故现场：用户说「**你叫噜噜**你记住了行不」
  （给助手起名），抽进库的是 **「用户的名字是噜噜」**——主语被翻到用户头上；这条错误记忆
  还排在检索第一，于是之后每次问「你叫什么呀」拿到的都是"用户的名字是噜噜"，助手只能答
  "我是你的语音助手，没有固定名字"。
  修法两层，和 `_JUNK_PATTERNS` 同一个教训（上游提示词开篇是"漏抽就是丢上下文"，
  addendum 里的规则压不过它，所以规则之外还得按词面兜一层）：
  1. **提示词**：`extract_facts_openai._SUBJECT_ADDENDUM` 写清"第二人称 = 助手"，并给了
     正例（`你叫噜噜` → `助手叫噜噜`）与**反例**（`你以后叫我老板` → `用户希望被称呼为老板`；
     `你上次推荐的那家店我去吃了` → `用户去吃了助手推荐的那家店`），免得模型把凡带"你"的
     句子都记成助手的。
  2. **词面守卫**：`_fix_flipped_name_subject()` 在解析阶段把「用户的名字/用户名/姓名是 X」
     改回「助手叫 X」（原话里确实有第二人称起名、且没有第一人称自报名字时才动手）；命中会打
     `[extract] 主语纠正…`。是"改主语"而不是"丢掉"，因为用户明确说了"你记住了行不"——丢掉
     等于名字永远记不住。
  3. **`attributed_to` 保持 `"user"`**：`role=assistant` 的记忆默认不召回
     （`mem0_backend_store` 里 `flt["role"] = {"ne": "assistant"}`），而
     `asks_about_assistant("你叫什么呀")` 实测为 **False**——标成"助手说过的话"反而让它
     永远查不到。所以只在**句子主语**上写"助手"。
  测试：`tests/test_memory_extraction_subject.py`（含"用户自报名字不动"、"你上次推荐的那家店
  我去吃了不动"、"拿不到原话时守卫不猜"、以及模型实际写过的几种形状）。
- **记忆注入搬到了发请求的那一方（2026-09-12 修复）**：注入原来在**客户端**：拿到最终转写 →
  读记忆 → 带着记忆发 `response.create`（`response.instructions` 会被 LM handler 当成本轮的
  系统消息）。但本地链路里，服务端同一时刻就已经知道这句话，并在 **3ms** 内把 LLM 请求
  发出去了（`service.py::_on_transcription_completed` 入队 → `[LLM-REQ]`），而记忆 **117ms**
  后才回来：客户端的 `response.create` 要么被自己的 `_response_active` 守卫跳过，要么被服务端
  拒为 `conversation_already_has_active_response`（**一次会话 45 次**）。结论：记忆永远进不了
  prompt，用户问"你叫什么呀"时模型手上根本没有那条记忆。

  现在读取归 **LLM handler**：`s2s_pipeline` 把 provider 挂到 pipeline 的 LM handler 上
  （`BaseOpenAICompatibleHandler.memory_provider`），`_generate()` 在序列化之后、发请求之前
  `_with_memory()`：读 → `provider.build_injection()` → `inject_into_messages()` 把记忆块插在
  **最后一条用户消息之前**（`memory/injection.py` 里那个函数本来就是为这一步准备的，此前是
  死代码）。谁发请求谁取记忆，同一个线程里先读后发，竞态消失。
  配套：本地模式下客户端**只写不读**（`RealtimeAudioClientConfig.memory_reads_server_side`，
  `MemoryBridge.observe_final()`），也不再把 `turn_detection.create_response` 关掉——响应仍由
  服务端正常创建。云端模式（服务端是 OpenAI）保持原样，仍走客户端那条路。
  预算：`memory_budget_ms`（默认 500ms，`S2S_MEMORY_TURN_BUDGET_MS` 可调）——这一次读取是同步
  等在最前面的，**读多久用户就多听多久静音**，超时就是"这一轮没有记忆"。注入点只看**最后一个
  input item 是不是用户消息**：工具回填轮、带外请求一律不掺记忆。日志：
  `[memory] injected N chars into turn=… in Xms`。
  测试：`tests/test_memory_turn_injection.py`（含真正驱动 `process()`、断言记忆块出现在发给
  provider 的载荷里那一条）。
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
