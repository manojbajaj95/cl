"""SubQ list-price cache and fail-closed spend ledger."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import threading
import time

import requests

BASE = "https://api.subq.ai/v1"
SAVANT = "subq-savant-1.5"
SNAP = "subq-snap-1.3"
PRICE = {SNAP: (40, 40, 0), SAVANT: (100, 10, 500)}  # nanodollars per token
SAVANT_MAX_TOKENS = 1500
SYNTHESIS_MAX_TOKENS = 2500
MAX_CAP = 5.50
# Byte-token ceiling for supplied text plus an allowance for model framing.
FRAMING = 768


class BudgetExceeded(RuntimeError):
    pass


class CacheMiss(RuntimeError):
    pass


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def request_key(endpoint, body):
    return hashlib.sha256(encode([endpoint, body]).encode()).hexdigest()


def reservation(endpoint, body):
    input_tokens = len(encode(body).encode()) + FRAMING
    input_price, _, output_price = PRICE[body["model"]]
    return input_tokens * input_price + body.get("max_tokens", 0) * output_price


def charge(model, usage):
    input_price, cached_price, output_price = PRICE[model]
    if model == SNAP:
        return usage["input_tokens"] * input_price
    cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0)
    return ((usage["prompt_tokens"] - cached) * input_price + cached * cached_price
            + usage["completion_tokens"] * output_price)


def obj(**properties):
    return {"type": "object", "properties": properties, "required": list(properties),
            "additionalProperties": False}


def snap_body(state, instructions, criteria):
    return {"model": SNAP, "store": False, "state": state,
            "questions": {"category": {"type": "choice", "instructions": instructions,
                                       "criteria": criteria}}}


def savant_body(system, user, schema, max_tokens):
    return {"model": SAVANT, "reasoning_effort": "low", "max_tokens": max_tokens,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": user}],
            "response_format": {"type": "json_schema", "json_schema": {
                "name": "answer", "strict": True, "schema": schema}}}


class Client:
    def __init__(self, cache_path, cap=MAX_CAP, transport=None, cache_only=False):
        if not 0 <= cap <= MAX_CAP:
            raise ValueError(f"cap must be between $0 and ${MAX_CAP:.2f}")
        self.path = Path(cache_path)
        self.cap = round(cap * 10**9)
        self.transport = transport or self._http
        self.cache_only = cache_only
        self.lock = threading.Lock()
        self.halted = False
        self.retry_after = 0.

    def __enter__(self):
        self.file = self.path.open("r" if self.cache_only else "a+")
        try:
            fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.file.seek(0)
            self.pending, self.cache, self.held = {}, {}, 0
            for line in self.file:
                row = json.loads(line)
                key = row["key"]
                if "response" in row:
                    self.pending.pop(key)
                    self.cache[key] = row
                elif "held" in row:
                    self.held += self.pending.pop(key)
                else:
                    self.pending[key] = row["reserve"]
            self.spent = sum(row["cost"] for row in self.cache.values())
            self.reserved = self.held + sum(self.pending.values())
            if self.spent + self.reserved > self.cap:
                raise BudgetExceeded("ledger already exceeds configured cap")
        except BaseException:
            self.file.close()
            raise
        return self

    def __exit__(self, *_args):
        self.file.close()

    def _http(self, endpoint, body):
        headers = {"Authorization": "Bearer " + os.environ["SUBQ_API_KEY"],
                   "Content-Type": "application/json"}
        for attempt in range(6):
            while (delay := self.retry_after - time.monotonic()) > 0:
                time.sleep(delay)
            response = requests.post(BASE + endpoint, headers=headers, data=encode(body), timeout=180)
            if response.ok:
                return response.json()
            if response.status_code != 429 or attempt == 5:
                raise RuntimeError(f"SubQ returned HTTP {response.status_code}; reservation retained")
            try:
                retry = float(response.headers.get("Retry-After", 0))
            except ValueError:
                retry = 0.
            with self.lock:
                self.retry_after = max(self.retry_after, time.monotonic() + max(retry, 5 * 2**attempt))

    def hold_unsettled(self):
        for key, amount in list(self.pending.items()):
            self._append({"key": key, "held": amount})
            self.pending.pop(key)
            self.held += amount

    def _append(self, row):
        self.file.write(encode(row) + "\n")
        self.file.flush()
        os.fsync(self.file.fileno())

    def _call(self, endpoint, body):
        key = request_key(endpoint, body)
        with self.lock:
            if key in self.cache:
                return self.cache[key]
            if self.cache_only:
                raise CacheMiss(f"required {endpoint} request not in settled ledger; no call made")
            if self.halted or key in self.pending:
                raise BudgetExceeded("unsettled request in ledger; refusing to potentially rebill")
            reserve = reservation(endpoint, body)
            if self.spent + self.reserved + reserve > self.cap:
                raise BudgetExceeded(f"reserving this request would exceed ${self.cap / 10**9:.2f}")
            self._append({"key": key, "reserve": reserve})
            self.pending[key] = reserve
            self.reserved += reserve
        try:
            response = self.transport(endpoint, body)
            model = body["model"]
            cost = charge(model, response["usage"])
            if not 0 <= cost <= reserve:
                raise BudgetExceeded("SubQ usage outside reservation envelope; no further calls")
        except BaseException:
            with self.lock:
                self.halted = True
            raise
        row = {"key": key, "model": model, "cost": cost, "response": response}
        with self.lock:
            self._append(row)
            self.cache[key] = row
            del self.pending[key]
            self.spent += cost
            self.reserved -= reserve
        return row

    def prefetch(self, executor, calls):
        missed = {}
        for endpoint, body in calls:
            key = request_key(endpoint, body)
            if key not in self.cache:
                missed[key] = (endpoint, body)
        running = [executor.submit(self._call, endpoint, body) for endpoint, body in missed.values()]
        for future in running:
            future.result()

    def snap(self, state, instructions, criteria):
        row = self._call("/systemone", snap_body(state, instructions, criteria))
        answer = (row["response"].get("answers") or {}).get("category") or {}
        return answer.get("choice"), answer.get("confidence"), row["cost"] / 10**9

    def savant(self, system, user, schema, max_tokens=SAVANT_MAX_TOKENS):
        row = self._call("/chat/completions", savant_body(system, user, schema, max_tokens))
        try:
            data = json.loads(row["response"]["choices"][0]["message"]["content"])
        except (KeyError, IndexError, TypeError, ValueError):
            data = None
        return data, row["cost"] / 10**9
