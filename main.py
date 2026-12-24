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


def translate_zh(text: str) -> str:
    # 用 OpenAI 相容的 Chat Completions API 翻成繁中；沒設定金鑰或失敗就回空字串，通知照發英文
    key = os.getenv("LLM_API_KEY", "").strip()
    if not key or not text:
        return ""
    base = os.getenv("LLM_BASE_URL", "").strip() or "https://opencode.ai/inference/go/v1"
    body = {
        "model": os.getenv("LLM_MODEL", "").strip() or "deepseek-v4.1-flash",
        "messages": [
            {
                "role": "system",
                "content": "把使用者提供的 Minecraft 披風取得方式翻成台灣繁體中文。專有名詞（活動、產品名）可保留英文。只輸出譯文。",
            },
            {"role": "user", "content": text},
        ],
    }
    req = urllib.request.Request(
        base.rstrip("/") + "/chat/completions",
        data=json.dumps(body).encode("utf-8"),
        headers={
            **UA,
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "x-opencode-session": "mc-cape-notifier",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return data["choices"][0]["message"]["content"].strip()
    except urllib.error.HTTPError as exc:
        print(f"翻譯失敗 HTTP {exc.code}：{exc.read().decode('utf-8', 'replace')[:300]}")
    except Exception as exc:  # ponytail: 翻譯只是加分項，失敗不擋通知
        print(f"翻譯失敗：{exc}")
    return ""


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


NUMS = ["1️⃣", "2️⃣", "3️⃣"]


def format_change_message(
    added: list[str],
    obtain: dict[str, str] | None = None,
    obtain_zh: dict[str, str] | None = None,
    layout: str = "AB",
) -> list[str]:
    # 回傳要發送的訊息清單（Telegram HTML）。layout 是試排版用：A 合併同取得方式、B 分隔線編號、
    # AB 兩者合併、C 一款一則、D 只留中文
    obtain = obtain or {}
    obtain_zh = obtain_zh or {}
    esc = html.escape
    if not added:
        return ['🚨 <b>披風清單已更新</b>\n\n🔗 <a href="https://minecraft.wiki/w/Cape">查看 Wiki</a>']
    shown = added[:3]
    more = f"\n\n另有 {len(added) - 3} 款新披風" if len(added) > 3 else ""
    head = f"🧣 <b>Minecraft 新披風上架！</b>（{len(added)} 款）" if len(added) > 1 else "🧣 <b>Minecraft 新披風上架！</b>"

    def title(name: str, prefix: str = "✨") -> str:
        return f'{prefix} <b><a href="{esc(cape_url(name))}">{esc(name)}</a></b>'

    def desc(name: str, english: bool = True) -> str:
        if obtain_zh.get(name):
            text = f"📦 <b>取得方式</b>\n{esc(obtain_zh[name])}"
            return text + (f"\n<blockquote expandable>{esc(obtain[name])}</blockquote>" if english else "")
        if obtain.get(name):
            return f"📦 <b>How to get</b>\n{esc(obtain[name])}"
        return ""

    # 取得方式（英文原文）相同的披風分成同一組
    groups: dict[str, list[str]] = {}
    for name in shown:
        groups.setdefault(obtain.get(name) or name, []).append(name)

    if layout == "C":
        return [f"{head}\n\n{title(n)}\n\n{desc(n)}" for n in shown] + ([more.strip()] if more else [])
    if layout == "D":
        return [head + "".join(f"\n\n{title(n)}\n{desc(n, english=False)}" for n in shown) + more]
    if layout == "A":
        blocks = ["\n".join(title(n) for n in names) + "\n\n" + desc(names[0]) for names in groups.values()]
        return [head + "\n\n" + "\n\n".join(blocks) + more]
    sep = "━━━━━━━━━━"
    if layout == "B":
        body = "".join(f"\n{sep}\n{title(n, NUMS[i])}\n{desc(n)}" for i, n in enumerate(shown))
        return [head + "\n" + body + more]
    # AB：同取得方式合併，組與組之間用分隔線，披風連續編號
    body, i = "", 0
    for names in groups.values():
        body += f"\n{sep}\n" + "\n".join(title(n, NUMS[i + k]) for k, n in enumerate(names)) + "\n\n" + desc(names[0])
        i += len(names)
    return [head + "\n" + body + more]

def self_check() -> None:
    sample = "* {{PersonaLink|Pan Cape|Pan}}\n* {{PersonaLink|Copper Cape|Copper}}"
    assert extract_capes(sample) == ["Copper Cape", "Pan Cape"]
    msg = format_change_message(["Snow Golem Cape"], {"Snow Golem Cape": "Promotion code."})[0]
    assert "Snow Golem Cape" in msg and "Promotion code." in msg
    assert "https://minecraft.wiki/w/Snow_Golem_Cape" in msg
    assert "披風清單已更新" in format_change_message([])[0]
    zh = format_change_message(["Pan Cape"], {"Pan Cape": "A & B."}, {"Pan Cape": "兌換碼。"})[0]
    assert "兌換碼。" in zh and "<blockquote expandable>A &amp; B.</blockquote>" in zh
    three = ["X Cape", "Y Cape", "Z Cape"]
    same = {n: "Event." for n in three[:2]} | {"Z Cape": "Code."}
    for lay in ("A", "AB"):
        assert format_change_message(three, same, layout=lay)[0].count("Event.") == 1
    assert format_change_message(three, same, layout="B")[0].count("Event.") == 2
    assert len(format_change_message(three, same, layout="C")) == 3
    assert "blockquote" not in format_change_message(three, same, {"X Cape": "活動。"}, "D")[0]
    assert trim_sentence("One. Two. \"Ref\" by X – Minecr") == "One. Two."
    assert trim_sentence('One. "Ref" by X – Minecraft.net, May 1.') == "One."
    state = fetch_wiki_state()
    assert len(state["hash"]) == 64 and len(state["capes"]) >= 50
    assert len(fetch_obtain_text("Snow Golem Cape")) > 20
    print(f"Self-check OK: {len(state['capes'])} capes, hash={state['hash'][:12]}...")


def notify_capes(token: str, added: list[str], layouts: list[str] | None = None) -> None:
    chat_id = resolve_chat_id(token, os.getenv("TG_CHAT_ID", "").strip())
    obtain = {name: fetch_obtain_text(name) for name in added[:3]}
    zh_cache: dict[str, str] = {}  # 相同原文只翻一次
    for text in obtain.values():
        if text not in zh_cache:
            zh_cache[text] = translate_zh(text)
    obtain_zh = {n: zh_cache[t] for n, t in obtain.items()}
    for layout in layouts or ["AB"]:
        if layouts:
            send_telegram(token, chat_id, f"👇 排版 {layout}")
        for msg in format_change_message(added, obtain, obtain_zh, layout):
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
        layouts = [x.strip().upper() for x in os.getenv("DEMO_LAYOUTS", "").split(",") if x.strip()]
        notify_capes(token, [c.strip() for c in demo.split(",") if c.strip()], layouts or None)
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
