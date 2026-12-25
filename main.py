import hashlib
import html
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

WIKI_API = "https://minecraft.wiki/api.php"
WIKI_URL = (
    f"{WIKI_API}?action=query&prop=revisions"
    "&titles=Template:Navbox_capes&rvslots=main&rvprop=content"
    "&formatversion=2&format=json"
)
UA = {"User-Agent": "MinecraftCapeNotifier/1.0 (https://github.com/oddstab)"}
STATE_FILE = Path(__file__).with_name("state.json")


def wiki_json(params: dict) -> dict:
    query = urllib.parse.urlencode({**params, "format": "json", "formatversion": "2"})
    req = urllib.request.Request(f"{WIKI_API}?{query}", headers=UA)
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def cape_url(name: str) -> str:
    return "https://minecraft.wiki/w/" + urllib.parse.quote(name.replace(" ", "_"))


def trim_sentence(text: str, limit: int = 400) -> str:
    # 截到最後一個完整句子，並去掉 Wiki 參考資料（"標題" by 作者 – 來源）
    text = re.sub(r'\s*"[^"]*" by .*$', "", text)[:limit]
    end = text.rfind(".")
    return text[: end + 1] if end > 0 else text


def fetch_obtain_text(name: str) -> str:
    # 取得方式優先用 Wiki 的 Distribution／Obtaining 章節，沒有就退回條目首段
    try:
        sections = wiki_json({"action": "parse", "prop": "sections", "page": name})["parse"]["sections"]
        index = next(
            (s["index"] for s in sections if s["toclevel"] == 1 and s["line"] in ("Distribution", "Obtaining")),
            None,
        )
        if index:
            raw = wiki_json({"action": "parse", "prop": "text", "section": index, "page": name})["parse"]["text"]
            # 先移除引用註腳，再剝掉 HTML 標籤
            text = re.sub(r"<sup[^>]*>.*?</sup>", "", raw, flags=re.S)
            text = re.sub(r"<[^>]+>", "", text)
            text = html.unescape(text)
            text = re.split(r"Cite error", text)[0].replace("[edit | edit source]", " ").replace("↑", " ")
            text = re.sub(r"^\s*(Distribution|Obtaining)\s*", "", text)
            text = re.sub(r"\s+", " ", text).strip()
            if text:
                return trim_sentence(text)
        lead = wiki_json(
            {
                "action": "query",
                "prop": "extracts",
                "explaintext": "1",
                "exintro": "1",
                "exsentences": "2",
                "titles": name,
            }
        )["query"]["pages"][0].get("extract", "")
        return trim_sentence(re.sub(r"\s+", " ", lead).strip())
    except Exception as exc:  # ponytail: 單一披風查詢失敗不該讓整則通知消失
        print(f"取得 {name} 的取得方式失敗：{exc}")
        return ""


# 各 API 格式的預設 Base URL（預設走 OpenCode Go，它三種格式都支援）
LLM_DEFAULT_BASE = {
    "openai": "https://opencode.ai/inference/go/v1",
    "anthropic": "https://opencode.ai/inference/go/anthropic/v1",
    "google": "https://opencode.ai/inference/go/google/v1beta",
}


def build_llm_request(fmt: str, base: str, model: str, key: str, prompt: str, text: str) -> tuple[str, dict, dict]:
    # 回傳 (url, headers, body)；三種格式只差在路徑、驗證標頭與 JSON 結構
    base = base.rstrip("/")
    if fmt == "anthropic":
        body = {"model": model, "max_tokens": 1024, "system": prompt, "messages": [{"role": "user", "content": text}]}
        return f"{base}/messages", {"x-api-key": key, "anthropic-version": "2023-06-01"}, body
    if fmt == "google":
        body = {"systemInstruction": {"parts": [{"text": prompt}]}, "contents": [{"role": "user", "parts": [{"text": text}]}]}
        return f"{base}/models/{model}:generateContent", {"x-goog-api-key": key}, body
    body = {"model": model, "messages": [{"role": "system", "content": prompt}, {"role": "user", "content": text}]}
    return f"{base}/chat/completions", {"Authorization": f"Bearer {key}"}, body


def parse_llm_response(fmt: str, data: dict) -> str:
    if fmt == "anthropic":
        return "".join(b.get("text", "") for b in data["content"] if b.get("type") == "text").strip()
    if fmt == "google":
        return "".join(p.get("text", "") for p in data["candidates"][0]["content"]["parts"]).strip()
    return data["choices"][0]["message"]["content"].strip()


def translate(text: str, prompt: str = "") -> str:
    # 把取得方式翻成 LLM_TARGET_LANG（預設台灣繁體中文）；沒設定金鑰或失敗就回空字串，通知照發英文
    key = os.getenv("LLM_API_KEY", "").strip()
    if not key or not text:
        return ""
    fmt = os.getenv("LLM_API_FORMAT", "").strip().lower() or "openai"
    if fmt not in LLM_DEFAULT_BASE:
        print(f"不支援的 LLM_API_FORMAT：{fmt}（可用 openai / anthropic / google）")
        return ""
    lang = os.getenv("LLM_TARGET_LANG", "").strip() or "台灣繁體中文"
    prompt = (prompt or "把使用者提供的 Minecraft 披風取得方式翻成{lang}。專有名詞（活動、產品名）可保留英文。只輸出譯文。").format(lang=lang)
    url, auth, body = build_llm_request(
        fmt,
        os.getenv("LLM_BASE_URL", "").strip() or LLM_DEFAULT_BASE[fmt],
        os.getenv("LLM_MODEL", "").strip() or "deepseek-v4.1-flash",
        key,
        prompt,
        text,
    )
    headers = {**UA, **auth, "Content-Type": "application/json", "x-opencode-session": "mc-cape-notifier"}
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return parse_llm_response(fmt, json.loads(resp.read().decode("utf-8")))
    except urllib.error.HTTPError as exc:
        print(f"翻譯失敗 HTTP {exc.code}：{exc.read().decode('utf-8', 'replace')[:300]}")
    except Exception as exc:  # ponytail: 翻譯只是加分項，失敗不擋通知
        print(f"翻譯失敗：{exc}")
    return ""


# 訊息固定文字；預設繁中，其他語言整組丟給 LLM 翻一次，失敗退回英文。{n} 是數量佔位符
UI_ZH = {"title": "Minecraft 新披風上架！", "label": "取得方式", "more": "另有 {n} 款新披風", "updated": "披風清單已更新", "wiki": "查看 Wiki"}
UI_EN = {"title": "New Minecraft cape!", "label": "How to get", "more": "{n} more new capes", "updated": "Cape list updated", "wiki": "View on Wiki"}


def ui_strings() -> dict[str, str]:
    if os.getenv("LLM_TARGET_LANG", "").strip() in ("", "台灣繁體中文"):
        return UI_ZH
    raw = translate(
        json.dumps(UI_EN, ensure_ascii=False),
        "把這個 JSON 的值翻成{lang}，鍵名和 {{n}} 佔位符保持不變。只輸出 JSON，不要加 Markdown。",
    )
    try:
        ui = json.loads(re.sub(r"^```\w*|```$", "", raw.strip()).strip())
        if set(ui) == set(UI_EN) and "{n}" in ui["more"]:
            return ui
    except ValueError:
        pass
    print(f"介面文字翻譯失敗，改用英文：{raw[:200]}")
    return UI_EN


def extract_capes(content: str) -> list[str]:
    # 擷取 Wiki 導覽模板中的所有披風名稱
    return sorted(set(re.findall(r"\{\{PersonaLink\|([^|}]+)", content)))


def fetch_wiki_state() -> dict:
    req = urllib.request.Request(WIKI_URL, headers=UA)
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    content = data["query"]["pages"][0]["revisions"][0]["slots"]["main"]["content"]
    return {
        "hash": hashlib.sha256(content.encode("utf-8")).hexdigest(),
        "capes": extract_capes(content),
    }


def tg_api(token: str, method: str, params: dict | None = None) -> dict:
    url = f"https://api.telegram.org/bot{token}/{method}"
    data = urllib.parse.urlencode(params).encode("utf-8") if params else None
    req = urllib.request.Request(url, data=data)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except TimeoutError as exc:
        raise RuntimeError(
            "連線至 Telegram Bot API 逾時：請確認已先在 Telegram 對你的 Bot 按下 Start / 傳送任意訊息，且 Token 的 Bot ID 正確（未誤改數字）。"
        ) from exc


def resolve_chat_id(token: str, env_chat_id: str) -> str:
    if env_chat_id:
        return env_chat_id
    # ponytail: 若未設定 TG_CHAT_ID，從最近一次與機器人的對話自動抓取
    updates = tg_api(token, "getUpdates")
    for item in reversed(updates.get("result", [])):
        for key in ("message", "edited_message", "channel_post", "my_chat_member"):
            chat_id = item.get(key, {}).get("chat", {}).get("id")
            if chat_id:
                return str(chat_id)
    raise RuntimeError("找不到 Chat ID：請先在 Telegram 對你的機器人傳送任意訊息（例如 /start），或設定 TG_CHAT_ID。")


def send_telegram(token: str, chat_id: str, text: str, parse_mode: str = "") -> None:
    params = {"chat_id": chat_id, "text": text}
    if parse_mode:
        params["parse_mode"] = parse_mode
    res = tg_api(token, "sendMessage", params)
    if not res.get("ok"):
        raise RuntimeError(f"Telegram 發送失敗: {res}")


def format_test_message(total: int) -> str:
    return (
        "✅ 披風通知測試成功 / Cape notifier test succeeded\n"
        f"目前追蹤 {total} 款披風 / Tracking {total} capes\n"
        "https://minecraft.wiki/w/Cape"
    )


def format_change_message(
    added: list[str],
    obtain: dict[str, str] | None = None,
    obtain_zh: dict[str, str] | None = None,
    ui: dict[str, str] = UI_ZH,
) -> list[str]:
    # 一款披風一則訊息（Telegram HTML），每則各自帶 Wiki 預覽圖；英文原文收進可展開引用區塊
    obtain = obtain or {}
    obtain_zh = obtain_zh or {}
    esc = html.escape
    if not added:
        return [f'🚨 <b>{esc(ui["updated"])}</b>\n\n🔗 <a href="https://minecraft.wiki/w/Cape">{esc(ui["wiki"])}</a>']
    shown = added[:3]
    msgs = []
    for i, name in enumerate(shown, 1):
        count = f"（{i}/{len(added)}）" if len(added) > 1 else ""
        parts = [f"🧣 <b>{esc(ui['title'])}</b>{count}", f'✨ <b><a href="{esc(cape_url(name))}">{esc(name)}</a></b>']
        if obtain_zh.get(name):
            parts += [f"📦 <b>{esc(ui['label'])}</b>\n{esc(obtain_zh[name])}", f"<blockquote expandable>{esc(obtain[name])}</blockquote>"]
        elif obtain.get(name):
            parts.append(f"📦 <b>{esc(ui['label'])}</b>\n{esc(obtain[name])}")
        msgs.append("\n\n".join(parts))
    if len(added) > 3:
        msgs.append(esc(ui["more"].replace("{n}", str(len(added) - 3))) + "\n" + "\n".join(esc(n) for n in added[3:]))
    return msgs

def self_check() -> None:
    sample = "* {{PersonaLink|Pan Cape|Pan}}\n* {{PersonaLink|Copper Cape|Copper}}"
    assert extract_capes(sample) == ["Copper Cape", "Pan Cape"]
    msg = format_change_message(["Snow Golem Cape"], {"Snow Golem Cape": "Promotion code."})[0]
    assert "Snow Golem Cape" in msg and "Promotion code." in msg
    assert "https://minecraft.wiki/w/Snow_Golem_Cape" in msg
    assert "披風清單已更新" in format_change_message([])[0]
    zh = format_change_message(["Pan Cape"], {"Pan Cape": "A & B."}, {"Pan Cape": "兌換碼。"})[0]
    assert "兌換碼。" in zh and "<blockquote expandable>A &amp; B.</blockquote>" in zh
    assert "兌換碼。\n\n<blockquote" in zh  # 中文與英文之間要空一行
    assert "<b>入手方法</b>" in format_change_message(["Pan Cape"], {"Pan Cape": "A."}, {"Pan Cape": "コード。"}, UI_EN | {"label": "入手方法"})[0]
    assert parse_llm_response("openai", {"choices": [{"message": {"content": " 甲 "}}]}) == "甲"
    assert parse_llm_response("anthropic", {"content": [{"type": "text", "text": "乙"}]}) == "乙"
    assert parse_llm_response("google", {"candidates": [{"content": {"parts": [{"text": "丙"}]}}]}) == "丙"
    url, auth, _ = build_llm_request("google", "https://x/v1beta/", "m", "k", "p", "t")
    assert url == "https://x/v1beta/models/m:generateContent" and auth == {"x-goog-api-key": "k"}
    many = format_change_message([f"{c} Cape" for c in "VWXYZ"])
    assert len(many) == 4 and "（2/5）" in many[1] and "Z Cape" in many[3]
    assert "2 more new capes" in format_change_message([f"{c} Cape" for c in "VWXYZ"], ui=UI_EN)[3]
    assert trim_sentence("One. Two. \"Ref\" by X – Minecr") == "One. Two."
    assert trim_sentence('One. "Ref" by X – Minecraft.net, May 1.') == "One."
    state = fetch_wiki_state()
    assert len(state["hash"]) == 64 and len(state["capes"]) >= 50
    assert len(fetch_obtain_text("Snow Golem Cape")) > 20
    print(f"Self-check OK: {len(state['capes'])} capes, hash={state['hash'][:12]}...")


def notify_capes(token: str, added: list[str]) -> None:
    chat_id = resolve_chat_id(token, os.getenv("TG_CHAT_ID", "").strip())
    obtain = {name: fetch_obtain_text(name) for name in added[:3]}
    zh_cache: dict[str, str] = {}  # 相同原文只翻一次
    for text in obtain.values():
        if text not in zh_cache:
            zh_cache[text] = translate(text)
    obtain_zh = {n: zh_cache[t] for n, t in obtain.items()}
    # 內文沒翻成功就整則用英文，避免中英混雜
    ui = ui_strings() if any(obtain_zh.values()) else UI_EN
    for msg in format_change_message(added, obtain, obtain_zh, ui):
        send_telegram(token, chat_id, msg, "HTML")


def main() -> None:
    if "--check" in sys.argv:
        self_check()
        return

    token = os.getenv("TG_BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("未設定 TG_BOT_TOKEN 環境變數")

    # 示範：把指定披風當成新披風發一則完整通知（含翻譯），用來測試 LLM 與 Telegram
    demo = os.getenv("DEMO_CAPE", "").strip()
    if demo:
        notify_capes(token, [c.strip() for c in demo.split(",") if c.strip()])
        print(f"已發送示範通知：{demo}")
        return

    force_test = "--test" in sys.argv or os.getenv("FORCE_TEST", "").lower() == "true"
    cur = fetch_wiki_state()
    prev = json.loads(STATE_FILE.read_text(encoding="utf-8")) if STATE_FILE.exists() else None

    if force_test:
        chat_id = resolve_chat_id(token, os.getenv("TG_CHAT_ID", "").strip())
        send_telegram(token, chat_id, format_test_message(len(cur["capes"])))
        print(f"已發送測試通知至 chat_id={chat_id}")

    if prev and prev.get("hash") != cur["hash"]:
        added = [c for c in cur["capes"] if c not in set(prev.get("capes", []))]
        notify_capes(token, added)
        print("偵測到變更，已發送 Telegram 通知。")

    if not prev or prev.get("hash") != cur["hash"]:
        STATE_FILE.write_text(json.dumps(cur, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print("已更新 state.json。")
    else:
        print("披風列表無變更。")


if __name__ == "__main__":
    main()
