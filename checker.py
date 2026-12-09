# -*- coding: utf-8 -*-
"""
西宮市スポーツネット 空き状況チェッカー(ログイン不要・ゲスト検索版)

流れ:
  トップページ
    → 「ログインせずに空き状況を検索」
    → 「利用目的で検索」
    → PURPOSE_CATEGORY (例: 体育室)
    → PURPOSE_ITEM (例: クォーターテニス・ピックルボール)
    → 「選択した条件で次へ」
    → 検索結果一覧で TARGET_FACILITIES にチェック
    → 「選択した施設で検索」
    → 空き状況カレンダー(複数施設が縦に並ぶ)を読み取り
    → WATCH_CONDITIONS に合う「○」があればLINE通知

必要なGitHub Secrets:
    LINE_CHANNEL_TOKEN … LINE Messaging APIのチャネルアクセストークン
    LINE_USER_ID        … 通知を送る先(自分)のLINEユーザーID

ログイン用の利用者番号・パスワードは不要(空き照会はゲストで可能なため)。
"""

import json
import os
import re
import sys
from datetime import date, datetime, time as dtime, timedelta, timezone

import jpholiday
import requests
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

from config import (
    PURPOSE_CATEGORY,
    PURPOSE_ITEM,
    TARGET_FACILITIES,
    WATCH_CONDITIONS,
    DAYS_AHEAD,
)

BASE_URL = "https://yoyaku-nishi.growone.net/sportsnet/Welcome.cgi"
SEEN_FILE = "seen_slots.json"

JST = timezone(timedelta(hours=9))
ACTIVE_START = dtime(5, 55)   # 通常の日は、この時刻以降にチェックを行う
ACTIVE_START_DAY10 = dtime(5, 15)   # 毎月10日(翌月分の公開日)
ACTIVE_START_DAY11 = dtime(4, 50)   # 毎月11日

# 今回の実行で、カレンダーの日付ヘッダとして読み取れた一番遠い日付
COVERED_UNTIL = None


def is_within_active_hours() -> bool:
    """日本時間で、その日の開始時刻〜24:00(夜だけ休む)かどうか"""
    now = datetime.now(JST)
    if now.day == 10:
        start = ACTIVE_START_DAY10
    elif now.day == 11:
        start = ACTIVE_START_DAY11
    else:
        start = ACTIVE_START
    return now.time() >= start


LINE_CHANNEL_TOKEN = os.environ.get("LINE_CHANNEL_TOKEN")
LINE_USER_ID = os.environ.get("LINE_USER_ID")
NTFY_TOPIC = os.environ.get("NTFY_TOPIC")


def slot_key(slot: dict) -> str:
    """空きコマを一意に表す文字列(施設+日付+時間帯)"""
    return f"{slot['facility']}|{slot['date']}|{slot['time_slot']}"


RENOTIFY_COOLDOWN_SEC = 24 * 60 * 60  # 一度通知した枠は、消えて再び空いても24時間は再通知しない


def load_seen_keys() -> dict:
    """通知済みの枠 {枠キー: 通知した時刻(epoch秒)} を読み込む(旧形式のリストは無視)"""
    try:
        with open(SEEN_FILE, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return {str(k): float(v) for k, v in data.items()}
    except Exception:
        pass
    return {}


def save_seen_keys(store: dict) -> None:
    """通知済みの枠と通知時刻を保存する"""
    try:
        with open(SEEN_FILE, "w", encoding="utf-8") as f:
            json.dump(dict(sorted(store.items())), f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[警告] {SEEN_FILE} の保存に失敗しました: {e}")


def send_line_message(text: str) -> bool:
    """LINE Messaging API で自分に通知を送る"""
    if not LINE_CHANNEL_TOKEN or not LINE_USER_ID:
        print("LINEの設定が未登録のため通知をスキップしました:\n", text)
        return False

    url = "https://api.line.me/v2/bot/message/push"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {LINE_CHANNEL_TOKEN}",
    }
    payload = {
        "to": LINE_USER_ID,
        "messages": [{"type": "text", "text": text}],
    }
    try:
        res = requests.post(url, headers=headers, json=payload, timeout=10)
    except Exception as e:
        print("LINE通知に失敗しました:", e)
        return False
    if res.status_code != 200:
        print("LINE通知に失敗しました:", res.status_code, res.text)
        return False
    return True


def send_ntfy_message(text: str) -> bool:
    """ntfy(予備の通知先)で送る。LINEが失敗したときに使う"""
    if not NTFY_TOPIC:
        return False
    try:
        res = requests.post(
            f"https://ntfy.sh/{NTFY_TOPIC}",
            data=text.encode("utf-8"),
            headers={"Priority": "high"},
            timeout=10,
        )
    except Exception as e:
        print("ntfy通知に失敗しました:", e)
        return False
    if res.status_code != 200:
        print("ntfy通知に失敗しました:", res.status_code)
        return False
    print("[情報] ntfyで通知しました")
    return True


def save_debug(page, label: str) -> None:
    """デバッグ用に、その時点の画面のHTMLとスクリーンショットを保存する"""
    try:
        os.makedirs("debug", exist_ok=True)
        with open(f"debug/{label}.html", "w", encoding="utf-8") as f:
            f.write(page.content())
        page.screenshot(path=f"debug/{label}.png", full_page=True)
    except Exception as e:
        print(f"[警告] デバッグ保存({label})に失敗しました: {e}")


def navigate_to_results(page):
    """トップページから検索結果一覧までクリックで進む"""
    page.goto(BASE_URL)
    page.get_by_text("ログインせずに空き状況を検索", exact=False).first.click()
    page.wait_for_load_state("networkidle")
    save_debug(page, "0a_after_guest_search")

    page.get_by_text("利用目的で検索", exact=False).first.click()
    page.wait_for_load_state("networkidle")
    save_debug(page, "0b_after_purpose_search")

    page.get_by_text(PURPOSE_CATEGORY, exact=True).first.click()
    page.wait_for_load_state("networkidle")
    save_debug(page, "0c_after_category")

    page.get_by_text(PURPOSE_ITEM, exact=True).first.click()
    page.wait_for_load_state("networkidle")
    save_debug(page, "0d_after_item")

    page.get_by_text("選択した条件で次へ", exact=False).first.click()
    page.wait_for_load_state("networkidle")
    save_debug(page, "0e_facility_list")


def _normalize(text: str) -> str:
    """改行・スペースの違いを無視して比較するための正規化"""
    return re.sub(r"\s+", "", text or "")


def select_facilities(page):
    """
    検索結果一覧で対象施設にチェックを入れて次へ進む。

    施設名と部屋名が画面上で2行に分かれて表示されており、
    改行やスペースの入り方がテキスト完全一致では拾いきれないため、
    「チェックボックスを囲むカードの中の文字列」を正規化して
    部分一致で判定する方式にしている。
    """
    remaining = {_normalize(label): label for label in TARGET_FACILITIES}
    checkboxes = page.locator('input[type="checkbox"]')
    count = checkboxes.count()

    checked_labels = []
    for i in range(count):
        cb = checkboxes.nth(i)
        try:
            container = cb.locator(
                "xpath=ancestor::*[self::li or self::tr or self::div][1]"
            ).first
            container_text = _normalize(container.inner_text())
        except Exception:
            continue

        for norm_label, original_label in list(remaining.items()):
            if norm_label in container_text:
                cb.check()
                checked_labels.append(original_label)
                del remaining[norm_label]
                break

    for missing in remaining.values():
        print(f"[警告] 施設「{missing}」のチェックボックスが見つかりませんでした。"
              f" config.py の表記がサイトの実際の文言と一致しているか確認してください。")

    if checked_labels:
        print(f"[情報] チェックを入れた施設: {', '.join(checked_labels)}")

    save_debug(page, "1_facilities_checked")

    try:
        func_src = page.evaluate(
            "typeof isSubmitDataSet !== 'undefined' ? isSubmitDataSet.toString() : '(isSubmitDataSet is not defined)'"
        )
        ignore_check_src = page.evaluate(
            "typeof isIgnoreCheck !== 'undefined' ? isIgnoreCheck.toString() : '(isIgnoreCheck is not defined)'"
        )
        checked_count = page.evaluate(
            "document.querySelectorAll('input[type=checkbox]:checked').length"
        )
        with open("debug/isSubmitDataSet.js", "w", encoding="utf-8") as f:
            f.write(
                f"// checked checkboxes: {checked_count}\n\n"
                f"{func_src}\n\n// --- isIgnoreCheck ---\n\n{ignore_check_src}"
            )
    except Exception as e:
        print(f"[警告] JS関数の取得に失敗しました: {e}")

    try:
        page.get_by_text("選択した施設で検索", exact=False).first.click()
        page.wait_for_timeout(1000)
    except Exception as e:
        print(f"[警告] 「選択した施設で検索」のクリックに失敗しました: {e}")

    save_debug(page, "2_after_search_click")

    still_same_page = False
    try:
        still_same_page = page.get_by_text("選択した施設で検索", exact=False).first.is_visible()
    except Exception:
        pass

    if still_same_page:
        print("[情報] 通常のクリックで進まなかったため、フォームを直接送信します。")
        try:
            page.evaluate(
                "(() => { const f = document.getElementById('formMain');"
                " if (f) { f.action.value = 'Enter'; f.submit(); } })()"
            )
            page.wait_for_load_state("networkidle", timeout=15000)
        except Exception as e:
            print(f"[警告] フォームの直接送信に失敗しました: {e}")

    try:
        page.wait_for_load_state("networkidle", timeout=15000)
    except Exception as e:
        print(f"[警告] ページ読み込み待機でタイムアウトしました: {e}")

    save_debug(page, "3_after_wait")


def _max_table_columns(page) -> int:
    """ページ内の表の中で、一番列数が多いものの列数を返す(表示日数の判定用)"""
    try:
        return page.evaluate(
            "Math.max(0, ...Array.from(document.querySelectorAll('table')).map("
            "t => { const tr = t.querySelector('tr'); return tr ? tr.children.length : 0; }))"
        )
    except Exception:
        return 0


def try_expand_to_31_days(page):
    """表示切替を31日間にして、反映ボタンまで押す(必要な場合だけ直接送信も試す)"""
    try:
        page.get_by_text("31日間", exact=True).first.click()
    except Exception as e:
        print(f"[警告] 「31日間」の選択に失敗しました: {e}")
        return

    try:
        page.get_by_text("選択した条件で表示", exact=False).first.click()
        page.wait_for_load_state("networkidle", timeout=15000)
    except Exception as e:
        print(f"[警告] 「選択した条件で表示」のクリックに失敗しました: {e}")

    if _max_table_columns(page) <= 8:
        print("[情報] 表示切替クリックで反映されなかったため、フォームを直接送信します。")
        try:
            page.evaluate(
                "(() => { const f = document.getElementById('formMain');"
                " if (f) { f.action.value = 'Setup'; f.submit(); } })()"
            )
            page.wait_for_load_state("networkidle", timeout=15000)
        except Exception as e:
            print(f"[警告] 表示切替フォームの直接送信に失敗しました: {e}")


def guess_year_for(month: int, day: int, today: date) -> int:
    """月/日だけの表記から年を推定する(年またぎ対応)"""
    year = today.year
    if month < today.month - 6:
        year += 1
    elif month > today.month + 6:
        year -= 1
    return year


def parse_calendar_html(html: str, today: date) -> list[dict]:
    """
    ページ全体のHTMLから、施設ごとのカレンダー表を探して
    空き(○)のマスを抽出する。
    """
    soup = BeautifulSoup(html, "html.parser")
    results = []

    tables = soup.find_all("table")
    print(f"[デバッグ] 見つかったtable数: {len(tables)} / "
          f"ページ内の「空いています」アイコン数: {html.count('空いています')}")
    for table in tables:
        rows = table.find_all("tr")
        if len(rows) < 2:
            continue

        header_cells = rows[0].find_all(["th", "td"])
        dates = []
        for c in header_cells[1:]:
            text = c.get_text(" ", strip=True)
            m = re.search(r"(\d{1,2})\s*月\s*(\d{1,2})\s*日", text)
            if m:
                month, day = int(m.group(1)), int(m.group(2))
                year = guess_year_for(month, day, today)
                d_obj = date(year, month, day)
                dates.append(d_obj)
                global COVERED_UNTIL
                if COVERED_UNTIL is None or d_obj > COVERED_UNTIL:
                    COVERED_UNTIL = d_obj
            else:
                dates.append(None)

        facility_name = None
        for prev in table.find_all_previous(string=True):
            prev_text = prev.strip()
            if not prev_text:
                continue
            prev_norm = _normalize(prev_text)
            for target in TARGET_FACILITIES:
                facility_only = _normalize(target.split("　")[0])
                if facility_only and facility_only in prev_norm:
                    facility_name = target
                    break
            if facility_name:
                break

        for row in rows[1:]:
            cells = row.find_all(["th", "td"])
            if not cells:
                continue
            time_slot = cells[0].get_text(" ", strip=True)
            time_slot = re.sub(r"\s+", "", time_slot)

            for d, cell in zip(dates, cells[1:]):
                if d is None:
                    continue
                img = cell.find("img")
                alt_text = (img.get("alt") if img else "") or ""
                text = cell.get_text(" ", strip=True)
                if "空いて" in alt_text:
                    results.append(
                        {
                            "facility": facility_name or "(不明な施設)",
                            "date": d.isoformat(),
                            "weekday": d.weekday(),
                            "time_slot": time_slot,
                            "raw": text,
                        }
                    )

    return results


def is_weekday_business_day(d: date) -> bool:
    """平日(月〜金)かつ祝日でない日か"""
    return d.weekday() < 5 and not jpholiday.is_holiday(d)


def matches_watch_conditions(slot: dict) -> bool:
    d = date.fromisoformat(slot["date"])
    is_business_day = is_weekday_business_day(d)

    m = re.match(r"(\d{1,2}:\d{2})-(\d{1,2}:\d{2})", slot["time_slot"])
    if not m:
        return False
    slot_start, slot_end = m.group(1), m.group(2)

    for cond in WATCH_CONDITIONS:
        # 施設を限定した条件の場合は、その施設の枠だけに適用する
        if "facilities" in cond:
            if not any(slot["facility"].startswith(name) for name in cond["facilities"]):
                continue

        if cond["type"] == "weekday" and not is_business_day:
            continue
        if cond["type"] == "holiday" and is_business_day:
            continue

        if "time_slots" in cond:
            if slot["time_slot"] not in cond["time_slots"]:
                continue

        if "time_range" in cond:
            range_start, range_end = cond["time_range"]
            if not (slot_start >= range_start and slot_end <= range_end):
                continue

        return True

    return False


def main():
    if not is_within_active_hours():
        print("[情報] 現在は監視対象外の時間帯(夜間〜開始時刻前)のため、チェックをスキップします。")
        return

    today = date.today()

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()

        console_logs = []
        page.on("console", lambda msg: console_logs.append(f"[console:{msg.type}] {msg.text}"))
        page.on("pageerror", lambda err: console_logs.append(f"[pageerror] {err}"))
        page.on("dialog", lambda dialog: (
            console_logs.append(f"[dialog:{dialog.type}] {dialog.message}"),
            dialog.accept(),
        ))

        navigate_to_results(page)
        select_facilities(page)
        try_expand_to_31_days(page)
        save_debug(page, "4_before_parse")

        try:
            os.makedirs("debug", exist_ok=True)
            with open("debug/console.log", "w", encoding="utf-8") as f:
                f.write("\n".join(console_logs) if console_logs else "(何も記録されませんでした)")
        except Exception as e:
            print(f"[警告] コンソールログの保存に失敗しました: {e}")

        all_slots = []
        days_covered = 0
        max_pages = 6  # 安全のための上限(31日間 x 6 = 186日ぶん)

        for _ in range(max_pages):
            html = page.content()
            all_slots.extend(parse_calendar_html(html, today))
            days_covered += 31

            if days_covered >= DAYS_AHEAD:
                break

            try:
                before_start_date = page.evaluate(
                    "(() => { const t = document.querySelector('table');"
                    " if (!t || !t.rows[0] || !t.rows[0].cells[1]) return '';"
                    " return t.rows[0].cells[1].innerText; })()"
                )
            except Exception:
                before_start_date = ""

            advanced = False
            max_attempts = 3
            for attempt in range(max_attempts):
                try:
                    if attempt == 0:
                        # 1回目は普通のクリックを試す
                        page.get_by_text("次の31日分", exact=False).first.click()
                    else:
                        # 二重送信防止の仕組み(isSubmitDataSet経由)は一度使うと
                        # 再読み込みまで使えなくなるため、それを経由せず
                        # フォームを直接操作して送信する
                        page.evaluate(
                            "(() => { const f = document.getElementById('formMain');"
                            " if (f) { f.action.value = 'OffsetNext'; f.submit(); } })()"
                        )
                    page.wait_for_load_state("networkidle", timeout=15000)
                    # 試行回数が増えるほど少し長めに待つ(遅延が原因の失敗に備える)
                    page.wait_for_timeout(500 + attempt * 300)
                except Exception as e:
                    print(f"[警告] 「次の31日分」の実行中にエラー: {e}")
                    break
                try:
                    after_start_date = page.evaluate(
                        "(() => { const t = document.querySelector('table');"
                        " if (!t || !t.rows[0] || !t.rows[0].cells[1]) return '';"
                        " return t.rows[0].cells[1].innerText; })()"
                    )
                except Exception:
                    after_start_date = ""
                print(f"[デバッグ] 日付ヘッダ: {before_start_date!r} → {after_start_date!r}")
                if after_start_date and after_start_date != before_start_date:
                    advanced = True
                    break
                print(f"[情報] 「次の31日分」後も日付ヘッダが変わらなかったため再試行します ({attempt + 1}回目)")

            if not advanced:
                print(f"[警告] 「次の31日分」への移動に{max_attempts}回失敗しました。ここで打ち切ります。")
                break

        browser.close()

    hits = [s for s in all_slots if matches_watch_conditions(s)]

    unique_hits = {}
    for s in hits:
        unique_hits[slot_key(s)] = s
    hits = list(unique_hits.values())

    current_keys = {slot_key(s) for s in hits}

    now_ts = datetime.now(timezone.utc).timestamp()
    store = load_seen_keys()
    # いま空いている枠、または通知から24時間以内の枠は「通知済み」として扱う
    store = {k: t for k, t in store.items() if k in current_keys or now_ts - t < RENOTIFY_COOLDOWN_SEC}
    new_hits = [s for s in hits if slot_key(s) not in store]

    notify_failed = False
    if new_hits:
        lines = ["🏸 新しい空きが見つかりました!"]
        for s in new_hits:
            lines.append(f"{s['facility']} / {s['date']} / {s['time_slot']}")
        if COVERED_UNTIL:
            lines.append(f"(チェック範囲: 〜{COVERED_UNTIL.month}/{COVERED_UNTIL.day})")
        message = "\n".join(lines)
        if not send_line_message(message):
            # LINEが失敗したらntfyで送る。両方失敗したときだけ「未通知」にする
            if not send_ntfy_message(message):
                notify_failed = True
    else:
        print(f"新しい空きはありませんでした。(現在の該当コマ数: {len(current_keys)} / 全チェック数: {len(all_slots)})")

    if COVERED_UNTIL:
        print(f"[結果] チェック範囲: 〜{COVERED_UNTIL.month}/{COVERED_UNTIL.day}")
    else:
        print("[結果] チェック範囲: 取得できませんでした")

    if new_hits and not notify_failed:
        for s_ in new_hits:
            store[slot_key(s_)] = now_ts
    elif notify_failed:
        print("[警告] 通知に失敗したため、これらの枠は次回再通知します")
    save_seen_keys(store)


if __name__ == "__main__":
    main()
