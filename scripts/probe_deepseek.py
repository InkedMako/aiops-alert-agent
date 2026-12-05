"""DeepSeek 官方 API 连通性自检：只做两件事，列模型 + 一次最小 chat 调用。

不打印任何密钥内容，只报告状态码与耗时，便于在配好 key 之前先判断网络与鉴权。

用法：
    setx DEEPSEEK_API_KEY sk-...        # 或者当前会话 $env:DEEPSEEK_API_KEY='sk-...'
    .venv\\Scripts\\python.exe scripts\\probe_deepseek.py
    .venv\\Scripts\\python.exe scripts\\probe_deepseek.py --model deepseek-chat --chat
"""

from __future__ import annotations

import argparse
import asyncio
import os
import time

import httpx

BASE = os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com/v1").rstrip("/")


async def _list_models(client: httpx.AsyncClient, key: str) -> None:
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    t0 = time.perf_counter()
    resp = await client.get(f"{BASE}/models", headers=headers)
    dt = (time.perf_counter() - t0) * 1000
    print(f"GET {BASE}/models -> {resp.status_code} ({dt:.0f}ms)")
    if resp.status_code == 200:
        data = resp.json()
        ids = [m.get("id") for m in data.get("data", [])]
        print("available models:", ids)
    else:
        print("body:", resp.text[:300])


async def _chat(client: httpx.AsyncClient, key: str, model: str) -> None:
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": "你是简洁的助手，只输出 JSON。"},
            {"role": "user", "content": '输出 {"ok": true} 这个 JSON，不要其他内容。'},
        ],
        "temperature": 0,
        "response_format": {"type": "json_object"},
        "max_tokens": 64,
    }
    t0 = time.perf_counter()
    resp = await client.post(
        f"{BASE}/chat/completions",
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        json=payload,
    )
    dt = (time.perf_counter() - t0) * 1000
    print(f"POST {BASE}/chat/completions (model={model}) -> {resp.status_code} ({dt:.0f}ms)")
    if resp.status_code == 200:
        body = resp.json()
        msg = body["choices"][0]["message"]["content"]
        usage = body.get("usage", {})
        print("content:", msg[:200].replace("\n", " "))
        print("usage:", usage)
    else:
        print("body:", resp.text[:400])


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default=os.environ.get("LLM_MODEL", "deepseek-chat"))
    ap.add_argument("--chat", action="store_true", help="额外发一次最小 chat 请求")
    args = ap.parse_args()

    key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not key:
        print("DEEPSEEK_API_KEY 未设置：只能验证网络连通性（预期 401）")
    async with httpx.AsyncClient(timeout=30) as client:
        try:
            await _list_models(client, key)
            if args.chat and key:
                await _chat(client, key, args.model)
        except httpx.HTTPError as exc:
            print("网络错误:", type(exc).__name__, str(exc)[:200])
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
