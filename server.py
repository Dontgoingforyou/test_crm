#!/usr/bin/env python3
"""CRM + 1C client merge.

Fetches both paginated sources, drops spam and records with no usable
contact, and merges the rest transitively by phone or email. Contacts that
link 3+ otherwise-distinct clients are treated as shared (company phone,
info@) and are excluded from linking and from the result.
"""

from __future__ import annotations

import json
import os
import re
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOKEN = os.environ.get("OOOBS_TOKEN", "ooobs-task-2026")
API_BASE = os.environ.get("OOOBS_API_BASE", "https://test.ooobs.ru/api/v3")
# «Мелочёвка»: a merged client is omitted when amount < MIN_AMOUNT.
# duplicates_merged is counted before this filter.
MIN_AMOUNT = float(os.environ.get("MIN_AMOUNT", "200"))

PHONE_RE = re.compile(r"\D+")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def normalize_phone(value) -> str | None:
    if value is None:
        return None
    digits = PHONE_RE.sub("", str(value))
    if len(digits) == 11 and digits[0] in ("7", "8"):
        digits = "7" + digits[1:]
    elif len(digits) == 10:
        digits = "7" + digits
    else:
        return None
    if len(digits) == 11 and digits[0] == "7":
        return "+" + digits
    return None


def normalize_email(value) -> str | None:
    if value is None:
        return None
    email = str(value).strip().lower()
    if not email or EMAIL_RE.match(email) is None:
        return None
    return email


def fetch_json(url: str) -> dict:
    req = urllib.request.Request(
        url,
        headers={
            "X-Auth-Token": TOKEN,
            "Accept": "application/json",
            "User-Agent": "ooobs-merge/1.0",
        },
    )
    last_error = None
    for _ in range(3):
        try:
            with urllib.request.urlopen(req, timeout=20) as response:
                return json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            last_error = exc
    raise RuntimeError(f"failed to fetch {url}: {last_error}")


def fetch_all(source: str) -> list[dict]:
    page = 1
    total_pages = 1
    items: list[dict] = []
    while page <= total_pages:
        payload = fetch_json(f"{API_BASE}/{source}?page={page}&token={TOKEN}")
        total_pages = int(payload.get("total_pages") or 1)
        items.extend(payload.get("items") or [])
        page += 1
    return items


class UnionFind:
    def __init__(self, size: int):
        self.parent = list(range(size))

    def find(self, index: int) -> int:
        parent = self.parent
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def union(self, left: int, right: int) -> None:
        root_left = self.find(left)
        root_right = self.find(right)
        if root_left != root_right:
            self.parent[root_right] = root_left


def component_count(size: int, owners: list[int], edges: dict[str, list[int]], skip: set[str]) -> int:
    """How many distinct people `owners` are, ignoring contacts in `skip`.

    Links that run through records outside `owners` still count, so a shared
    contact cannot look personal just because a chain leaves its own set.
    """
    if len(owners) <= 1:
        return len(owners)
    uf = UnionFind(size)
    for contact, indexes in edges.items():
        if contact in skip:
            continue
        for index in indexes[1:]:
            uf.union(indexes[0], index)
    return len({uf.find(index) for index in owners})


def shared_contacts(size: int, contact_index: dict[str, list[int]]) -> set[str]:
    """Contacts that still join 3+ different people after every other link is applied.

    Recomputed until stable so one shared hub cannot glue strangers together and
    hide another shared contact. A contact that only repeats on cards of the
    same person (they already meet via another phone or email) stays personal.
    """
    blocked: set[str] = set()
    changed = True
    while changed:
        changed = False
        for contact, owners in contact_index.items():
            if contact in blocked or len(owners) < 3:
                continue
            parts = component_count(size, owners, contact_index, blocked | {contact})
            if parts >= 3:
                blocked.add(contact)
                changed = True
    return blocked


def build_record(source: str, raw: dict) -> dict | None:
    if source == "crm" and str(raw.get("status") or "").strip().lower() == "spam":
        return None
    phones = set()
    emails = set()
    if source == "crm":
        phone = normalize_phone(raw.get("phone"))
        email = normalize_email(raw.get("email"))
        if phone:
            phones.add(phone)
        if email:
            emails.add(email)
        if not phones and not emails:
            return None
        return {
            "name": str(raw.get("name") or "").strip(),
            "phones": phones,
            "emails": emails,
            "amount": raw.get("amount") or 0,
            "updated_at": str(raw.get("updated_at") or ""),
            "source": "crm",
        }
    contacts = raw.get("contacts") or {}
    for value in contacts.get("phones") or []:
        phone = normalize_phone(value)
        if phone:
            phones.add(phone)
    for value in contacts.get("emails") or []:
        email = normalize_email(value)
        if email:
            emails.add(email)
    if not phones and not emails:
        return None
    return {
        "name": str(raw.get("full_name") or "").strip(),
        "phones": phones,
        "emails": emails,
        "amount": raw.get("balance") or 0,
        "updated_at": str(raw.get("changed") or ""),
        "source": "erp",
    }


def as_number(value) -> int | float:
    number = float(value or 0)
    if number.is_integer():
        return int(number)
    return round(number, 2)


def merge() -> dict:
    crm_items = fetch_all("crm")
    erp_items = fetch_all("erp")
    records = []
    dropped = 0
    for source, items in (("crm", crm_items), ("erp", erp_items)):
        for raw in items:
            record = build_record(source, raw)
            if record is None:
                dropped += 1
            else:
                records.append(record)

    contact_index: dict[str, list[int]] = {}
    for index, record in enumerate(records):
        for phone in record["phones"]:
            contact_index.setdefault("p:" + phone, []).append(index)
        for email in record["emails"]:
            contact_index.setdefault("e:" + email, []).append(index)

    blocked = shared_contacts(len(records), contact_index)
    blocked_phones = {key[2:] for key in blocked if key.startswith("p:")}
    blocked_emails = {key[2:] for key in blocked if key.startswith("e:")}

    uf = UnionFind(len(records))
    for key, indexes in contact_index.items():
        if key in blocked:
            continue
        for index in indexes[1:]:
            uf.union(indexes[0], index)

    groups: dict[int, list[dict]] = {}
    for index, record in enumerate(records):
        groups.setdefault(uf.find(index), []).append(record)

    clients = []
    for members in groups.values():
        latest = max(members, key=lambda item: item["updated_at"])
        phones = sorted({phone for item in members for phone in item["phones"] if phone not in blocked_phones})
        emails = sorted({email for item in members for email in item["emails"] if email not in blocked_emails})
        amount = as_number(sum(float(item["amount"] or 0) for item in members))
        sources = sorted({item["source"] for item in members})
        clients.append(
            {
                "name": latest["name"],
                "phones": phones,
                "emails": emails,
                "amount": amount,
                "sources": sources,
            }
        )

    duplicates_merged = len(records) - len(clients)
    if MIN_AMOUNT is not None:
        clients = [client for client in clients if float(client["amount"]) >= MIN_AMOUNT]

    clients.sort(key=lambda client: (client["name"], client["amount"]))
    return {
        "clients": clients,
        "stats": {
            "crm_fetched": len(crm_items),
            "erp_fetched": len(erp_items),
            "records_dropped": dropped,
            "duplicates_merged": duplicates_merged,
            "unique_clients": len(clients),
        },
    }


_cache_lock = threading.Lock()


def result_payload() -> dict:
    # Recompute every call. The function is deterministic, so a repeat run
    # cannot invent new clients, and a source update is picked up immediately.
    with _cache_lock:
        return merge()


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path not in ("/", "/result", "/api/result"):
            self.send_error(404)
            return
        try:
            body = json.dumps(result_payload(), ensure_ascii=False, indent=2).encode("utf-8")
        except Exception as exc:  # noqa: BLE001 — surface a clean 502 to the checker
            payload = json.dumps({"error": str(exc)}).encode("utf-8")
            self.send_response(502)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt: str, *args):
        print(f"{self.address_string()} {fmt % args}")


def main() -> None:
    port = int(os.environ.get("PORT", "8080"))
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print(f"listening on {port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
