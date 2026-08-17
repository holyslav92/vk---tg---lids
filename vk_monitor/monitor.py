#!/usr/bin/env python3
"""
Мониторинг групп ВК по аренде недвижимости в Тюмени.
Отправляет новые объявления от собственников в Telegram.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests
from dotenv import load_dotenv

from groups_config import (
    GROUP_DISCOVERY_QUERIES,
    GROUP_SKIP_HINTS,
    RENTAL_GROUP_HINTS,
    SEARCH_QUERIES,
    TYUMEN_GROUP_HINTS,
    VK_GROUPS,
)

BASE_DIR = Path(__file__).resolve().parent
STATE_FILE = BASE_DIR / "state.json"
VK_API_URL = "https://api.vk.ru/method/"
TELEGRAM_API_URL = "https://api.telegram.org/bot{token}/{method}"

INCLUDE_KEYWORDS = (
    "сдам",
    "сдаю",
    "сдаётся",
    "сдается",
    "сдаёт",
    "сдает",
    "отдам в аренду",
    "сдаю квартиру",
    "сдаю дом",
    "сдаю комнату",
    "сдаю жилье",
    "сдаю жильё",
    "собственник",
    "без посредник",
    "хозяин",
    "хозяйка",
)

EXCLUDE_KEYWORDS = (
    "сниму",
    "снимем",
    "ищу квартиру",
    "ищу жилье",
    "ищу жильё",
    "ищем квартиру",
    "нужна квартира",
    "хочу снять",
    "подселюсь",
    "посуточно",
    "посуточная",
    "на сутки",
    "суточно",
    "почасов",
    "командиров",
    "риелтор",
    "риэлтор",
    "realtor",
    "агентство",
    "комиссия агент",
    "пропала кошка",
    "пропал кот",
    "потерялся",
    "потерялась",
    "сургут",
    "ижевск",
    "екатеринбург",
)

REALTOR_AUTHOR_HINTS = ("риелтор", "риэлтор", "realtor", "агент", "риелт", "недвижимость")

PHONE_PATTERN = re.compile(
    r"(?:\+7|8|7)[\s\-]?\(?\d{3}\)?[\s\-]?\d{3}[\s\-]?\d{2}[\s\-]?\d{2}"
)


@dataclass
class RentalPost:
    post_key: str
    group_name: str
    group_screen_name: str
    author_name: str
    phones: list[str]
    text: str
    post_url: str
    published_at: int
    photo_urls: list[str]


class VkRentMonitor:
    def __init__(
        self,
        vk_token: str,
        telegram_token: str,
        chat_id: str,
        hours_window: int = 6,
    ) -> None:
        self.vk_token = vk_token
        self.telegram_token = telegram_token
        self.chat_id = chat_id
        self.hours_window = hours_window
        self.session = requests.Session()
        self.group_meta: dict[int, dict[str, str]] = {}
        self.monitored_group_ids: set[int] = set()
        self.group_screen_names: set[str] = set()

    def discover_groups(self) -> list[str]:
        discovered: set[str] = set(VK_GROUPS)
        for query in GROUP_DISCOVERY_QUERIES:
            for offset in (0, 100):
                try:
                    response = self.vk_call(
                        "groups.search",
                        q=query,
                        type="group",
                        count=100,
                        offset=offset,
                    )
                except RuntimeError as error:
                    print(f"Предупреждение: groups.search [{query}]: {error}")
                    break

                for group in response.get("items", []):
                    screen_name = group.get("screen_name", "")
                    if not screen_name or not self.is_rental_group(group):
                        continue
                    discovered.add(screen_name)
        return sorted(discovered)

    @staticmethod
    def is_rental_group(group: dict[str, Any]) -> bool:
        text = " ".join(
            [
                group.get("name", ""),
                group.get("screen_name", ""),
                group.get("description", ""),
            ]
        ).lower()
        if any(hint in text for hint in GROUP_SKIP_HINTS):
            return False
        has_tyumen = any(hint in text for hint in TYUMEN_GROUP_HINTS)
        has_rental = any(hint in text for hint in RENTAL_GROUP_HINTS)
        return has_tyumen and has_rental

    def resolve_groups(self) -> list[int]:
        self.group_screen_names = set(self.discover_groups())
        resolved: list[int] = []
        groups_list = sorted(self.group_screen_names)

        for index in range(0, len(groups_list), 400):
            chunk = groups_list[index : index + 400]
            try:
                response = self.vk_call("groups.getById", group_ids=",".join(chunk))
            except RuntimeError as error:
                print(f"Предупреждение: не удалось получить группы: {error}")
                continue

            groups = response.get("groups", response if isinstance(response, list) else [])
            for group in groups:
                group_id = int(group["id"])
                resolved.append(group_id)
                self.monitored_group_ids.add(group_id)
                self.group_meta[group_id] = {
                    "name": group.get("name", f"club{group_id}"),
                    "screen_name": group.get("screen_name", f"club{group_id}"),
                }
        print(f"Подключено групп: {len(resolved)}")
        return resolved

    def vk_call(self, method: str, **params: Any) -> dict[str, Any]:
        payload = {
            "access_token": self.vk_token,
            "v": "5.199",
            **params,
        }
        response = self.session.get(VK_API_URL + method, params=payload, timeout=30)
        response.raise_for_status()
        data = response.json()
        if "error" in data:
            raise RuntimeError(
                f"Ошибка VK API ({method}): {data['error'].get('error_msg', data['error'])}"
            )
        time.sleep(0.35)
        return data["response"]

    @staticmethod
    def normalize_phone(raw_phone: str) -> str | None:
        digits = re.sub(r"\D", "", raw_phone)
        if len(digits) == 11 and digits.startswith("8"):
            digits = "7" + digits[1:]
        if len(digits) == 11 and digits.startswith("7"):
            return digits
        if len(digits) == 10:
            return "7" + digits
        return None

    def extract_phones(self, text: str) -> list[str]:
        found: list[str] = []
        for match in PHONE_PATTERN.findall(text):
            normalized = self.normalize_phone(match)
            if normalized and normalized not in found:
                found.append(normalized)
        return found

    @staticmethod
    def matches_keywords(text: str) -> bool:
        lowered = text.lower()
        if any(keyword in lowered for keyword in EXCLUDE_KEYWORDS):
            return False
        return any(keyword in lowered for keyword in INCLUDE_KEYWORDS)

    def is_tyumen_post(self, text: str, owner_id: int) -> bool:
        if abs(owner_id) in self.monitored_group_ids:
            return True
        lowered = text.lower()
        return "тюмен" in lowered or "tumen" in lowered

    @staticmethod
    def format_phone(phone: str) -> str:
        return f"+7 ({phone[1:4]}) {phone[4:7]}-{phone[7:9]}-{phone[9:11]}"

    @staticmethod
    def extract_photo_urls(post: dict[str, Any], limit: int = 2) -> list[str]:
        urls: list[str] = []
        for attachment in post.get("attachments", []):
            if attachment.get("type") != "photo":
                continue
            sizes = attachment.get("photo", {}).get("sizes", [])
            if not sizes:
                continue
            best = max(sizes, key=lambda size: size.get("width", 0) * size.get("height", 0))
            url = best.get("url") or best.get("src")
            if url and url not in urls:
                urls.append(url)
            if len(urls) >= limit:
                break
        return urls

    def build_author_name(
        self,
        post: dict[str, Any],
        profiles: dict[int, dict[str, Any]],
        groups: dict[int, dict[str, Any]],
    ) -> str:
        author_id = post.get("signer_id") or post.get("from_id")
        if author_id and author_id > 0:
            profile = profiles.get(author_id)
            if profile:
                first_name = profile.get("first_name", "").strip()
                last_name = profile.get("last_name", "").strip()
                full_name = f"{first_name} {last_name}".strip()
                if full_name and full_name.lower() != "вконтакте":
                    return full_name

        return "Собственник"

    def group_label(self, owner_id: int, groups: dict[int, dict[str, Any]]) -> tuple[str, str]:
        group_id = abs(owner_id)
        if group_id in self.group_meta:
            meta = self.group_meta[group_id]
            return meta["name"], meta["screen_name"]
        group = groups.get(group_id)
        if group:
            return group.get("name", f"club{group_id}"), group.get("screen_name", f"club{group_id}")
        return "ВКонтакте", "vk"

    def post_from_item(
        self,
        post: dict[str, Any],
        profiles: dict[int, dict[str, Any]],
        groups: dict[int, dict[str, Any]],
        source_hint: str,
    ) -> RentalPost | None:
        text = (post.get("text") or "").strip()
        if not text or not self.matches_keywords(text):
            return None

        owner_id = int(post.get("owner_id", 0))
        if not self.is_tyumen_post(text, owner_id):
            return None

        phones = self.extract_phones(text)
        if not phones:
            return None

        author_name = self.build_author_name(post, profiles, groups)
        author_lower = author_name.lower()
        if any(hint in author_lower for hint in REALTOR_AUTHOR_HINTS):
            return None

        owner_id = int(post.get("owner_id", 0))
        post_id = int(post["id"])
        group_name, screen_name = self.group_label(owner_id, groups)
        if source_hint and source_hint not in (group_name, screen_name):
            group_name = f"{group_name} ({source_hint})"

        return RentalPost(
            post_key=f"{owner_id}_{post_id}",
            group_name=group_name,
            group_screen_name=screen_name,
            author_name=author_name,
            phones=phones,
            text=text,
            post_url=f"https://vk.ru/wall{owner_id}_{post_id}",
            published_at=int(post["date"]),
            photo_urls=self.extract_photo_urls(post, limit=2),
        )

    def fetch_wall_posts(self, group_id: int, wall_filter: str) -> list[dict[str, Any]]:
        min_ts = int(time.time()) - self.hours_window * 3600
        posts: list[dict[str, Any]] = []
        offset = 0

        while offset < 300:
            try:
                response = self.vk_call(
                    "wall.get",
                    owner_id=-group_id,
                    count=100,
                    offset=offset,
                    filter=wall_filter,
                    extended=1,
                )
            except RuntimeError as error:
                print(f"Предупреждение: wall.get {group_id} [{wall_filter}]: {error}")
                break

            items = response.get("items", [])
            if not items:
                break

            profiles = {int(item["id"]): item for item in response.get("profiles", [])}
            groups = {int(item["id"]): item for item in response.get("groups", [])}

            for item in items:
                if item.get("date", 0) < min_ts:
                    continue
                rental_post = self.post_from_item(
                    item,
                    profiles,
                    groups,
                    source_hint=self.group_meta.get(group_id, {}).get("screen_name", ""),
                )
                if rental_post:
                    posts.append({"rental": rental_post})

            if items[-1].get("date", 0) < min_ts or len(items) < 100:
                break
            offset += 100

        return posts

    def fetch_search_posts(self, query: str) -> list[RentalPost]:
        min_ts = int(time.time()) - self.hours_window * 3600
        posts: list[RentalPost] = []
        start_from: str | None = None

        for _ in range(10):
            params: dict[str, Any] = {
                "q": query,
                "count": 200,
                "extended": 1,
            }
            if start_from:
                params["start_from"] = start_from

            try:
                response = self.vk_call("newsfeed.search", **params)
            except RuntimeError as error:
                print(f"Предупреждение: newsfeed.search [{query}]: {error}")
                break

            items = response.get("items", [])
            if not items:
                break

            profiles = {int(item["id"]): item for item in response.get("profiles", [])}
            groups = {int(item["id"]): item for item in response.get("groups", [])}

            for item in items:
                if item.get("date", 0) < min_ts:
                    continue
                rental_post = self.post_from_item(item, profiles, groups, source_hint="поиск ВК")
                if rental_post:
                    posts.append(rental_post)

            if items[-1].get("date", 0) < min_ts:
                break

            start_from = response.get("next_from")
            if not start_from:
                break

        return posts

    def collect_posts(self) -> list[RentalPost]:
        self.resolve_groups()
        unique: dict[str, RentalPost] = {}

        for group_id in sorted(self.monitored_group_ids):
            for wall_filter in ("others", "suggests", "owner"):
                for entry in self.fetch_wall_posts(group_id, wall_filter):
                    post = entry["rental"]
                    unique[post.post_key] = post

        for query in SEARCH_QUERIES:
            for post in self.fetch_search_posts(query):
                unique[post.post_key] = post

        collected = list(unique.values())
        collected.sort(key=lambda item: item.published_at, reverse=True)
        return collected

    @staticmethod
    def load_state() -> dict[str, Any]:
        if not STATE_FILE.exists():
            return {"seen_phones": [], "seen_posts": [], "seen_text_hashes": []}
        with STATE_FILE.open("r", encoding="utf-8") as file:
            return json.load(file)

    @staticmethod
    def save_state(state: dict[str, Any]) -> None:
        with STATE_FILE.open("w", encoding="utf-8") as file:
            json.dump(state, file, ensure_ascii=False, indent=2)

    @staticmethod
    def text_fingerprint(text: str, phones: list[str]) -> str:
        normalized = re.sub(r"\s+", " ", text.lower()).strip()
        normalized = re.sub(r"[^\wа-яё+#]+", "", normalized, flags=re.IGNORECASE)
        if phones:
            normalized += "|" + "|".join(sorted(phones))
        return hashlib.sha256(normalized.encode("utf-8")).hexdigest()

    def filter_new_posts(self, posts: list[RentalPost], ignore_state: bool = False) -> list[RentalPost]:
        if ignore_state:
            return self.dedupe_batch(posts)

        state = self.load_state()
        seen_phones = set(state.get("seen_phones", []))
        seen_posts = set(state.get("seen_posts", []))
        seen_hashes = set(state.get("seen_text_hashes", []))

        fresh: list[RentalPost] = []
        batch_phones: set[str] = set()
        batch_hashes: set[str] = set()

        for post in posts:
            if post.post_key in seen_posts:
                continue

            fingerprint = self.text_fingerprint(post.text, post.phones)
            if fingerprint in seen_hashes or fingerprint in batch_hashes:
                continue

            if any(phone in seen_phones or phone in batch_phones for phone in post.phones):
                continue

            fresh.append(post)
            batch_phones.update(post.phones)
            batch_hashes.add(fingerprint)

        return fresh

    @staticmethod
    def dedupe_batch(posts: list[RentalPost]) -> list[RentalPost]:
        fresh: list[RentalPost] = []
        batch_phones: set[str] = set()
        batch_hashes: set[str] = set()

        for post in posts:
            fingerprint = VkRentMonitor.text_fingerprint(post.text, post.phones)
            if fingerprint in batch_hashes:
                continue
            if any(phone in batch_phones for phone in post.phones):
                continue
            fresh.append(post)
            batch_phones.update(post.phones)
            batch_hashes.add(fingerprint)

        return fresh

    def mark_post_sent(self, post: RentalPost) -> None:
        state = self.load_state()
        seen_phones = set(state.get("seen_phones", []))
        seen_posts = set(state.get("seen_posts", []))
        seen_hashes = set(state.get("seen_text_hashes", []))

        seen_posts.add(post.post_key)
        seen_hashes.add(self.text_fingerprint(post.text, post.phones))
        seen_phones.update(post.phones)

        state["seen_phones"] = sorted(seen_phones)
        state["seen_posts"] = sorted(seen_posts)
        state["seen_text_hashes"] = sorted(seen_hashes)
        state["last_run"] = int(time.time())
        self.save_state(state)

    def mark_posts_sent(self, posts: list[RentalPost]) -> None:
        state = self.load_state()
        seen_phones = set(state.get("seen_phones", []))
        seen_posts = set(state.get("seen_posts", []))
        seen_hashes = set(state.get("seen_text_hashes", []))

        for post in posts:
            seen_posts.add(post.post_key)
            seen_hashes.add(self.text_fingerprint(post.text, post.phones))
            seen_phones.update(post.phones)

        state["seen_phones"] = sorted(seen_phones)
        state["seen_posts"] = sorted(seen_posts)
        state["seen_text_hashes"] = sorted(seen_hashes)
        state["last_run"] = int(time.time())
        self.save_state(state)

    def telegram_request(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        url = TELEGRAM_API_URL.format(token=self.telegram_token, method=method)
        for attempt in range(6):
            response = self.session.post(url, json=payload, timeout=60)
            data = response.json()
            if response.status_code == 200 and data.get("ok"):
                return data

            description = data.get("description", response.text)
            if "retry after" in description.lower():
                match = re.search(r"retry after (\d+)", description, re.IGNORECASE)
                delay = int(match.group(1)) + 1 if match else 5
                print(f"Лимит Telegram, ждём {delay} сек...")
                time.sleep(delay)
                continue

            raise RuntimeError(f"Ошибка Telegram API ({method}): {description}")

        raise RuntimeError(f"Не удалось выполнить {method} в Telegram после нескольких попыток")

    def send_telegram_message(self, text: str) -> None:
        for chunk in self.split_telegram_text(text):
            self.telegram_request(
                "sendMessage",
                {
                    "chat_id": self.chat_id,
                    "text": chunk,
                    "disable_web_page_preview": False,
                },
            )

    @staticmethod
    def split_telegram_text(text: str, max_len: int = 4000) -> list[str]:
        if len(text) <= max_len:
            return [text]

        chunks: list[str] = []
        current = ""
        for paragraph in text.split("\n"):
            candidate = f"{current}\n{paragraph}".strip() if current else paragraph
            if len(candidate) <= max_len:
                current = candidate
                continue
            if current:
                chunks.append(current)
            while len(paragraph) > max_len:
                chunks.append(paragraph[:max_len])
                paragraph = paragraph[max_len:]
            current = paragraph
        if current:
            chunks.append(current)
        return chunks

    def send_telegram_photos(self, photo_urls: list[str]) -> None:
        if not photo_urls:
            return

        media = [{"type": "photo", "media": url} for url in photo_urls[:2]]
        self.telegram_request(
            "sendMediaGroup",
            {
                "chat_id": self.chat_id,
                "media": media,
            },
        )

    def format_post_header(self, post: RentalPost) -> str:
        published = datetime.fromtimestamp(post.published_at, tz=timezone.utc).astimezone()
        phones = ", ".join(self.format_phone(phone) for phone in post.phones)

        return (
            f"🏠 Объявление от собственника\n"
            f"👤 {post.author_name}\n"
            f"📞 {phones}\n"
            f"📍 {post.group_name}\n"
            f"🕒 {published.strftime('%d.%m.%Y %H:%M')}\n"
            f"🔗 {post.post_url}"
        )

    def format_post_message(self, post: RentalPost) -> str:
        return f"{self.format_post_header(post)}\n\n{post.text.strip()}"

    def send_telegram_post(self, post: RentalPost) -> None:
        if post.photo_urls:
            self.send_telegram_photos(post.photo_urls)
            time.sleep(0.8)
        self.send_telegram_message(self.format_post_message(post))

    def run(self, dry_run: bool = False, resend_all: bool = False) -> int:
        posts = self.collect_posts()
        new_posts = self.filter_new_posts(posts, ignore_state=resend_all)

        print(f"Найдено за {self.hours_window} ч.: {len(posts)}")
        print(f"Новых к отправке: {len(new_posts)}")

        if dry_run:
            for post in new_posts:
                print("-" * 60)
                print(self.format_post_message(post))
                if post.photo_urls:
                    print("Фото:", ", ".join(post.photo_urls))
            return len(new_posts)

        if new_posts:
            label = "повторная рассылка" if resend_all else "новых лидов"
            self.send_telegram_message(
                f"📬 {label.capitalize()}: {len(new_posts)} объявлений за "
                f"{self.hours_window // 24} дн. ({self.hours_window} ч.) "
                f"от собственников с телефоном."
            )
            time.sleep(0.8)

        for post in new_posts:
            self.send_telegram_post(post)
            if not resend_all:
                self.mark_post_sent(post)
            time.sleep(2)

        if resend_all and new_posts:
            self.mark_posts_sent(new_posts)

        return len(new_posts)


def check_telegram(telegram_token: str, chat_id: str) -> None:
    session = requests.Session()
    bot_info = session.get(
        TELEGRAM_API_URL.format(token=telegram_token, method="getMe"),
        timeout=30,
    ).json()
    if not bot_info.get("ok"):
        raise SystemExit(f"Некорректный токен Telegram: {bot_info}")

    username = bot_info["result"].get("username", "")
    test_text = "✅ Монитор аренды ВК подключён. Тестовое сообщение."
    response = session.post(
        TELEGRAM_API_URL.format(token=telegram_token, method="sendMessage"),
        json={"chat_id": chat_id, "text": test_text},
        timeout=30,
    ).json()
    if not response.get("ok"):
        raise SystemExit(
            "Telegram не принимает сообщения в этот chat_id.\n"
            f"Ошибка: {response.get('description')}\n"
            f"1) Откройте https://t.me/{username} и нажмите Start\n"
            "2) Для группы: добавьте бота админом и возьмите chat_id через @userinfobot или getUpdates"
        )
    print(f"Telegram OK: сообщение отправлено в chat_id {chat_id}")


def load_config() -> tuple[str, str, str, int]:
    load_dotenv(BASE_DIR / ".env")
    vk_token = os.getenv("VK_ACCESS_TOKEN", "").strip()
    telegram_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    hours_window = int(os.getenv("HOURS_WINDOW", "6"))

    missing = []
    if not vk_token:
        missing.append("VK_ACCESS_TOKEN")
    if not telegram_token:
        missing.append("TELEGRAM_BOT_TOKEN")
    if not chat_id:
        missing.append("TELEGRAM_CHAT_ID")
    if missing:
        raise SystemExit(f"Не заданы переменные окружения: {', '.join(missing)}")

    return vk_token, telegram_token, chat_id, hours_window


def main() -> None:
    parser = argparse.ArgumentParser(description="Мониторинг аренды ВК → Telegram")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Только показать найденные посты без отправки",
    )
    parser.add_argument(
        "--check-telegram",
        action="store_true",
        help="Проверить подключение Telegram",
    )
    parser.add_argument(
        "--hours",
        type=int,
        default=None,
        help="Окно поиска в часах (по умолчанию из HOURS_WINDOW)",
    )
    parser.add_argument(
        "--resend-all",
        action="store_true",
        help="Отправить все объявления за период, игнорируя ранее отправленные",
    )
    args = parser.parse_args()

    vk_token, telegram_token, chat_id, hours_window = load_config()
    if args.hours is not None:
        hours_window = args.hours

    if args.check_telegram:
        check_telegram(telegram_token, chat_id)
        return

    monitor = VkRentMonitor(
        vk_token=vk_token,
        telegram_token=telegram_token,
        chat_id=chat_id,
        hours_window=hours_window,
    )
    sent_count = monitor.run(dry_run=args.dry_run, resend_all=args.resend_all)
    print(f"Готово. Отправлено: {sent_count}")


if __name__ == "__main__":
    main()
