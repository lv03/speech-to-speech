"""模型与端点的唯一解析口。

原来每个组件各写各的：有的 ``构造参数 → env → 默认``，有的只读 env，有的直接
写死模型名；env 变量名也散着（``OPENAI_MODEL`` / ``OPENAI_CHAT_MODEL`` /
``OPENAI_EMBEDDING_MODEL`` / ``OPENAI_TTS_MODEL`` / ``OPENAI_REALTIME_MODEL``），
其中两个还是 **import 时**读的——设完 env 再 import 才生效，顺序反了就静默失效。
结果是"换个模型"这件事要改好几个地方，漏一个就成了配置只生效一半。

这里把它收成五个**角色**（role），每个角色都可选、可分别配：

    role        默认                      谁在用
    ─────────────────────────────────────────────────────────────────────────
    chat        gpt-4o-mini               后台整理记忆：抽取 / 标注 / 槽位分类 /
                                          摘要 / 内心 OS / 右脑清洁
    reply       跟随 chat                 用户直接听得见的回复
    embedding   text-embedding-3-small
    tts         gpt-4o-mini-tts           （本地后端这里填的是 voice 文件路径）
    realtime    gpt-realtime

角色名就是**唯一的词汇**，三个入口说的都是它，env 变量名由角色名派生（见
``env_name()``）：``chat`` → ``VOICEMEM_CHAT_MODEL``、``reply`` →
``VOICEMEM_REPLY_MODEL``，以此类推。

旧的 ``OPENAI_MODEL`` / ``OPENAI_CHAT_MODEL`` / ``OPENAI_EMBEDDING_MODEL`` /
``OPENAI_TTS_MODEL`` / ``OPENAI_REALTIME_MODEL`` 仍然认（新名字优先）。改名是因为
这五个变量**只有本项目自己读**，openai SDK 和 mem0 一个都不读——挂着 OPENAI_ 的
名字，却在用户拿 DeepSeek / Qwen / vLLM 时逼人去设一个跟 OpenAI 无关的变量。

``OPENAI_API_KEY`` / ``OPENAI_BASE_URL`` **不改名**：那两个是 openai SDK 和 mem0
自己直接读的（``openai/_client.py`` 里 ``os.environ.get("OPENAI_API_KEY")``），
我们改了它们读不到，就成了"配了一半"——本项目支持任何 OpenAI 兼容端点，把
base_url 指过去即可，那两个变量此时表示的是"协议"，不是"厂商"。

一条优先级链，就近的赢——同一件事，写在哪一层由场景决定，不是"要配好几遍"：

    组件显式参数  >  models={...}  >  VOICEMEM_*_MODEL  >  旧的 OPENAI_*  >  默认值

    OpenAIAdditiveExtractorConfig(model="o4-mini")     # 单个组件，最就近
    VoiceMem(models={"chat": "gpt-4.1-mini"})          # 进程级（落在 MODELS 上）
    export VOICEMEM_CHAT_MODEL=gpt-4.1-mini            # 部署时配，代码不用动

每次取值时现算，所以 import 顺序、env 什么时候设都不影响。

``reply`` 默认跟随 ``chat``：回复是听得见的一路，允许单独配一个更强的模型，但
不配的时候不该出现"设了 OPENAI_MODEL 而回复还在用默认模型"这种一半生效。

换**实现**（换成本地模型、自建服务）是另一件事，走 VoiceMem 的可注入位
（embedder / tts / classifier ...）；这里只管**模型名和端点**。
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

#: 角色默认值为 None 表示"跟随 chat"。
_FOLLOW_CHAT = None
#: 区分"没传 default"和"传了 default=None"。
_UNSET = object()


def env_name(role: str) -> str:
    """env 变量名从角色名**机械派生**：``chat`` → ``VOICEMEM_CHAT_MODEL``。

    手写一张角色→变量名的对照表，迟早会有一行写错，加新角色时也总会忘了补——
    这种错误是静默的（读了一个谁都没设的变量，安静地掉回默认值）。派生出来就
    不可能对不上。
    """
    return f"VOICEMEM_{role.upper()}_MODEL"


@dataclass(frozen=True)
class Role:
    default: str | None
    #: 改名前的变量名。这个没法派生（旧名字本来就不成规律），只能一条条列；
    #: 仍然认，但新名字优先。
    legacy: str = ""


ROLES: dict[str, Role] = {
    "chat":      Role("gpt-4o-mini",            legacy="OPENAI_MODEL"),
    "reply":     Role(_FOLLOW_CHAT,             legacy="OPENAI_CHAT_MODEL"),
    "embedding": Role("text-embedding-3-small", legacy="OPENAI_EMBEDDING_MODEL"),
    "tts":       Role("gpt-4o-mini-tts",        legacy="OPENAI_TTS_MODEL"),
    "realtime":  Role("gpt-realtime",           legacy="OPENAI_REALTIME_MODEL"),
}


class Models:
    """进程级模型表。惰性取值——每次 get 现读，不在构造时定死。"""

    def __init__(self) -> None:
        self._over: dict[str, str] = {}

    def update(self, mapping: dict[str, str] | None = None, **kw: str) -> "Models":
        """设置 override。未知 role 直接报错——写错名字静默不生效比报错难查得多。

        这张表是**进程级**的，不是每个 VoiceMem 实例一份。同一进程里第二个实例
        传了不同的模型，会把第一个的也改掉——这一点容易被 ``VoiceMem(models=...)``
        的写法误导，所以真发生时打一行出来，不让它静默。
        """
        for role, name in {**(mapping or {}), **kw}.items():
            if role not in ROLES:
                raise ValueError(f"未知的模型角色 {role!r}，可选：{', '.join(ROLES)}")
            if not name:
                continue
            name = str(name).strip()
            prev = self._over.get(role)
            if prev and prev != name:
                print(f"[models] {role}: {prev} → {name}。模型表是进程级的，"
                      f"这次覆盖对已经建好的 VoiceMem 同样生效。", flush=True)
            self._over[role] = name
        return self

    def get(self, role: str = "chat", explicit: str | None = None,
            default: str | None = _UNSET) -> str | None:
        """``default`` 显式给了就顶掉角色自带的默认值——本地 TTS 后端用得上：
        它的"模型"是一个 voice 文件路径，没有通用默认，给 None 让它自己报错。"""
        if role not in ROLES:
            raise ValueError(f"未知的模型角色 {role!r}，可选：{', '.join(ROLES)}")
        spec = ROLES[role]
        name = (explicit or self._over.get(role)
                or os.environ.get(env_name(role), "").strip()
                or (os.environ.get(spec.legacy, "").strip() if spec.legacy else ""))
        if name:
            return name.strip()
        if default is not _UNSET:
            return default
        return spec.default if spec.default is not _FOLLOW_CHAT else self.get("chat")

    def as_dict(self) -> dict[str, str]:
        """当前生效的全表，打日志/排查用。"""
        return {role: self.get(role) for role in ROLES}

    def explain(self) -> str:
        """一行一个角色：现在用的是谁、env 变量叫什么。排查"到底走的哪个模型"。"""
        return "\n".join(f"{role:<10} {self.get(role):<24} {env_name(role)}"
                          for role in ROLES)

    # 便利属性：MODELS.chat / MODELS.reply / ...
    chat = property(lambda self: self.get("chat"))
    reply = property(lambda self: self.get("reply"))
    embedding = property(lambda self: self.get("embedding"))
    tts = property(lambda self: self.get("tts"))
    realtime = property(lambda self: self.get("realtime"))


#: 进程级单例。VoiceMem(models=...) 和 from_config({"models": ...}) 都落在它上面。
MODELS = Models()


def resolve_model(explicit: str | None = None, role: str = "chat",
                  default: str | None = _UNSET) -> str | None:
    """显式参数 → override → env（新名字，再旧名字）→ 默认。"""
    return MODELS.get(role, explicit, default)


def resolve_api_key(explicit: str | None = None) -> str | None:
    """显式参数 → ``OPENAI_API_KEY`` → None（让调用方自己决定报什么错）。

    名字不改成 VOICEMEM_*：openai SDK 和 mem0 会绕过本项目直接读它，改名会变成
    一半组件有 key、一半没有。用别家模型时把 ``OPENAI_BASE_URL`` 指过去即可，
    这两个变量此时表示的是**协议**，不是厂商。
    """
    return explicit or os.environ.get("OPENAI_API_KEY")


def resolve_base_url(explicit: str | None = None) -> str | None:
    """显式参数 → ``OPENAI_BASE_URL`` → None（让 SDK 走官方端点）。

    这里刻意不加 ``VOICEMEM_BASE_URL`` 别名：mem0 和 openai SDK 会绕过本项目
    直接读 ``OPENAI_BASE_URL``，只设新名字会变成一半的组件指向自建端点、
    另一半仍打真 OpenAI——比名字不好看糟糕得多。
    """
    return explicit or os.environ.get("OPENAI_BASE_URL") or None


#: 记忆侧的后台 LLM（抽取 / 标注 / 槽位分类 / 摘要 / 内心 OS / 记忆清洁）只需要 JSON 或
#: 短文本，让它们思考只会更慢更贵。默认关掉，手法与语音链路对同一端点的做法一致
#: （见 ``LLM/base_openai_compatible_language_model._build_extra_body``）。
#: 置 ``0`` 可打开（例如换成必须思考的模型）。
DISABLE_THINKING_ENV = "S2S_MEMORY_DISABLE_THINKING"

#: 记忆侧每次 LLM 调用都记一行：慢的元凶往往就在这里（读取路径的查询分类，
#: 抽取路径的事实抽取），而它以前完全不可见。
_LLM_LOGGER = logging.getLogger("speech_to_speech.memory.llm")

#: 记忆侧自己的端点变量（桌面就是这么传的）。没有 ``OPENAI_BASE_URL`` 时用它判断厂商。
MEMORY_BASE_URL_ENV = "S2S_MEMORY_BASE_URL"

_OFFICIAL_OPENAI_BASE_URL = "https://api.openai.com/v1"
_FALSY = {"", "0", "false", "no", "off"}

#: 关思考的**手法**。同一个意思各家字段名不同，而且"认不认"是静默的——同一个分类请求
#: （``max_tokens=512``）打到 ``api.deepseek.com`` 的 ``deepseek-v4-flash`` 上实测：
#:
#:   thinking={"type": "disabled"}                     reasoning_tokens 消失，0.5–1.2s  ✔
#:   reasoning_effort="none"                           reasoning_tokens 消失，0.7s     ✔
#:   chat_template_kwargs={"enable_thinking": False}   512/512 token 全进思维链、       ✘
#:                                                    finish_reason=length、content 空、4.0s
#:
#: 最后那种是本地 vLLM/SGLang/Qwen 的标准写法，在 DeepSeek 上**既不报错也不生效**：
#: 调用方只看到"慢 + 空内容"，真正的原因一个字都不在错误里。所以不能只押一种手法，
#: 得发出去之后用响应里的 ``reasoning_tokens`` 验真：还在推理就换下一种，把赢家按
#: 「端点 + 模型」记在进程里，试错只发生在一个端点第一次调用时。
THINKING_MECHANISMS: tuple[str, ...] = ("thinking", "reasoning_effort", "chat_template_kwargs")

#: 手工指定手法，跳过自动试：``thinking`` / ``reasoning_effort`` /
#: ``chat_template_kwargs`` / ``off``（完全不发载荷）。默认 ``auto``。
THINKING_MECHANISM_ENV = "S2S_MEMORY_THINKING_MECHANISM"

#: (base_url, model) → 已验证生效的手法。
_MECHANISM_CACHE: dict[tuple[str, str], str] = {}
#: 已经为哪些端点报过"这个模型关不掉思考"，免得每次调用都刷一行。
_WARNED_ENDPOINTS: set[tuple[str, str]] = set()


def thinking_disabled(explicit: bool | None = None) -> bool:
    """后台 LLM 是否关思考：显式参数 → ``S2S_MEMORY_DISABLE_THINKING`` → 默认关。"""
    if explicit is not None:
        return bool(explicit)
    raw = os.environ.get(DISABLE_THINKING_ENV)
    if raw is None:
        return True
    return raw.strip().lower() not in _FALSY


def is_official_openai(base_url: str | None) -> bool:
    """官方 OpenAI 端点不接受这套 provider 专用的 ``extra_body`` 字段。"""
    if not base_url:
        return False
    return base_url.rstrip("/") == _OFFICIAL_OPENAI_BASE_URL


def _effective_base_url(explicit: str | None = None) -> str | None:
    return explicit or resolve_base_url() or os.environ.get(MEMORY_BASE_URL_ENV) or None


def _mechanism_payload(mechanism: str) -> dict[str, Any]:
    """手法 → ``chat.completions.create`` 的载荷（统一塞进 ``extra_body``）。

    都走 ``extra_body``：这些字段不是 openai SDK 的一等参数，直接当关键字传会在
    类型检查那一层就炸。
    """
    if mechanism == "thinking":
        return {"extra_body": {"thinking": {"type": "disabled"}}}
    if mechanism == "reasoning_effort":
        return {"extra_body": {"reasoning_effort": "none"}}
    if mechanism == "chat_template_kwargs":
        return {"extra_body": {"chat_template_kwargs": {"enable_thinking": False}}}
    raise ValueError(f"未知的关思考手法 {mechanism!r}")


def _endpoint_key(base_url: str | None, model: Any = None) -> tuple[str, str]:
    return (base_url or "", str(model or ""))


def _default_mechanism(base_url: str | None) -> str:
    """先试哪个：只看端点的历史证据，**不代表生效**（生效与否一律由响应验真）。"""
    host = urlparse(base_url or "").netloc.lower()
    if "deepseek" in host:
        return "thinking"
    return "chat_template_kwargs"


def _candidate_mechanisms(base_url: str | None, model: Any = None) -> list[str]:
    """这个端点该按什么顺序试；空列表 = 不发载荷。"""
    override = os.environ.get(THINKING_MECHANISM_ENV, "").strip().lower()
    if override and override != "auto":
        if override == "off":
            return []
        if override in THINKING_MECHANISMS:
            return [override]
        _LLM_LOGGER.warning(
            "%s=%r 不是有效手法（可选 %s / off / auto），按 auto 处理",
            THINKING_MECHANISM_ENV, override, " / ".join(THINKING_MECHANISMS),
        )
    default = _default_mechanism(base_url)
    ordered = [default, *[m for m in THINKING_MECHANISMS if m != default]]
    winner = _MECHANISM_CACHE.get(_endpoint_key(base_url, model))
    if winner in ordered:                       # 学到的赢家排最前，下次一击命中
        ordered.remove(winner)
        ordered.insert(0, winner)
    return ordered


def _field(obj: Any, name: str) -> Any:
    """SDK 对象与裸 dict 都能取值——指纹/usage 在两种形态下都出现过。"""
    if obj is None:
        return None
    if isinstance(obj, dict):
        return obj.get(name)
    return getattr(obj, name, None)


def reasoning_tokens(response: Any) -> int:
    """这次响应花了多少思维链 token；端点不报这个字段时算 0。"""
    usage = _field(response, "usage")
    details = _field(usage, "completion_tokens_details")
    value = _field(details, "reasoning_tokens")
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def thinking_took_effect(response: Any) -> bool:
    """关思考到底有没有生效——**唯一可信的判据是响应本身**，不是我们发了什么。"""
    return reasoning_tokens(response) == 0


def thinking_kwargs(base_url: str | None = None, *, explicit: bool | None = None,
                    model: Any = None) -> dict[str, Any]:
    """给 ``chat.completions.create`` 用的关思考载荷；不需要时返回空 dict。

    端点未知或指向官方 OpenAI 时返回空（那条路会直接拒掉这类 provider 私有字段）。
    非流式调用建议直接用 :func:`create_chat_completion`：它会验真并学会这个端点认哪种。
    """
    if not thinking_disabled(explicit):
        return {}
    resolved = _effective_base_url(base_url)
    if resolved is None or is_official_openai(resolved):
        return {}
    candidates = _candidate_mechanisms(resolved, model)
    return _mechanism_payload(candidates[0]) if candidates else {}


def _rejects_thinking_payload(exc: BaseException) -> bool:
    """错误信息是否在抱怨我们多传的那个字段（而不是别的问题）。"""
    text = str(exc).lower()
    return any(word in text for word in
               ("chat_template_kwargs", "enable_thinking", "reasoning_effort", "thinking"))


def _merge_payload(kwargs: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    merged = dict(kwargs)
    extra = payload.get("extra_body")
    existing = merged.get("extra_body")
    if isinstance(existing, dict) and isinstance(extra, dict):
        merged["extra_body"] = {**existing, **extra}
    else:
        merged.update(payload)
    return merged


def create_chat_completion(
    client: Any,
    *,
    base_url: str | None = None,
    explicit: bool | None = None,
    **kwargs: Any,
) -> Any:
    """``client.chat.completions.create``，带上**验证过生效**的关思考载荷。

    三步一次说清：

    1. 先按端点顺序发一种手法；
    2. 看响应里还有没有 ``reasoning_tokens``——有就说明这次手法被静默忽略了，
       换下一种（不是重试，是换字段）；端点报错点名该字段的也一样换；
    3. 学到的手法按「端点 + 模型」记住，之后不再试。

    全都关不掉时（模型只支持思考）退回原样调用一行 WARNING——关思考是优化，
    不该把抽取/分类本身打挂。
    """
    model = kwargs.get("model")
    if not thinking_disabled(explicit):
        return _create_with_log(client, kwargs, {}, model, "default")
    resolved = _effective_base_url(base_url)
    if resolved is None or is_official_openai(resolved):
        # 端点未知（交给 SDK）或官方 OpenAI：都不发 provider 私有字段。
        return _create_with_log(client, kwargs, {}, model, "default")

    last_response: Any = None
    for mechanism in _candidate_mechanisms(resolved, model):
        payload = _mechanism_payload(mechanism)
        started = time.monotonic()
        try:
            response = client.chat.completions.create(**_merge_payload(kwargs, payload))
        except Exception as exc:  # noqa: BLE001 - 只看是不是在抱怨这个字段
            if _rejects_thinking_payload(exc):
                _LLM_LOGGER.info("memory LLM 端点不收 %s 手法，换下一种：%s", mechanism, exc)
                continue
            _LLM_LOGGER.warning(
                "memory LLM call failed model=%s thinking=%s elapsed=%.2fs: %s",
                model, f"off({mechanism})", time.monotonic() - started, exc,
            )
            raise
        if thinking_took_effect(response):
            _MECHANISM_CACHE[_endpoint_key(resolved, model)] = mechanism
            _log_llm_call(model, f"off({mechanism})", started)
            return response
        _LLM_LOGGER.info(
            "memory LLM 端点静默忽略 %s 手法（reasoning_tokens=%d），换下一种",
            mechanism, reasoning_tokens(response),
        )
        last_response = response

    if last_response is not None:
        key = _endpoint_key(resolved, model)
        if key not in _WARNED_ENDPOINTS:
            _WARNED_ENDPOINTS.add(key)
            _LLM_LOGGER.warning(
                "memory LLM 端点 %s 的模型 %s 关不掉思考（%s 都试过）：后台记忆调用会明显"
                "变慢，小 max_tokens 还会被思维链吃光导致空回复；可用 %s 指定手法或换模型。",
                resolved, model, " / ".join(THINKING_MECHANISMS), THINKING_MECHANISM_ENV,
            )
        return last_response
    # 所有手法都被端点拒掉：退回不带载荷，至少这次调用要成。
    return _create_with_log(client, kwargs, {}, model, "default")


def _create_with_log(client: Any, kwargs: dict[str, Any], payload: dict[str, Any],
                     model: Any, label: str) -> Any:
    """不带（或不带成）关思考载荷的调用路径，失败照样留一行。"""
    started = time.monotonic()
    try:
        response = client.chat.completions.create(
            **(_merge_payload(kwargs, payload) if payload else kwargs))
    except Exception as exc:
        _LLM_LOGGER.warning(
            "memory LLM call failed model=%s thinking=%s elapsed=%.2fs: %s",
            model, label, time.monotonic() - started, exc,
        )
        raise
    _log_llm_call(model, label, started)
    return response


def _log_llm_call(model: Any, label: str, started: float) -> None:
    """每次记忆侧 LLM 调用一行：慢的元凶与"关思考到底有没有生效"都在这里看。"""
    _LLM_LOGGER.info(
        "memory LLM call model=%s thinking=%s elapsed=%.2fs",
        model,
        label,
        time.monotonic() - started,
    )


#: 旧名字，保持 import 不炸。
CHAT_MODEL_DEFAULT = ROLES["chat"].default
