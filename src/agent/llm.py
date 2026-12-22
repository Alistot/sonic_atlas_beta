"""LLM 适配器：任何 OpenAI 兼容端点；无密钥时 available=False，调用方走确定性兜底。"""
from __future__ import annotations

import json
import re
from typing import Any

import httpx

from .. import config


class LLMError(RuntimeError):
    pass


def _extract_json(text: str) -> Any:
    """从模型输出里抠出 JSON：容忍 ```json 包裹、前后废话。"""
    if not text:
        raise LLMError("空输出")
    t = text.strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t, flags=re.S)
    try:
        return json.loads(t)
    except json.JSONDecodeError:
        pass
    for opener, closer in (("{", "}"), ("[", "]")):
        i, j = t.find(opener), t.rfind(closer)
        if i != -1 and j > i:
            try:
                return json.loads(t[i:j + 1])
            except json.JSONDecodeError:
                continue
    raise LLMError(f"模型未返回可解析 JSON：{t[:200]}")


_WRAPPER_KEYS = {"type", "format", "schema", "data", "items", "results", "list",
                 "reasons", "candidates", "albums", "output", "array", "recommendations"}


def _unwrap_json(data: Any) -> Any:
    """模型常把数组包一层：{"type":"json_object","data":[...]}。

    调用方按 list 处理时会被这层壳骗过去（拿到 dict → isinstance(list) 失败 → 静默用兜底），
    所以在这里剥掉。

    但**只有整个对象的键都是壳名时**才剥。早先的规则是"恰好一个数组字段就剥"，
    结果把 {"is_album":true,"artist":"Rosalía","title":"LUX","scene":[...]} 剥成了
    ["西语前卫流行", ...]——身份识别直接失败，同名专辑又撞回库里那张。
    """
    if not isinstance(data, dict) or not data:
        return data
    if not set(data).issubset(_WRAPPER_KEYS):
        return data
    for k in ("data", "items", "results", "list", "reasons", "candidates",
              "albums", "output", "array", "recommendations"):
        v = data.get(k)
        if isinstance(v, list):
            return v
    return data


def _is_substantive(data: Any) -> bool:
    """这个 JSON 有没有实质内容？

    模型在 json_mode 下偶尔只返回壳：{}、{"type":"json_object"}、{"data":null}。
    这些都不是答案，必须重试，而不是当成功往下走。
    """
    if isinstance(data, list):
        return len(data) > 0
    if isinstance(data, dict):
        return any(k not in ("type", "format", "schema") and v not in (None, "", [], {})
                   for k, v in data.items())
    return False


class LLM:
    def __init__(self) -> None:
        self.provider = self._resolve_provider()
        self.model = config.LLM_MODEL
        self.base_url = config.LLM_BASE_URL
        self.calls = 0
        self.last_error: str | None = None
        # 认证类错误要熔断：否则每条消息都先撞一次 401 再降级，白等一轮网络往返
        self.auth_failed = False
        self.endpoint_note: str | None = None

    @staticmethod
    def _resolve_provider() -> str:
        p = (config.LLM_PROVIDER or "auto").lower()
        if p == "offline":
            return "offline"
        if p in ("openai", "auto"):
            return "openai" if config.LLM_API_KEY else "offline"
        return "offline"

    # key 前缀和端点必须配套，配错时 401 的信息会伪装成"key 无效"，极易误判。
    _KEY_ENDPOINT = (
        ("sk-or-", "https://openrouter.ai/api/v1", "OpenRouter"),
        ("sk-ant-", "https://api.anthropic.com/v1", "Anthropic"),
        ("sk-proj-", "https://api.openai.com/v1", "OpenAI"),
    )

    def _endpoint_mismatch(self) -> tuple[str, str] | None:
        """key 前缀指向 A 家、端点却是 B 家 → 返回 (正确端点, 服务商名)。"""
        key = config.LLM_API_KEY or ""
        cur = (self.base_url or "").lower()
        for prefix, base, name in self._KEY_ENDPOINT:
            if key.startswith(prefix) and name.lower() not in cur:
                return base, name
        return None

    @property
    def available(self) -> bool:
        return self.provider != "offline" and not self.auth_failed

    def describe(self) -> dict:
        return {"provider": self.provider if self.available else "offline",
                "model": self.model if self.available else None,
                "configured": self.provider != "offline",
                "base_url": self.base_url,
                "note": self.endpoint_note,
                "reason": self.last_error}

    def probe(self) -> bool:
        """启动时打一次极小的请求，把"配了 key 但 key 不通"这件事提前暴露。

        不这么做的话，健康接口会一直显示"在线"，实际每条消息都在 401 后静默降级。
        """
        if not self.available:
            return False
        payload = {"model": self.model, "max_tokens": 16,
                   "messages": [{"role": "user", "content": "ping"}]}
        try:
            r = self._call(payload)
        except LLMError:
            return False
        return r.status_code < 400

    def chat(self, messages: list[dict], *, json_mode: bool = False,
             temperature: float = 0.3, max_tokens: int = 1200,
             think: bool | None = None) -> str:
        if not self.available:
            raise LLMError(self.last_error or "未配置 LLM，走兜底逻辑")
        payload: dict[str, Any] = {
            "model": self.model, "messages": messages,
            "temperature": temperature, "max_tokens": max_tokens,
            "reasoning": {"enabled": config.LLM_THINK if think is None else bool(think)},
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}

        r = self._call(payload)
        # 有些端点不认 reasoning 字段，会直接 400；去掉再发一次，别把功能整死
        if r.status_code == 400 and "reasoning" in (r.text or "").lower():
            payload.pop("reasoning", None)
            r = self._call(payload)
        if r.status_code >= 400:
            self.last_error = f"HTTP {r.status_code}: {r.text[:200]}"
            if r.status_code in (401, 403):
                self.auth_failed = True
                hint = ""
                alt = self._endpoint_mismatch()
                if alt:
                    hint = f"；该 key 前缀属于 {alt[1]}，正确端点应为 {alt[0]}"
                self.last_error = ("认证失败（HTTP %s）%s，已切到离线规则模式"
                                   % (r.status_code, hint or "：key 被端点拒绝"))
            raise LLMError(self.last_error)
        self.calls += 1
        try:
            content = r.json()["choices"][0]["message"].get("content") or ""
        except (KeyError, ValueError) as e:
            self.last_error = f"响应结构异常：{r.text[:160]}"
            raise LLMError(self.last_error) from e

        # 推理型模型（deepseek-v4.1、o 系列）会把预算先花在 reasoning 上：content 直接是空串，
        # finish_reason 却是 stop。旧做法是"放大预算重试"，实测同一条 prompt 从 4 秒变成 34 秒
        # 还不一定出东西；正确做法是**先关掉推理重来**，仍然空再放大预算。
        if not content.strip():
            reasoning = 0
            try:
                reasoning = (r.json().get("usage", {}).get("completion_tokens_details", {})
                             .get("reasoning_tokens") or 0)
            except ValueError:
                pass
            if payload.get("reasoning", {}).get("enabled") is not False:
                alt = dict(payload, reasoning={"enabled": False})
                r_alt = self._post(alt)
                if r_alt.status_code < 400:
                    try:
                        content = r_alt.json()["choices"][0]["message"].get("content") or ""
                    except ValueError:
                        content = ""
                    if content.strip():
                        self.endpoint_note = self.endpoint_note or (
                            "该模型为推理型，结构化输出时已自动关闭推理（快 5-8 倍）")
                        self.calls += 1
                        return content
            bigger = dict(payload, max_tokens=min(6000, max(1500, max_tokens * 5)))
            r2 = self._post(bigger)
            if r2.status_code < 400:
                try:
                    content = r2.json()["choices"][0]["message"].get("content") or ""
                except ValueError:
                    content = ""
                if content.strip():
                    self.endpoint_note = self.endpoint_note or (
                        f"该模型为推理型，max_tokens 需≥{bigger['max_tokens']}，已自动放大重试")
                    self.calls += 1
                    return content
            self.last_error = (f"模型返回空内容（推理型，thinking 已用掉 {reasoning} tokens，"
                               f"max_tokens={max_tokens} 预算不足）")
            raise LLMError(self.last_error)
        return content

    def _call(self, payload: dict) -> httpx.Response:
        """发请求；401 且 key 前缀与端点不配套时换到正确端点重试一次。

        没这层的话，"sk-or- 打到 DeepSeek"会一直报"key 无效"，人被错误信息带偏。
        """
        r = self._post(payload)
        if r.status_code in (401, 403):
            alt = self._endpoint_mismatch()
            if alt:
                base, name = alt
                r2 = self._post(payload, base=base)
                if r2.status_code < 400:
                    self.base_url = base
                    self.endpoint_note = (
                        f"端点与 key 不匹配，已自动改用 {name}（{base}）；"
                        f"建议把 .env 的 LLM_BASE_URL 改成该地址")
                    return r2
        return r

    def _post(self, payload: dict, base: str | None = None) -> httpx.Response:
        """发一次请求；网络异常收敛成 LLMError，不往上抛 httpx 类型。"""
        url = f"{(base or self.base_url).rstrip('/')}/chat/completions"
        try:
            with httpx.Client(timeout=config.LLM_TIMEOUT) as c:
                return c.post(url,
                              headers={"Authorization": f"Bearer {config.LLM_API_KEY}",
                                       "Content-Type": "application/json"},
                              json=payload)
        except httpx.HTTPError as e:
            self.last_error = f"网络错误：{e}"[:200]
            raise LLMError(self.last_error) from e

    def json(self, system: str, user: str, *, temperature: float = 0.2,
             max_tokens: int = 1200, retries: int = 1,
             think: bool | None = None) -> Any:
        """要 JSON。两种常见的失败都在这里兜住：

        1) 模型只吐一个空壳（{"type":"json_object"}）就收工 → 重来，并叫它别再包壳；
        2) 输出被 token 预算截断，JSON 不完整 → 放大预算重来。
        不兜的话调用方只拿到 {}，只能静默退回规则兜底，问题被藏起来
        （实测：五张推荐卡理由全一样、正文全是模板）。
        """
        data: Any = None
        last_err: Exception | None = None
        budget = max_tokens
        for attempt in range(retries + 1):
            try:
                raw = self.chat([{"role": "system", "content": system},
                                 {"role": "user", "content": user}],
                                json_mode=True, temperature=temperature, max_tokens=budget,
                                think=think)
                data = _unwrap_json(_extract_json(raw))
                if _is_substantive(data):
                    return data
                user = (user + "\n\n（上一次只返回了空的 JSON 壳。这次直接输出要求的内容本身，"
                                "不要再包一层 {\"type\": ...}。）")
            except LLMError as e:
                last_err = e
                budget = min(8000, int(budget * 1.6))
                if attempt >= retries:
                    raise
        if data is not None:
            return data
        raise last_err or LLMError("模型返回的 JSON 无法解析")


_shared: LLM | None = None


def get_llm() -> LLM:
    global _shared
    if _shared is None:
        _shared = LLM()
    return _shared
