"""SubQ client with an on-disk response cache and a hard spend cap."""
import hashlib
import json
import os
import threading
import time
from pathlib import Path

import requests

BASE = "https://api.subq.ai/v1"
SAVANT = "subq-savant-1.5"
SNAP = "subq-snap-1.3"
# List prices in $ per token; the December 50% promotion is deliberately ignored.
PRICE = {
    SNAP: {"input": 0.04e-6, "cached": 0.04e-6, "output": 0.0},
    SAVANT: {"input": 0.10e-6, "cached": 0.01e-6, "output": 0.50e-6},
}
SAVANT_MAX_TOKENS = 6000


class BudgetExceeded(RuntimeError):
    pass


def price(model, usage):
    p = PRICE[model]
    if model == SNAP:
        return usage["input_tokens"] * p["input"]
    cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0)
    return ((usage["prompt_tokens"] - cached) * p["input"] + cached * p["cached"]
            + usage["completion_tokens"] * p["output"])


class Client:
    def __init__(self, cache_path, cap=12.0, transport=None):
        self.path = Path(cache_path)
        self.cap = cap
        self.transport = transport or self._http
        self.lock = threading.Lock()
        self.cache = {}
        self.spent = 0.0
        self.reserved = 0.0
        if self.path.exists():
            for line in self.path.read_text().splitlines():
                row = json.loads(line)
                self.cache[row["key"]] = row
                self.spent += row["cost"]

    def _http(self, endpoint, body):
        headers = {"Authorization": "Bearer " + os.environ["SUBQ_API_KEY"]}
        for attempt in range(8):
            try:
                r = requests.post(BASE + endpoint, headers=headers, json=body, timeout=600)
            except requests.RequestException:
                if attempt == 7:
                    raise
                time.sleep(2 ** attempt)
                continue
            if r.status_code == 429 or r.status_code >= 500:
                time.sleep(float(r.headers.get("Retry-After", 2 ** attempt)))
                continue
            if not r.ok:
                raise RuntimeError(f"{r.status_code}: {r.text[:500]}")
            return r.json()
        raise RuntimeError(f"gave up after retries: {r.status_code}: {r.text[:500]}")

    def _call(self, endpoint, model, body, sample, reserve):
        key = hashlib.sha256(json.dumps([endpoint, body, sample], sort_keys=True).encode()).hexdigest()
        with self.lock:
            if key in self.cache:
                return self.cache[key]
            if self.spent + self.reserved + reserve > self.cap:
                raise BudgetExceeded(f"spent ${self.spent:.3f}, cap ${self.cap}")
            self.reserved += reserve
        try:
            start = time.time()
            response = self.transport(endpoint, body)
        finally:
            with self.lock:
                self.reserved -= reserve
        row = {"key": key, "model": model, "usage": response["usage"],
               "cost": price(model, response["usage"]), "seconds": round(time.time() - start, 2),
               "response": response}
        with self.lock:
            self.spent += row["cost"]
            self.cache[key] = row
            with self.path.open("a") as f:
                f.write(json.dumps(row) + "\n")
        return row

    def snap(self, state, instructions, criteria):
        body = {"model": SNAP, "store": False, "state": state,
                "questions": {"category": {"type": "choice", "instructions": instructions,
                                           "criteria": criteria}}}
        row = self._call("/systemone", SNAP, body, 0, reserve=0.001)
        answer = row["response"]["answers"]["category"]
        return {"label": answer["choice"], "conf": answer["confidence"], "cost": row["cost"]}

    def savant(self, system, user, schema, sample=0, max_tokens=SAVANT_MAX_TOKENS):
        """Return (parsed JSON or None when truncated or unparseable, cost)."""
        body = {"model": SAVANT, "reasoning_effort": "low", "max_tokens": max_tokens,
                "messages": [{"role": "system", "content": system},
                             {"role": "user", "content": user}],
                "response_format": {"type": "json_schema", "json_schema": {
                    "name": "answer", "strict": True, "schema": schema}}}
        row = self._call("/chat/completions", SAVANT, body, sample,
                         reserve=max_tokens * PRICE[SAVANT]["output"] + 0.003)
        try:
            data = json.loads(row["response"]["choices"][0]["message"]["content"])
        except (TypeError, ValueError):
            data = None
        return data, row["cost"]


def obj(**properties):
    return {"type": "object", "properties": properties, "required": list(properties),
            "additionalProperties": False}
