"""Bounded, read-only DeWEB previews using the pinned TapeKit kernel."""
from collections import OrderedDict
from dataclasses import dataclass
from hashlib import sha256
import html
import json
import os
from pathlib import Path
import re
import subprocess
from threading import BoundedSemaphore, Lock
import time
from urllib.parse import parse_qs, urlencode, urlsplit

GATEWAY = "tapekit.org"
NAME = re.compile(r"([1-9][0-9]{0,18})(?:\.([23]))?\.(0|[1-9][0-9]{0,9})")
HOST = re.compile(r"([1-9][0-9]{0,18})(?:-([23]))?-(0|[1-9][0-9]{0,9})")
CHAINS = {None: (56, "bsc"), "2": (196, "xlayer"), "3": (8453, "base")}
ADDRESS = re.compile(r"0x[0-9a-f]{40}", re.I)
RPC_TIMEOUT = 8
FILM_TIMEOUT = 15
FRESH_SECONDS = 420
STALE_SECONDS = 1200
FAILED_SECONDS = 30
WORKERS = BoundedSemaphore(3)
DOCUMENT_BUDGET = 8 * 1024 * 1024


@dataclass(frozen=True)
class DewebTarget:
    token: str
    area: str | None
    processor: str

    @property
    def parts(self):
        return tuple(part for part in (self.token, self.area, self.processor) if part is not None)

    @property
    def name(self):
        return ".".join(self.parts) + ".tape"

    @property
    def entry_url(self):
        return f"https://{'-'.join(self.parts)}.{GATEWAY}/"

    @property
    def file_origin(self):
        return f"https://{'-'.join(self.parts)}-open.{GATEWAY}"

    @property
    def container_id(self):
        return self.token + "@" + ".".join(self.parts[1:])

    @property
    def chain_id(self):
        return CHAINS[self.area][0]

    @property
    def chain(self):
        return CHAINS[self.area][1]


def normalize_target(raw, *, gateway=True):
    if not isinstance(raw, str):
        return None
    value = raw.strip()
    if not value or len(value) > 2048 or re.search(r"[\s\\\x00-\x1f\x7f]", value):
        return None
    if gateway and value.lower().startswith("https://"):
        try:
            url = urlsplit(value)
            host = url.hostname
            if not host or url.netloc.lower() != host:
                return None
            if host == GATEWAY and url.path in ("", "/"):
                query = parse_qs(url.query, max_num_fields=4)
                if set(query) == {"open"} and len(query["open"]) == 1:
                    return normalize_target(query["open"][0], gateway=False)
                return None
            suffix = "." + GATEWAY
            match = HOST.fullmatch(host.removesuffix(suffix).removesuffix("-open")) if host.endswith(suffix) else None
        except ValueError:
            return None
    else:
        protocol = re.match(r"(?:web\+)?tape://", value, re.I)
        head = re.split(r"[/#?]", value[protocol.end():] if protocol else value, 1)[0].lower()
        if not protocol and not head.endswith(".tape"):
            return None
        match = NAME.fullmatch(head.removesuffix(".tape"))
    if not match:
        return None
    token, area, processor = match.groups()
    if int(token) > 10**18 or int(processor) > 10**9:
        return None
    return DewebTarget(token, area, processor)


def run_worker(value, mode):
    worker = Path(__file__).with_name("deweb_read.mjs")
    if not WORKERS.acquire(blocking=False):
        raise TimeoutError("TapeKit is busy")
    try:
        response = subprocess.run(
            [os.getenv("TAPECIRCLE_DEWEB_NODE", "node"), str(worker), value, mode],
            capture_output=True, timeout=FILM_TIMEOUT if mode == "film" else RPC_TIMEOUT, check=True,
        )
    finally:
        WORKERS.release()
    limit = {"preview": 8 * 1024 * 1024, "film": 3 * 1024 * 1024}.get(mode, 8192)
    if len(response.stdout) > limit:
        raise ValueError("invalid TapeKit output")
    return json.loads(response.stdout)


def read_site(target):
    return run_worker(target.name, "preview")


def read_identity(value):
    return run_worker(value, "identity")


def read_community(target):
    return run_worker(target.name, "community")


class DewebPreviews:
    def __init__(self, reader=read_site, clock=time.monotonic):
        self.reader, self.clock = reader, clock
        self.lock = Lock()
        self.cache = OrderedDict()
        self.documents = OrderedDict()
        self.document_bytes = 0
        self.active = set()

    def get(self, query):
        values = query.get("target", ())
        return self.preview(values[0] if set(query) == {"target"} and len(values) == 1 else None)

    def preview(self, raw):
        target = normalize_target(raw)
        if target is None:
            return {"ok": False, "target": "", "error": "invalid_target"}
        name = target.name
        with self.lock:
            now = self.clock()
            cached = self.cache.get(name)
            stale = cached[0] if cached and cached[2] > now and cached[0]["ok"] else None
            if cached and cached[1] > now:
                self.cache.move_to_end(name)
                return dict(cached[0])
            if name in self.active or len(self.active) >= 2:
                return {**stale, "stale": True} if stale else {"ok": False, "target": name, "error": "busy"}
            self.active.add(name)
        result = {"ok": False, "target": name, "error": "read_unavailable"}
        document = None
        try:
            observed = self.reader(target)
            if observed.get("ok") is False:
                reason = observed.get("error")
                if reason in ("not_found", "not_verified", "not_previewable"):
                    result["error"] = reason
            else:
                result, document = self.verified(target, observed)
        except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, AttributeError):
            pass
        finally:
            with self.lock:
                now = self.clock()
                self.active.discard(name)
                if result["ok"]:
                    self.keep_document(name, document)
                    self.cache[name] = (result, now + FRESH_SECONDS, now + STALE_SECONDS)
                elif stale and result["error"] == "read_unavailable" and cached[2] > now and name in self.documents:
                    result = {**stale, "stale": True}
                    self.cache[name] = (result, min(cached[2], now + FAILED_SECONDS), cached[2])
                else:
                    self.cache[name] = (result, now + FAILED_SECONDS, now)
                    self.document_bytes -= len(self.documents.pop(name, b""))
                self.cache.move_to_end(name)
                if len(self.cache) > 160:
                    old_name, _ = self.cache.popitem(last=False)
                    self.document_bytes -= len(self.documents.pop(old_name, b""))
        return dict(result)

    def keep_document(self, name, document):
        previous = self.documents.pop(name, b"")
        self.document_bytes += len(document) - len(previous)
        self.documents[name] = document
        while self.document_bytes > DOCUMENT_BUDGET:
            old_name, old_document = self.documents.popitem(last=False)
            self.cache.pop(old_name, None)
            self.document_bytes -= len(old_document)

    def frame(self, query):
        if set(query) != {"target", "sha256"} or any(len(value) != 1 for value in query.values()):
            return None
        target = normalize_target(query["target"][0])
        digest = query["sha256"][0]
        if not target or not re.fullmatch(r"[0-9a-f]{64}", digest):
            return None
        with self.lock:
            cached = self.cache.get(target.name)
            document = self.documents.get(target.name)
            if (not cached or not cached[0]["ok"] or cached[2] <= self.clock()
                    or not document or sha256(document).hexdigest() != digest):
                return None
            self.documents.move_to_end(target.name)
        base = f'<base href="{target.file_origin}/">'.encode()
        head = re.search(rb"<head(?:\s[^>]*)?>", document[:32768], re.I)
        doctype = re.match(rb"(?:\xef\xbb\xbf)?\s*<!doctype html\s*>", document, re.I)
        offset = head.end() if head else doctype.end() if doctype else 0
        return document[:offset] + base + document[offset:], target.file_origin

    @staticmethod
    def verified(target, observed):
        address = observed["containerAddress"]
        count, total = observed["fileCount"], observed["totalBytes"]
        document = observed["document"].encode("utf-8")
        if (observed["sha256Verified"] is not True or not ADDRESS.fullmatch(address)
                or type(count) is not int or not 1 <= count <= 48
                or type(total) is not int or not 1 <= len(document) <= total <= 2 * 1024 * 1024):
            raise ValueError("invalid TapeKit proof")
        title = html.unescape(str(observed.get("title") or ""))
        title = " ".join(title.split())[:100]
        return {
            "ok": True, "target": target.name, "chain": target.chain, "chainId": target.chain_id,
            "containerId": target.container_id, "containerAddress": address.lower(),
            "title": title or target.name, "fileCount": count, "totalBytes": total,
            "sha256Verified": True,
            "entryUrl": "/api/deweb/frame?" + urlencode({"target":target.name,"sha256":sha256(document).hexdigest()}),
            "gatewayUrl": target.entry_url, "stale": False,
        }, document
