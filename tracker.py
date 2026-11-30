import argparse
import html
import json
import os
import re
import sys
import time
from urllib.parse import urljoin

from curl_cffi import requests
from bs4 import BeautifulSoup

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(BASE_DIR, "state.json")
TRANSLATIONS_DIR = os.path.join(BASE_DIR, "translations")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Referer": "https://ixdzs8.com/",
}

CHAPTER_HREF_RE = re.compile(r"/read/(\d+)/p(\d+)\.html")
NOVEL_ID_RE = re.compile(r"/read/(\d+)/?")

# Model Gemini dùng để dịch. Có thể ghi đè bằng biến môi trường GEMINI_MODEL
# (nhiều model, cách nhau bởi dấu phẩy). Model sau là dự phòng khi model trước
# hết quota (429) / không tồn tại (404) / quá tải (5xx).
DEFAULT_GEMINI_MODELS = ["gemini-3.8-flash", "gemini-3.5-flash-lite"]

TELEGRAM_LIMIT = 4000  # Telegram giới hạn 4096 ký tự / tin nhắn, chừa dư một chút


# ----------------------------------------------------------------------------
# Tiện ích chung
# ----------------------------------------------------------------------------
def load_dotenv(path: str = os.path.join(BASE_DIR, ".env")) -> None:
    """Đọc file .env (KEY=VALUE) khi chạy local. Không ghi đè biến môi trường đã có sẵn."""
    if not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value


def env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def fetch_html(url: str, referer: str = "https://ixdzs8.com/") -> str:
    headers = dict(HEADERS, Referer=referer)
    resp = requests.get(url, headers=headers, impersonate="chrome", timeout=30)
    resp.raise_for_status()
    resp.encoding = "utf-8"
    return resp.text


# ----------------------------------------------------------------------------
# Telegram
# ----------------------------------------------------------------------------
def send_telegram(bot_token: str, chat_id: str, text: str, parse_mode: str | None = "HTML") -> None:
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    payload = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
    if parse_mode:
        payload["parse_mode"] = parse_mode

    for attempt in range(3):
        resp = requests.post(url, json=payload, timeout=30)
        if resp.status_code == 429:  # Telegram bắt chờ khi gửi quá nhanh
            retry_after = resp.json().get("parameters", {}).get("retry_after", 5)
            time.sleep(int(retry_after) + 1)
            continue
        if resp.status_code >= 400:
            raise RuntimeError(f"Telegram lỗi {resp.status_code}: {resp.text[:300]}")
        return
    raise RuntimeError("Telegram từ chối liên tục (429), bỏ qua tin nhắn này.")


def split_message(text: str, limit: int = TELEGRAM_LIMIT) -> list[str]:
    """Chia văn bản dài thành nhiều phần <= limit ký tự, ưu tiên cắt theo đoạn văn."""
    chunks: list[str] = []
    current = ""
    for para in text.split("\n"):
        # Đoạn văn đơn lẻ quá dài thì cắt cứng
        while len(para) > limit:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(para[:limit])
            para = para[limit:]
        candidate = f"{current}\n{para}" if current else para
        if len(candidate) > limit:
            chunks.append(current)
            current = para
        else:
            current = candidate
    if current.strip():
        chunks.append(current)
    return [c for c in chunks if c.strip()]


def send_long_text(bot_token: str, chat_id: str, text: str) -> None:
    parts = split_message(text)
    total = len(parts)
    for i, part in enumerate(parts, 1):
        suffix = f"\n\n({i}/{total})" if total > 1 else ""
        send_telegram(bot_token, chat_id, part + suffix, parse_mode=None)
        time.sleep(1)


# ----------------------------------------------------------------------------
# Cào dữ liệu ixdzs8
# ----------------------------------------------------------------------------
def parse_ixdzs8(page_html: str, base_url: str):
    """Trả về (tên truyện, tiêu đề chương mới nhất, link chương mới nhất)."""
    soup = BeautifulSoup(page_html, "html.parser")

    title_meta = soup.find("meta", property="og:novel:book_name") or soup.find(
        "meta", property="og:title"
    )
    book_name = (
        title_meta["content"].strip()
        if title_meta and title_meta.get("content")
        else None
    )

    # Cách 1: Đọc thẻ meta SEO chuẩn của ixdzs8 (ổn định nhất)
    chap_meta = soup.find("meta", property="og:novel:latest_chapter_name")
    url_meta = soup.find("meta", property="og:novel:latest_chapter_url")
    if chap_meta and chap_meta.get("content"):
        latest_title = chap_meta["content"].strip()
        latest_link = (
            urljoin(base_url, url_meta["content"].strip())
            if (url_meta and url_meta.get("content"))
            else base_url
        )
        return book_name, latest_title, latest_link

    # Cách 2: Khối "最新章节目录" (chương mới nhất nằm ở phần tử đầu tiên)
    latest_el = soup.select_one("ul.u-chapter.cfirst li a[href*='/read/']")
    if latest_el and latest_el.get("href"):
        latest_title = latest_el.get_text(strip=True)
        if latest_title:
            return book_name, latest_title, urljoin(base_url, latest_el["href"])

    # Cách 3: Lấy link /read/<id>/p<num>.html có số lớn nhất
    best_num, best_a = -1, None
    for a_tag in soup.find_all("a", href=CHAPTER_HREF_RE):
        match = CHAPTER_HREF_RE.search(a_tag["href"])
        if match and int(match.group(2)) > best_num:
            best_num, best_a = int(match.group(2)), a_tag
    if best_a is not None:
        return book_name, best_a.get_text(strip=True), urljoin(base_url, best_a["href"])

    return book_name, None, None


def parse_with_selector(page_html: str, base_url: str, selector: str):
    soup = BeautifulSoup(page_html, "html.parser")
    el = soup.select_one(selector)
    if not el:
        return None, None, None
    href = el.get("href")
    return None, el.get_text(strip=True), urljoin(base_url, href) if href else base_url


def chapter_num_from_url(url: str | None) -> int | None:
    if not url:
        return None
    match = CHAPTER_HREF_RE.search(url)
    return int(match.group(2)) if match else None


def fetch_chapter(url: str, novel_url: str) -> tuple[str, str]:
    """Trả về (tiêu đề chương, nội dung chương dạng text, mỗi đoạn một dòng)."""
    soup = BeautifulSoup(fetch_html(url, referer=novel_url), "html.parser")
    article = soup.select_one("article.page-content")
    if not article:
        raise RuntimeError(f"Không tìm thấy nội dung chương tại {url}")

    title_el = article.find("h2") or soup.select_one("h1.page-d-name")
    title = title_el.get_text(strip=True) if title_el else ""

    container = article.find("section") or article
    paragraphs = [p.get_text(strip=True) for p in container.find_all("p")]
    paragraphs = [p for p in paragraphs if p]
    if not paragraphs:
        raise RuntimeError(f"Chương rỗng tại {url}")
    return title, "\n".join(paragraphs)


# ----------------------------------------------------------------------------
# Dịch bằng Gemini
# ----------------------------------------------------------------------------
def build_system_prompt(glossary: dict) -> str:
    prompt = (
        "Bạn là dịch giả chuyên nghiệp chuyên dịch tiểu thuyết mạng Trung Quốc sang tiếng Việt.\n"
        "Yêu cầu:\n"
        "- Dịch đầy đủ, trung thành, không tóm tắt, không bỏ sót đoạn nào.\n"
        "- Văn phong tiếng Việt tự nhiên, mượt mà, đúng ngữ cảnh truyện đô thị / thương chiến tài chính.\n"
        "- Tên người, địa danh Trung Quốc chuyển sang Hán Việt; tên người/tổ chức nước ngoài "
        "(Mỹ, Nhật, châu Âu...) dùng tên gốc phổ biến (ví dụ 高盛 → Goldman Sachs, 摩根 → Morgan, 索罗斯 → Soros).\n"
        "- Thuật ngữ tài chính dùng từ chuẩn tiếng Việt (做空 → bán khống, 杠杆 → đòn bẩy...).\n"
        "- Giữ nguyên cách chia đoạn: mỗi đoạn gốc là một đoạn dịch, cách nhau bằng một dòng trống.\n"
        "- Dòng đầu tiên là tiêu đề chương đã dịch (dạng 'Chương N: ...'), sau đó một dòng trống rồi đến nội dung.\n"
        "- Chỉ trả về bản dịch, không thêm ghi chú, giải thích hay markdown."
    )
    if glossary:
        terms = "\n".join(f"- {src} → {dst}" for src, dst in glossary.items())
        prompt += f"\n\nBảng thuật ngữ bắt buộc dùng thống nhất:\n{terms}"
    return prompt


def translate_chapter(title: str, content: str, glossary: dict) -> str:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("Thiếu GEMINI_API_KEY")

    models_env = os.environ.get("GEMINI_MODEL", "").strip()
    models = [m.strip() for m in models_env.split(",") if m.strip()] or DEFAULT_GEMINI_MODELS

    payload = {
        "systemInstruction": {"parts": [{"text": build_system_prompt(glossary)}]},
        "contents": [{"role": "user", "parts": [{"text": f"{title}\n\n{content}"}]}],
        "generationConfig": {"temperature": 0.4},
    }

    errors = []
    for model in models:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        for attempt in range(2):
            try:
                resp = requests.post(
                    url,
                    headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
                    json=payload,
                    timeout=300,
                )
            except Exception as e:  # lỗi mạng / timeout
                errors.append(f"{model}: {e}")
                time.sleep(5)
                continue

            if resp.status_code == 200:
                data = resp.json()
                candidates = data.get("candidates") or []
                parts = (candidates[0].get("content") or {}).get("parts", []) if candidates else []
                text = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
                if text:
                    print(f"  Đã dịch bằng {model}")
                    return text
                reason = candidates[0].get("finishReason") if candidates else data.get("promptFeedback")
                errors.append(f"{model}: không có nội dung trả về ({reason})")
                break

            errors.append(f"{model}: HTTP {resp.status_code} {resp.text[:200]}")
            if resp.status_code in (500, 502, 503, 504) and attempt == 0:
                time.sleep(10)
                continue
            break  # 404 / 429 / 400... → chuyển sang model dự phòng

    raise RuntimeError("Dịch thất bại:\n" + "\n".join(errors))


# ----------------------------------------------------------------------------
# Lưu bản dịch vào repo (tuỳ chọn)
# ----------------------------------------------------------------------------
def save_translation(novel: dict, num: int, url: str, original_title: str, translated: str) -> str:
    match = NOVEL_ID_RE.search(novel["url"])
    novel_id = match.group(1) if match else "novel"
    folder = os.path.join(TRANSLATIONS_DIR, novel_id)
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, f"{num:04d}.md")
    with open(path, "w", encoding="utf-8") as f:
        f.write(f"<!-- {original_title} | {url} -->\n\n")
        lines = translated.split("\n", 1)
        f.write(f"# {lines[0].strip()}\n")
        if len(lines) > 1:
            f.write(lines[1].rstrip() + "\n")
    return path


# ----------------------------------------------------------------------------
# Luồng chính
# ----------------------------------------------------------------------------
def process_novel(novel: dict, ctx: dict) -> bool:
    """Xử lý 1 truyện. Trả về True nếu state thay đổi. Ném lỗi để báo thất bại."""
    novel_html = fetch_html(novel["url"])
    if novel.get("selector"):
        book_name, latest_title, latest_link = parse_with_selector(novel_html, novel["url"], novel["selector"])
    else:
        book_name, latest_title, latest_link = parse_ixdzs8(novel_html, novel["url"])

    changed = False
    if book_name and (not novel.get("name") or novel["name"].startswith("Truyện ixdzs8")):
        novel["name"] = book_name
        changed = True

    if not latest_title:
        print(f"Không tìm thấy chương mới cho {novel['name']}")
        return changed

    latest_num = chapter_num_from_url(latest_link)
    last_num = novel.get("last_chapter_num")

    # Lần đầu chạy bản có dịch: chỉ xử lý chương mới nhất, không dịch lại toàn bộ truyện
    if last_num is None and latest_num is not None:
        last_num = latest_num if latest_title == novel.get("last_chapter") else latest_num - 1
        if latest_title == novel.get("last_chapter"):
            novel["last_chapter_num"] = latest_num
            changed = True

    # Truyện không phải ixdzs8 (dùng selector) hoặc không xác định được số chương → chỉ báo tin
    if latest_num is None or novel.get("selector") or not ctx["translate"]:
        if latest_title == novel.get("last_chapter"):
            print(f"Chưa có chương mới cho {novel['name']} ({latest_title})")
            return changed
        msg = (
            f"📖 <b>{html.escape(novel['name'])}</b> có chương mới!\n"
            f"👉 <a href='{html.escape(latest_link or novel['url'], quote=True)}'>{html.escape(latest_title)}</a>"
        )
        if ctx["dry_run"]:
            print(f"[DRY-RUN] Sẽ gửi thông báo:\n{msg}")
            return changed
        send_telegram(ctx["bot_token"], ctx["chat_id"], msg)
        novel["last_chapter"] = latest_title
        if latest_num is not None:
            novel["last_chapter_num"] = latest_num
        print(f"Đã báo chương mới cho {novel['name']}: {latest_title}")
        return True

    if latest_num <= last_num:
        print(f"Chưa có chương mới cho {novel['name']} ({latest_title})")
        return changed

    pending = list(range(last_num + 1, latest_num + 1))
    if len(pending) > ctx["max_chapters"]:
        print(f"Có {len(pending)} chương mới, lần này chỉ xử lý {ctx['max_chapters']} chương (phần còn lại để lần chạy sau).")
        pending = pending[: ctx["max_chapters"]]

    match = NOVEL_ID_RE.search(novel["url"])
    for num in pending:
        chap_url = urljoin(novel["url"], f"/read/{match.group(1)}/p{num}.html")
        print(f"→ Đang xử lý {chap_url}")
        orig_title, content = fetch_chapter(chap_url, novel["url"])

        if ctx["dry_run"]:
            print(f"[DRY-RUN] Sẽ dịch: {orig_title} ({len(content)} ký tự)")
            continue

        translated = translate_chapter(orig_title, content, novel.get("glossary", {}))
        header = (
            f"📖 <b>{html.escape(novel['name'])}</b>\n"
            f"🆕 <a href='{html.escape(chap_url, quote=True)}'>{html.escape(orig_title)}</a>"
        )
        send_telegram(ctx["bot_token"], ctx["chat_id"], header)
        send_long_text(ctx["bot_token"], ctx["chat_id"], translated)

        if ctx["save"]:
            path = save_translation(novel, num, chap_url, orig_title, translated)
            print(f"  Đã lưu {os.path.relpath(path, BASE_DIR)}")

        # Cập nhật state sau MỖI chương thành công để lần sau không gửi trùng
        novel["last_chapter_num"] = num
        novel["last_chapter"] = orig_title
        changed = True
        print(f"  Đã gửi bản dịch: {orig_title}")

    return changed


def run(dry_run: bool = False) -> int:
    load_dotenv()
    bot_token = os.environ.get("BOT_TOKEN", "").strip()
    chat_id = os.environ.get("CHAT_ID", "").strip()

    if not dry_run and (not bot_token or not chat_id):
        print(
            "Thiếu biến môi trường BOT_TOKEN hoặc CHAT_ID. "
            "Hãy thiết lập trước khi chạy hoặc dùng --dry-run để test cào dữ liệu.",
            file=sys.stderr,
        )
        return 1

    translate = bool(os.environ.get("GEMINI_API_KEY", "").strip()) or dry_run
    if not translate:
        print("Không có GEMINI_API_KEY → chỉ gửi thông báo chương mới, không dịch.")

    ctx = {
        "dry_run": dry_run,
        "bot_token": bot_token,
        "chat_id": chat_id,
        "translate": translate,
        "save": env_flag("SAVE_TRANSLATIONS"),
        "max_chapters": int(os.environ.get("MAX_CHAPTERS_PER_RUN", "3")),
    }

    with open(STATE_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)

    updated, failed = False, False
    for novel in data.get("novels", []):
        try:
            if process_novel(novel, ctx):
                updated = True
        except Exception as e:
            failed = True
            print(f"Lỗi khi xử lý {novel.get('name', novel.get('url'))}: {e}", file=sys.stderr)
        finally:
            # Lưu ngay cả khi lỗi giữa chừng, để giữ các chương đã gửi thành công
            if updated and not dry_run:
                with open(STATE_FILE, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False, indent=2)
                    f.write("\n")

    return 1 if failed else 0


def test_chapter(url: str) -> int:
    """Dịch thử 1 chương và in ra terminal (không gửi Telegram, không ghi state)."""
    load_dotenv()
    with open(STATE_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)
    match = NOVEL_ID_RE.search(url)
    novel = next(
        (n for n in data.get("novels", []) if match and f"/read/{match.group(1)}/" in n["url"]),
        {"url": url, "glossary": {}},
    )
    title, content = fetch_chapter(url, novel["url"])
    print(f"Gốc: {title} ({len(content)} ký tự)\n")
    print(translate_chapter(title, content, novel.get("glossary", {})))
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Theo dõi, dịch chương mới và gửi qua Telegram.")
    parser.add_argument("--dry-run", action="store_true",
                        help="Chỉ kiểm tra chương mới, không dịch, không gửi Telegram, không ghi state.json.")
    parser.add_argument("--test-chapter", metavar="URL",
                        help="Dịch thử 1 chương (ví dụ https://ixdzs8.com/read/644938/p780.html) và in ra terminal.")
    args = parser.parse_args()

    if args.test_chapter:
        sys.exit(test_chapter(args.test_chapter))
    sys.exit(run(dry_run=args.dry_run))


if __name__ == "__main__":
    main()
