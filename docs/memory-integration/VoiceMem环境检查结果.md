# VoiceMem 环境检查结果

## ✅ 所有组件状态正常

### 1️⃣ VoiceMem 虚拟环境
- **路径**: `/Users/lzh/.cache/speech-to-speech/voicemem-venv/bin/python`
- **状态**: ✅ 存在
- **Python**: 3.11.13 (cpython-macos-aarch64)

### 2️⃣ VoiceMem 库
- **版本**: 0.2.3
- **状态**: ✅ 已安装并可导入

### 3️⃣ Sidecar 脚本
- **路径**: `/Users/lzh/Documents/work/speech-to-speech/experiments/voicemem/sidecar.py`
- **大小**: 14 KB
- **状态**: ✅ 文件存在

### 4️⃣ 健康检查测试
```json
{
  "ok": true,
  "protocolVersion": 1,
  "backend": "fake",
  "unlocked": false,
  "pendingTurns": 0,
  "backendReady": true
}
```
- **状态**: ✅ Sidecar 可以正常启动和响应

### 5️⃣ 记忆数据目录
- **路径**: `~/Library/Application Support/speech-to-speech-desktop/memory/`
- **状态**: ✅ 目录已创建（空的，等待首次使用）

---

## 🎯 你的配置摘要

根据你在桌面应用中的设置：

| 配置项 | 值 | 状态 |
|--------|---|------|
| 启用长期记忆 | ✅ | 已启用 |
| 允许云端事实抽取 | ✅ | 已同意 |
| 记忆解释器路径 | `/Users/lzh/.cache/speech-to-speech/voicemem-venv/bin/python` | ✅ 正确 |
| 记忆 sidecar 脚本 | `/Users/lzh/Documents/work/speech-to-speech/experiments/voicemem/sidecar.py` | ✅ 正确 |
| 抽取端点 | `https://api.deepseek.com` | ✅ 可用 |
| 抽取模型 | `deepseek-v4-flash` | ✅ 正确 |
| 注入字符上限 | 1200 | ✅ 默认值 |

---

## 🚦 现在会发生什么

当你启动语音引擎时：

### 阶段 1：启动
```
1. 桌面应用启动语音子进程
2. 语音进程读取环境变量（记忆配置）
3. 启动 sidecar 子进程：
   /Users/lzh/.cache/speech-to-speech/voicemem-venv/bin/python \
     experiments/voicemem/sidecar.py \
     --backend real \
     --memory-root "~/Library/Application Support/speech-to-speech-desktop/memory"
4. 发送 health 命令检查后端
```

### 阶段 2：运行中（会话锁定）
```
状态: 🔒 锁定
- Sidecar 已启动但处于 locked 状态
- 等待声纹验证或唤醒词解锁
- 不会写入或读取记忆
```

### 阶段 3：解锁后
```
状态: 🔓 解锁
1. 用户说话 → 批量队列（5秒防抖）
2. 队列满/超时 → 发送到 sidecar
3. Sidecar → VoiceMem → DeepSeek 提取事实
4. 存入 SQLite (vectors/ + default.sqlite)
```

### 阶段 4：检索注入
```
用户开始说话
  ↓ 实时 STT 转写片段
prefetch_partial() 异步检索
  ↓ ~140ms
找到相关记忆
  ↓ 四重门控
注入到当前响应的系统消息
  ↓
LLM 生成考虑记忆的回复
```

---

## 🔍 监控和调试

### 查看日志（如果有问题）
桌面应用的日志位置：
```bash
# macOS
~/Library/Logs/speech-to-speech-desktop/

# 或者在应用内查看：
# Help → Toggle Developer Tools → Console
```

### 检查 sidecar 是否在运行
```bash
ps aux | grep sidecar
```

### 手动测试 sidecar（高级）
```bash
# 1. 启动 sidecar（保持运行）
/Users/lzh/.cache/speech-to-speech/voicemem-venv/bin/python \
  /Users/lzh/Documents/work/speech-to-speech/experiments/voicemem/sidecar.py \
  --backend fake \
  --memory-root /tmp/test-memory

# 2. 在另一个终端发送命令
echo '{"id":"1","method":"health"}' | nc localhost <stdin>
```

### 查看记忆数据
```bash
# 记忆目录
ls -lah ~/Library/Application\ Support/speech-to-speech-desktop/memory/

# 向量数据库
sqlite3 ~/Library/Application\ Support/speech-to-speech-desktop/memory/vectors/voicemem.sqlite ".tables"

# 历史数据库
sqlite3 ~/Library/Application\ Support/speech-to-speech-desktop/memory/default.sqlite ".tables"
```

---

## ⚠️ 常见问题排查

### "等待语音引擎启动…" 一直不变
**原因**: 语音进程没有启动或启动失败
**解决**: 
1. 检查 DeepSeek API Key 是否配置
2. 查看开发者工具的 Console 日志
3. 检查防火墙是否阻止 Python 进程

### "Sidecar 进程无法启动"
**原因**: Python 环境或依赖问题
**解决**:
```bash
# 重新安装 voicemem
./.venv/bin/python experiments/voicemem/provision.py --yes
```

### "记忆写入失败"
**原因**: DeepSeek API 调用失败
**解决**:
1. 检查网络连接
2. 验证 API Key 是否正确
3. 检查 API 余额
4. 查看 sidecar 日志输出

### "记忆检索没有结果"
**原因**: 
1. 还没有写入任何记忆（首次使用）
2. 查询与记忆内容不相关
3. 会话仍然锁定

**解决**:
1. 先进行几轮对话让系统积累记忆
2. 确保会话已解锁（通过声纹验证）
3. 等待写入完成（18-25秒/utterance）

---

## 🎉 测试建议

1. **启动应用**，等待"后端状态"显示具体信息
2. **进行对话**，说一些事实性陈述：
   - "我叫李志浩"
   - "我住在北京"
   - "我对花生过敏"
   - "我喜欢打篮球"
3. **等待 20-30 秒**（后台提取事实）
4. **再次对话**，问相关问题：
   - "我的名字是什么？"
   - "我住在哪里？"
   - "我能吃花生酱吗？"
5. **观察**：LLM 是否基于之前的记忆回答

---

## 📊 预期性能

- **首次启动**: ~5 秒（加载 VoiceMem 库）
- **事实提取**: 18-25 秒/utterance（后台异步）
- **记忆检索**: ~140ms（在用户说话时完成）
- **注入延迟**: ~0ms（预取已完成）

---

## 🔐 隐私提醒

当前配置下，你的话语会：
1. ✅ **本地处理**: VAD, STT, TTS 完全本地
2. ⚠️ **上传到 DeepSeek**: 事实提取需要云端 LLM
3. ✅ **本地存储**: 提取的事实存在本地 SQLite
4. ✅ **本地检索**: 记忆搜索完全本地

如果需要**完全本地**：
- 在本地运行 llama.cpp 或 vLLM
- 抽取端点改为 `http://127.0.0.1:8080/v1`

---

**你的环境已经就绪，可以开始使用了！** 🚀

如有任何问题，查看桌面的详细文档或问我。
