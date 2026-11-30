import argparse
import html
import json
import os
import re
import sys
from urllib.parse import urljoin

from curl_cffi import requests
from bs4 import BeautifulSoup

STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json")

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

CHAPTER_HREF_RE = re.compile(r"/read/\d+/p(\d+)\.html")


def send_telegram(bot_token: str, chat_id: str, text: str) -> None:
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    resp = requests.post(
        url,
        json={
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        },
        timeout=15,
    )
    resp.raise_for_status()


def parse_ixdzs8(page_html: str, base_url: str):
    soup = BeautifulSoup(page_html, "html.parser")

    # Lấy tên truyện gốc nếu cần tự động điền tên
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

    # Cách 2 (Fallback 1): Khối "最新章节目录" (chương mới nhất nằm ở phần tử đầu tiên)
    latest_el = soup.select_one("ul.u-chapter.cfirst li a[href*='/read/']")
    if latest_el and latest_el.get("href"):
        latest_title = latest_el.get_text(strip=True)
        latest_link = urljoin(base_url, latest_el["href"])
        if latest_title:
            return book_name, latest_title, latest_link

    # Cách 3 (Fallback 2): Quét tất cả link /read/<id>/p<num>.html và lấy số chương lớn nhất
    best_num = -1
    best_a = None
    for a_tag in soup.find_all("a", href=CHAPTER_HREF_RE):
        match = CHAPTER_HREF_RE.search(a_tag["href"])
        if match:
            chap_num = int(match.group(1))
            if chap_num > best_num:
                best_num = chap_num
                best_a = a_tag

    if best_a is not None:
        latest_title = best_a.get_text(strip=True)
        latest_link = urljoin(base_url, best_a["href"])
        return book_name, latest_title, latest_link

    return book_name, None, None


def parse_with_selector(page_html: str, base_url: str, selector: str):
    soup = BeautifulSoup(page_html, "html.parser")
    el = soup.select_one(selector)
    if not el:
        return None, None, None
    latest_title = el.get_text(strip=True)
    href = el.get("href")
    latest_link = urljoin(base_url, href) if href else base_url
    return None, latest_title, latest_link


def check_novels(dry_run: bool = False) -> None:
    bot_token = os.environ.get("BOT_TOKEN", "").strip()
    chat_id = os.environ.get("CHAT_ID", "").strip()

    if not dry_run and (not bot_token or not chat_id):
        print(
            "Thiếu biến môi trường BOT_TOKEN hoặc CHAT_ID. "
            "Hãy thiết lập trước khi chạy hoặc dùng --dry-run để test cào dữ liệu.",
            file=sys.stderr,
        )
        sys.exit(1)

    with open(STATE_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)

    updated = False
    for novel in data.get("novels", []):
        try:
            resp = requests.get(
                novel["url"],
                headers=HEADERS,
                impersonate="chrome",
                timeout=20,
            )
            resp.raise_for_status()
            resp.encoding = "utf-8"

            if novel.get("selector"):
                book_name, latest_title, latest_link = parse_with_selector(
                    resp.text, novel["url"], novel["selector"]
                )
            else:
                book_name, latest_title, latest_link = parse_ixdzs8(
                    resp.text, novel["url"]
                )

            if book_name and (
                not novel.get("name") or novel["name"].startswith("Truyện ixdzs8")
            ):
                novel["name"] = book_name
                updated = True

            if not latest_title:
                print(f"Không tìm thấy chương mới cho {novel['name']}")
                continue

            if latest_title != novel.get("last_chapter", ""):
                safe_name = html.escape(novel["name"])
                safe_title = html.escape(latest_title)
                safe_link = html.escape(latest_link or novel["url"], quote=True)
                msg = (
                    f"📖 <b>{safe_name}</b> có chương mới!\n"
                    f"👉 <a href='{safe_link}'>{safe_title}</a>"
                )
                if dry_run:
                    print(f"[DRY-RUN] Sẽ gửi thông báo:\n{msg}")
                else:
                    send_telegram(bot_token, chat_id, msg)
                    novel["last_chapter"] = latest_title
                    updated = True
                    print(f"Đã báo chương mới cho {novel['name']}: {latest_title}")
            else:
                print(f"Chưa có chương mới cho {novel['name']} ({latest_title})")

        except Exception as e:
            print(f"Lỗi khi kiểm tra {novel.get('name', novel.get('url'))}: {e}", file=sys.stderr)

    if updated and not dry_run:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")


def main() -> None:
    parser = argparse.ArgumentParser(description="Track novel chapter updates and notify via Telegram.")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Chỉ kiểm tra cào chương mới và in ra terminal, không gửi Telegram và không ghi state.json.",
    )
    args = parser.parse_args()
    check_novels(dry_run=args.dry_run)


if __name__ == "__main__":
    main()
