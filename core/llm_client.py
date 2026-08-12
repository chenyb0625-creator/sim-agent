"""
LLM 客户端 — 统一封装三套后端 + 多后端 fallback 链。

支持后端：
  - tsinghua_madmodel_671b  : 清华 madmodel DeepSeek-R1-671B（首选，并发有限会繁忙）
  - tsinghua_madmodel_32b   : 清华 madmodel DeepSeek-R1-Distill-32B（671B 繁忙时回退）
  - ollama_local            : cyber 服务器 Ollama (SSH 隧道 127.0.0.1:11435)
  - openai_compat           : 任意 OpenAI 兼容 API

Fallback 链（默认）：
  671B 繁忙 → 32B → ollama 14B → 外部 API
  每个后端独立重试，繁忙/超时/出错自动切下一个。
"""

from __future__ import annotations

import json
import time
import logging
from dataclasses import dataclass, field
from typing import Any, Iterator

import requests

logger = logging.getLogger(__name__)


# ─────────────────────────── 数据结构 ────────────────────────────

@dataclass
class Message:
    """对话消息。支持纯文本和多模态（文本+图片）。

    多模态用法：
        msg = Message("user", "看这张截图", images=["frame_001.png"])
        # 或用 base64：
        msg = Message("user", "分析这帧", images=[("base64", b"...")])
        # 或用 data URI：
        msg = Message("user", "分析这帧", images=[("data", "data:image/png;base64,iVBOR...")])

    images 参数：
        - str: 文件路径（运行时读取并编码）
        - ("base64", bytes): 已编码的原始字节
        - ("data", "data:image/png;base64,..."): 已格式化的 data URI
        - ("url", "https://..."): 远程图片 URL（不下载，直接传给 API）
    """
    role: str            # "system" | "user" | "assistant"
    content: str
    images: list | None = None   # 多模态图片列表

    def to_dict(self) -> dict:
        if not self.images:
            return {"role": self.role, "content": self.content}
        # 构造 OpenAI 兼容的多模态 content
        parts: list[dict] = []
        if self.content:
            parts.append({"type": "text", "text": self.content})
        for img in self.images:
            url = self._resolve_image(img)
            if url:
                parts.append({"type": "image_url", "image_url": {"url": url}})
        return {"role": self.role, "content": parts}

    @staticmethod
    def _resolve_image(img) -> str:
        """把各种图片输入格式统一解析为 API 可接受的 URL/data URI。"""
        import base64 as _b64
        from pathlib import Path as _Path

        if isinstance(img, str):
            # 文件路径
            p = _Path(img)
            if p.exists():
                data = p.read_bytes()
                ext = p.suffix.lower().lstrip(".")
                mime = {"jpg": "jpeg", "jpeg": "jpeg", "png": "png",
                        "gif": "gif", "webp": "webp", "bmp": "bmp"}.get(ext, "png")
                b64 = _b64.b64encode(data).decode("ascii")
                return f"data:image/{mime};base64,{b64}"
            # 可能本身就是 data URI 或 URL
            if img.startswith("data:") or img.startswith("http"):
                return img
            return ""

        if isinstance(img, (tuple, list)) and len(img) == 2:
            kind, payload = img
            if kind == "base64":
                if isinstance(payload, bytes):
                    b64 = _b64.b64encode(payload).decode("ascii")
                else:
                    b64 = str(payload)
                return f"data:image/png;base64,{b64}"
            if kind == "data":
                return str(payload)
            if kind == "url":
                return str(payload)
        return ""


@dataclass
class LLMResponse:
    text: str
    raw: Any = None
    backend: str = ""
    usage: dict = field(default_factory=dict)
    elapsed: float = 0.0

    def __str__(self) -> str:
        return self.text


@dataclass
class BackendConfig:
    name: str
    base_url: str
    api_key: str = ""
    model: str = ""
    temperature: float = 0.7
    top_p: float = 0.9
    repetition_penalty: float = 1.2
    max_tokens: int = 4096
    timeout: int = 120
    use_options: bool = False          # ollama 把参数放 options
    force_stream: bool = False         # 强制流式（madmodel 非流式会繁忙）
    busy_keywords: tuple = ("服务器繁忙", "busy", "rate limit", "overloaded", "暂时无法")


class BackendBusyError(RuntimeError):
    """后端繁忙异常，触发 fallback 到下一个后端。"""
    pass


# ─────────────────────────── 单后端客户端 ────────────────────────────

class LLMClient:
    """单后端 LLM 客户端。"""

    def __init__(self, backend: BackendConfig):
        self.backend = backend
        self.session = requests.Session()
        if backend.api_key:
            self.session.headers.update({"Authorization": f"Bearer {backend.api_key}"})
        self.session.headers.update({"Content-Type": "application/json"})

    def chat(
        self,
        messages: list[Message],
        *,
        stream: bool = False,
        temperature: float | None = None,
        max_tokens: int | None = None,
        retries: int = 2,
    ) -> LLMResponse | Iterator[str]:
        payload = self._build_payload(messages, stream, temperature, max_tokens)
        url = f"{self.backend.base_url.rstrip('/')}/chat/completions"

        # force_stream 后端直接走流式收集
        if self.backend.force_stream and not stream:
            return self._stream_collect(url, payload, messages, temperature, max_tokens)

        if stream:
            return self._stream(url, payload)

        backoff = 1.0
        last_err = None
        for attempt in range(retries):
            try:
                t0 = time.time()
                r = self.session.post(url, json=payload, timeout=self.backend.timeout)
                r.raise_for_status()
                data = r.json()
                if not data.get("choices"):
                    msg = str(data.get("message", data.get("errorMessage", "")))
                    if self._is_busy(msg):
                        raise BackendBusyError(f"{self.backend.name}: {msg}")
                    # 非繁忙但无 choices，尝试流式回退
                    logger.info(f"[{self.backend.name}] 非流式无 choices，回退流式...")
                    return self._stream_collect(url, dict(payload, stream=True), messages, temperature, max_tokens, t0)
                text = data["choices"][0]["message"]["content"]
                return LLMResponse(
                    text=text, raw=data, backend=self.backend.name,
                    usage=data.get("usage", {}), elapsed=time.time() - t0,
                )
            except BackendBusyError:
                raise
            except Exception as e:
                last_err = e
                logger.warning(f"[{self.backend.name}] attempt {attempt+1}/{retries} failed: {e}")
                time.sleep(backoff)
                backoff *= 2
        raise RuntimeError(f"LLM 请求失败 ({retries} 次): {last_err}")

    def _is_busy(self, msg: str) -> bool:
        msg_lower = msg.lower()
        return any(kw.lower() in msg_lower for kw in self.backend.busy_keywords)

    def _build_payload(self, messages, stream, temperature, max_tokens) -> dict:
        msgs = [m.to_dict() for m in messages]
        temp = temperature if temperature is not None else self.backend.temperature
        max_tok = max_tokens or self.backend.max_tokens
        payload: dict[str, Any] = {
            "model": self.backend.model,
            "messages": msgs,
            "temperature": temp,
            "stream": stream,
        }
        if self.backend.use_options:
            payload["options"] = {
                "temperature": temp, "top_p": self.backend.top_p,
                "repeat_penalty": self.backend.repetition_penalty, "num_predict": max_tok,
            }
        else:
            payload["top_p"] = self.backend.top_p
            payload["repetition_penalty"] = self.backend.repetition_penalty
            payload["max_tokens"] = max_tok
        return payload

    def _stream(self, url, payload) -> Iterator[str]:
        with self.session.post(url, json=payload, stream=True, timeout=self.backend.timeout) as r:
            r.raise_for_status()
            for line in r.iter_lines():
                if not line:
                    continue
                line = line.decode("utf-8")
                if line.startswith("data: "):
                    line = line[6:]
                if line.strip() == "[DONE]":
                    break
                try:
                    chunk = json.loads(line)
                    if "errorMessage" in chunk:
                        msg = chunk["errorMessage"]
                        if self._is_busy(msg):
                            raise BackendBusyError(f"{self.backend.name}: {msg}")
                        raise RuntimeError(f"API 流式错误: {msg}")
                    delta = chunk.get("choices", [{}])[0].get("delta", {})
                    if delta.get("content"):
                        yield delta["content"]
                except json.JSONDecodeError:
                    continue

    def _stream_collect(self, url, payload, messages, temperature, max_tokens, t0=None) -> LLMResponse:
        """流式收集成完整文本。"""
        if t0 is None:
            t0 = time.time()
        payload = dict(payload, stream=True)
        parts: list[str] = []
        for chunk in self._stream(url, payload):
            parts.append(chunk)
        text = "".join(parts)
        if not text:
            raise RuntimeError(f"{self.backend.name} 流式收集为空")
        return LLMResponse(text=text, backend=self.backend.name, elapsed=time.time() - t0)


# ─────────────────────────── Fallback 链客户端 ────────────────────────────

class FallbackClient:
    """多后端 fallback 客户端。

    按顺序尝试每个后端：
      - BackendBusyError / 超时 / 异常 → 切下一个
      - 上次成功的后端优先
    """

    def __init__(self, backends: list[BackendConfig]):
        if not backends:
            raise ValueError("至少需要一个后端")
        self.clients: list[LLMClient] = [LLMClient(b) for b in backends]
        self._healthy: int = 0

    def chat(self, messages, *, stream=False, temperature=None, max_tokens=None, retries=2) -> LLMResponse | Iterator[str]:
        order = self._order()
        errors: list[str] = []
        for client in order:
            name = client.backend.name
            try:
                resp = client.chat(messages, stream=stream, temperature=temperature,
                                   max_tokens=max_tokens, retries=retries)
                self._healthy = self.clients.index(client)
                logger.debug(f"[Fallback] 命中 {name}")
                return resp
            except BackendBusyError as e:
                errors.append(f"{name}: busy ({e})")
                logger.info(f"[Fallback] {name} 繁忙，切下一个后端")
            except Exception as e:
                errors.append(f"{name}: {e}")
                logger.warning(f"[Fallback] {name} 失败，切下一个后端: {e}")
        raise RuntimeError(f"所有后端均失败:\n" + "\n".join(errors))

    def _order(self) -> list[LLMClient]:
        """优先从上次成功的后端开始。"""
        return self.clients[self._healthy:] + self.clients[:self._healthy]


# ─────────────────────────── 工厂 ────────────────────────────

_BACKEND_TEMPLATES = {
    "tsinghua_madmodel_671b": dict(
        base_url="https://madmodel.cs.tsinghua.edu.cn/v1",
        api_key="", model="DeepSeek-R1-671B",
        temperature=0.6, top_p=0.9, repetition_penalty=1.2,
        max_tokens=8192, timeout=300,
        force_stream=True,   # 671B 非流式经常繁忙
    ),
    "tsinghua_madmodel_32b": dict(
        base_url="https://madmodel.cs.tsinghua.edu.cn/v1",
        api_key="", model="DeepSeek-R1-Distill-32B",
        temperature=0.6, top_p=0.9, repetition_penalty=1.2,
        max_tokens=8192, timeout=300,
        force_stream=True,
    ),
    "ollama_local": dict(
        base_url="http://127.0.0.1:11435/v1",
        api_key="ollama", model="qwen3-uncensored:14b",
        temperature=0.9, top_p=0.9, repetition_penalty=1.2,
        max_tokens=4096, timeout=180,
        use_options=True,
    ),
    "openai_compat": dict(
        base_url="", api_key="", model="",
        temperature=0.7, top_p=0.9, repetition_penalty=1.1,
        max_tokens=4096, timeout=120,
    ),
}


def make_backend(name: str, **overrides) -> BackendConfig:
    """从模板创建后端配置。"""
    if name not in _BACKEND_TEMPLATES:
        raise ValueError(f"未知后端: {name}，可选: {list(_BACKEND_TEMPLATES)}")
    cfg = dict(_BACKEND_TEMPLATES[name])
    cfg["name"] = name
    cfg.update(overrides)
    return BackendConfig(**cfg)


def make_client(name: str, **overrides) -> LLMClient:
    """快捷创建单后端客户端。"""
    return LLMClient(make_backend(name, **overrides))


def make_fallback_client(names: list[str], **overrides) -> FallbackClient:
    """快捷创建 fallback 链客户端。

    例：make_fallback_client(["tsinghua_madmodel_671b", "tsinghua_madmodel_32b", "ollama_local"])
    """
    backends = [make_backend(n, **overrides) for n in names]
    return FallbackClient(backends)


def make_default_client(api_key: str = "") -> FallbackClient:
    """创建默认 fallback 链：671B → 32B → ollama。"""
    return FallbackClient([
        make_backend("tsinghua_madmodel_671b", api_key=api_key),
        make_backend("tsinghua_madmodel_32b", api_key=api_key),
        make_backend("ollama_local"),
    ])
