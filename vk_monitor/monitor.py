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
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
STATE_FILE = BASE_DIR / "state.json"
VK_API_URL = "https://api.vk.ru/method/"
TELEGRAM_API_URL = "https://api.telegram.org/bot{token}/{method}"

VK_GROUPS = [
    "arenda.tyumen",
    "club30866030",
    "arendakvartirtumenbezposrednikov",
    "noagent72",
    "no_agent_tmn",
    "arenda00001",
    "club140758534",
    "club14002106",
    "tmn.rent",
    "club53551616",
    "club155955020",
    "club31554429",
    "public196295129",
    "club22560804",
]

SEARCH_QUERIES = [
    "сдам квартиру Тюмень",
    "сдаю квартиру Тюмень",
    "сдам дом Тюмень",
    "сдается квартира Тюмень",
    "сдаётся квартира Тюмень",
    "аренда квартира Тюмень собственник",
    "сдам комнату Тюмень",
]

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
)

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

    def resolve_groups(self) -> list[int]:
        resolved: list[int] = []
        for index in range(0, len(VK_GROUPS), 400):
            chunk = VK_GROUPS[index : index + 400]
            try:
                response = self.vk_call("groups.getById", group_ids=",".join(chunk))
            except RuntimeError as error:
                print(f"Предупреждение: не удалось получить группы {chunk}: {error}")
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
        return resolved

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

        owner_id = int(post.get("owner_id", 0))
        post_id = int(post["id"])
        group_name, screen_name = self.group_label(owner_id, groups)
        if source_hint and source_hint not in (group_name, screen_name):
            group_name = f"{group_name} ({source_hint})"

        return RentalPost(
            post_key=f"{owner_id}_{post_id}",
            group_name=group_name,
            group_screen_name=screen_name,
            author_name=self.build_author_name(post, profiles, groups),
            phones=phones,
            text=text,
            post_url=f"https://vk.ru/wall{owner_id}_{post_id}",
            published_at=int(post["date"]),
        )

    def fetch_wall_posts(self, group_id: int, wall_filter: str) -> list[dict[str, Any]]:
        try:
            response = self.vk_call(
                "wall.get",
                owner_id=-group_id,
                count=100,
                filter=wall_filter,
                extended=1,
            )
        except RuntimeError as error:
            print(f"Предупреждение: wall.get {group_id} [{wall_filter}]: {error}")
            return []

        profiles = {int(item["id"]): item for item in response.get("profiles", [])}
        groups = {int(item["id"]): item for item in response.get("groups", [])}
        min_ts = int(time.time()) - self.hours_window * 3600
        posts: list[dict[str, Any]] = []

        for item in response.get("items", []):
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

        return posts

    def fetch_search_posts(self, query: str) -> list[RentalPost]:
        try:
            response = self.vk_call(
                "newsfeed.search",
                q=query,
                count=100,
                extended=1,
            )
        except RuntimeError as error:
            print(f"Предупреждение: newsfeed.search [{query}]: {error}")
            return []

        profiles = {int(item["id"]): item for item in response.get("profiles", [])}
        groups = {int(item["id"]): item for item in response.get("groups", [])}
        min_ts = int(time.time()) - self.hours_window * 3600
        posts: list[RentalPost] = []

        for item in response.get("items", []):
            if item.get("date", 0) < min_ts:
                continue
            rental_post = self.post_from_item(item, profiles, groups, source_hint="поиск ВК")
            if rental_post:
                posts.append(rental_post)

        return posts

    def collect_posts(self) -> list[RentalPost]:
        self.resolve_groups()
        unique: dict[str, RentalPost] = {}

        for group_id in sorted(self.monitored_group_ids):
            for wall_filter in ("others", "suggests", "all"):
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

    def filter_new_posts(self, posts: list[RentalPost]) -> list[RentalPost]:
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

    def send_telegram_message(self, text: str) -> None:
        url = TELEGRAM_API_URL.format(token=self.telegram_token, method="sendMessage")
        response = self.session.post(
            url,
            json={
                "chat_id": self.chat_id,
                "text": text,
                "disable_web_page_preview": False,
            },
            timeout=30,
        )
        payload = response.json()
        if response.status_code != 200 or not payload.get("ok"):
            description = payload.get("description", response.text)
            raise RuntimeError(
                "Не удалось отправить сообщение в Telegram: "
                f"{description}. "
                "Если это личный чат — напишите боту /start. "
                "Если это группа — добавьте бота в группу и укажите chat_id вида -100..."
            )

    def format_post_message(self, post: RentalPost) -> str:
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

    def run(self, dry_run: bool = False) -> int:
        posts = self.collect_posts()
        new_posts = self.filter_new_posts(posts)

        print(f"Найдено за {self.hours_window} ч.: {len(posts)}")
        print(f"Новых к отправке: {len(new_posts)}")

        if dry_run:
            for post in new_posts:
                print("-" * 60)
                print(self.format_post_message(post))
                print(post.text[:300])
            return len(new_posts)

        for post in new_posts:
            self.send_telegram_message(self.format_post_message(post))
            time.sleep(0.5)

        if new_posts:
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
    args = parser.parse_args()

    vk_token, telegram_token, chat_id, hours_window = load_config()

    if args.check_telegram:
        check_telegram(telegram_token, chat_id)
        return

    monitor = VkRentMonitor(
        vk_token=vk_token,
        telegram_token=telegram_token,
        chat_id=chat_id,
        hours_window=hours_window,
    )
    sent_count = monitor.run(dry_run=args.dry_run)
    print(f"Готово. Отправлено: {sent_count}")


if __name__ == "__main__":
    main()
