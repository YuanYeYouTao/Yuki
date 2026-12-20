"""Shared prefix-cache cost model for the 2026-12-17 work-context-assembly study.

All experiments measure layouts with this one ruler so that arms stay comparable.
A request is an ordered list of Items. An Item's ``key`` must change whenever
its serialized content changes (a revised receipt, a moved clock, a rewritten
note); ``tokens`` is its token weight. Hypotheses about a provider are explicit
parameters, never hidden defaults:

* ``block``: hits are rounded down to this many tokens. DeepSeek documents 64,
  but every one of 1,089 archived and all live 2026-12-17 Flash readings are
  multiples of 128 (F1); use ``DEEPSEEK_FLASH``.
* ``boundary_only``: True means only prefixes that ended a previous request can
  be read; False means any item boundary inside a previously sent request.
* ``ttl``: seconds an unused prefix survives (None = forever). A hit refreshes it.
* ``lag``: seconds before a sent prefix becomes readable.
* ``rho``: price of a cached token relative to a miss (DeepSeek flash 0.003/0.15).

F1 additions (2026-12-17, all default to the previous behaviour):

* ``siblings``: keep at most this many children per node, evicting the least
  recently used child subtree when a new branch is created (None = unlimited).
* ``lookback``: only the last ``lookback`` item boundaries of each sent request
  are readable, plus items sent with ``mark=True`` (OpenAI implicit lookup
  window; None = every boundary).
* ``marks_only``: hits may only end at items sent with ``mark=True`` (rough
  Gemini model-role-Content rule, uncalibrated).
* ``min_hit``: readings below this many tokens count as zero (OpenAI 1,024).
* ``Item.mark`` (default False): explicit breakpoint / model-role boundary.
* ``lose``: tokens subtracted from the matched prefix before rounding. DeepSeek
  Flash never credits the last full 128-token block before the divergence:
  hit = (floor(LCP/128) - 1) * 128, so ``lose=128`` (F1 round 3: 9/9 shortest-
  prefix probes, all mid-message and lag probes, and the fitted offset of the
  1,082 archived calls; plausible band 100..128).
* Generated tokens are cached: with tools declared (Yuki always declares them)
  the reasoning + message / function_call items sent back verbatim are read on
  the next request. Model this by appending the previous output as Items to the
  sent sequence of a continuation. Dropping the reasoning item, or a no-tools
  request whose template drops reasoning, makes the echoed text unreadable.

DeepSeek matches at token level, so a hit can end inside an item whose leading
tokens are shared (e.g. one JSON message whose late field changed). Item-level
matching is a lower bound there; split such messages into sub-items whose keys
stay equal while their text is equal. Presets at the bottom; see f1/REPORT.md.

``Provider.send`` commits the request as successfully sent. Callers model a
failed request by not calling it. Nothing here predicts live provider state;
the calibration fork decides which parameter set matches recorded usage.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Item:
    key: str
    tokens: int
    mark: bool = False


@dataclass
class _Node:
    tokens: int  # cumulative tokens up to and including this item
    created: float
    used: float
    end: bool = False
    readable: bool = False
    mark: bool = False
    kids: dict[str, _Node] = field(default_factory=dict)


@dataclass
class Usage:
    input: int
    hit: int

    @property
    def miss(self) -> int:
        return self.input - self.hit


class Provider:
    def __init__(
        self,
        *,
        block: int = 64,
        boundary_only: bool = False,
        ttl: float | None = None,
        lag: float = 0.0,
        rho: float = 0.02,
        siblings: int | None = None,
        lookback: int | None = None,
        marks_only: bool = False,
        min_hit: int = 0,
        lose: int = 0,
    ) -> None:
        self.block, self.boundary_only, self.ttl, self.lag, self.rho = (
            block,
            boundary_only,
            ttl,
            lag,
            rho,
        )
        self.siblings, self.lookback, self.marks_only, self.min_hit = (
            siblings,
            lookback,
            marks_only,
            min_hit,
        )
        self.lose = lose
        self.root = _Node(0, float("-inf"), float("-inf"))

    def _alive(self, node: _Node, t: float) -> bool:
        if t - node.created < self.lag:
            return False
        return self.ttl is None or t - node.used <= self.ttl

    def probe(self, items: list[Item], t: float = 0.0) -> Usage:
        """Usage this request would get now, without committing it."""
        node, best = self.root, 0
        for item in items:
            nxt = node.kids.get(item.key)
            if nxt is None or not self._alive(nxt, t):
                break
            node = nxt
            if (
                (not self.boundary_only or node.end)
                and (self.lookback is None or node.readable or node.mark)
                and (not self.marks_only or node.mark)
            ):
                best = node.tokens
        total = sum(i.tokens for i in items)
        hit = max(0, best - self.lose) // self.block * self.block
        return Usage(total, hit if hit >= self.min_hit else 0)

    def send(self, items: list[Item], t: float = 0.0) -> Usage:
        usage = self.probe(items, t)
        node, total, path = self.root, 0, []
        for item in items:
            total += item.tokens
            nxt = node.kids.get(item.key)
            if nxt is None or not self._alive(nxt, t):
                if (
                    nxt is None
                    and self.siblings is not None
                    and len(node.kids) >= self.siblings
                ):
                    del node.kids[min(node.kids, key=lambda k: node.kids[k].used)]
                nxt = node.kids[item.key] = _Node(total, t, t)
            nxt.used = t
            nxt.mark = nxt.mark or item.mark
            node = nxt
            path.append(nxt)
        node.end = True
        for n in path[-self.lookback :] if self.lookback else path:
            n.readable = True
        return usage

    def cost(self, usage: Usage) -> float:
        """Input cost in miss-token units."""
        return usage.miss + self.rho * usage.hit


def lcp_tokens(a: list[Item], b: list[Item]) -> int:
    total = 0
    for x, y in zip(a, b, strict=False):
        if x.key != y.key:
            break
        total += x.tokens
    return total


# Calibrated / documented parameter sets (F1, 2026-12-17). Pass as **kwargs.
# DeepSeek Flash /responses: any token boundary of any earlier request in the
# same account-wide tree, 128-token units, readable at once (even while the
# writer is in flight), >=256 siblings under one node kept (F1 capacity probe),
# no eviction seen within the probed ages. ttl stays None until the long TTL
# probe in f1/ttl.jsonl is analysed; see f1/REPORT.md for the latest reading.
DEEPSEEK_FLASH = dict(block=128, boundary_only=False, lag=0.0, ttl=None, rho=0.02)
# OpenAI Responses (Terra/Astra, #872 2026-12-16, not re-measured): 64/64
# branches kept; implicit lookup reaches only ~20 message boundaries back from
# a request end, explicit breakpoints (mark=True) always readable; 1,024 min.
# rho depends on the route's cached-input price; set it explicitly.
OPENAI_RESPONSES = dict(block=128, lookback=20, min_hit=1024)
# Gemini implicit cache: cross-turn reuse only up to a model-role Content
# (2026-12-03 closed experiment). Mark model-role items; uncalibrated otherwise.
GEMINI_IMPLICIT = dict(block=1, marks_only=True)
