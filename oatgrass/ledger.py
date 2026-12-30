"""Per-run tally of what a scan spent: API calls, budget units, waiting, search tiers.

Speed under a metered API is only tunable if the run says what it spent. Nothing
here does I/O or affects a request; every method is cheap and cannot raise into
the caller's work. One shared instance, reset at the start of each scan.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field


@dataclass
class _ActionTally:
    calls: int = 0
    units: int = 0
    unit_calls: int = 0  # calls whose cost was known
    waited: float = 0.0
    min_cost: int | None = None  # cheapest and dearest charge seen, to tell "N each" from "varies"
    max_cost: int | None = None
    failures: Counter = field(default_factory=Counter)  # attempts that got no usable reply, by kind


class RunLedger:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self._actions: dict[tuple[str, str], _ActionTally] = defaultdict(_ActionTally)
        self._hit_labels: Counter[str] = Counter()
        self._searches_on_hits = 0
        self._searches_on_misses = 0
        self.search_misses = 0
        self._variant_searches = 0
        self._variant_hits = 0
        self._variant_runs = 0
        self._rescued = 0  # albums the tracker search missed but a Discogs name variant found
        self._searches_aborted = 0  # queries sent in an attempt that failed and was retried
        self.policy_skipped = 0
        self._cache_hits: Counter[tuple[str, str]] = Counter()
        self._cache_misses = 0
        # Seconds per budget unit, where the server has shown it
        self._budget_rates: dict[str, float] = {}

    # ---- recording

    def record_wait(self, tracker: str, action: str | None, seconds: float) -> None:
        if seconds > 0:
            self._actions[(tracker.upper(), action or "request")].waited += seconds

    def record_call(self, tracker: str, action: str | None, cost: int | None) -> None:
        tally = self._actions[(tracker.upper(), action or "request")]
        tally.calls += 1
        if cost is not None:
            tally.units += cost
            tally.unit_calls += 1
            tally.min_cost = cost if tally.min_cost is None else min(tally.min_cost, cost)
            tally.max_cost = cost if tally.max_cost is None else max(tally.max_cost, cost)

    def record_failure(self, tracker: str, action: str | None, kind: str) -> None:
        """An attempt that got no usable reply (timeout, HTTP error, rate limit).

        Not a completed call, so it is kept apart from ``calls``. It may or may not
        have been charged: the tracker is the authority on that, not this tally.
        """
        self._actions[(tracker.upper(), action or "request")].failures[kind] += 1

    def record_budget_rate(self, tracker: str, capacity: int, window_seconds: float) -> None:
        """The server's budget: ``capacity`` units every ``window_seconds``."""
        self._budget_rates[tracker.upper()] = window_seconds / capacity

    def record_aborted_searches(self, searches: int) -> None:
        """Queries a search sent before its attempt failed; the caller retries the whole search."""
        self._searches_aborted += max(0, searches)

    def record_search(self, *, label: str | None, searches: int, variant: bool = False) -> None:
        """One finished ``search_with_tiers``: ``label`` names the query that hit, None for a miss.

        ``variant`` marks a Discogs artist-name retry, which belongs to an album
        already counted, so it is tallied on its own line.
        """
        if variant:
            self._variant_runs += 1
            self._variant_searches += searches
            if label is not None:
                self._variant_hits += 1
                # The primary search of this album was already counted as not found.
                if self.search_misses > 0:
                    self.search_misses -= 1
                    self._rescued += 1
            return
        if label is None:
            self.search_misses += 1
            self._searches_on_misses += searches
        else:
            self._hit_labels[label] += 1
            self._searches_on_hits += searches

    def record_cache(self, tracker: str, action: str | None, *, hit: bool) -> None:
        """A cacheable request: answered from the cache (a hit) or sent to the tracker (a miss)."""
        if hit:
            self._cache_hits[(tracker.upper(), action or "request")] += 1
        else:
            self._cache_misses += 1

    def record_policy_skip(self) -> None:
        self.policy_skipped += 1

    # ---- reporting

    def summary_lines(self) -> list[str]:
        """Plain lines for the end of a run, empty when nothing happened."""
        lines: list[str] = []
        trackers = sorted({name for name, _a in self._actions})
        for name in trackers:
            parts = sorted((a, t) for (n, a), t in self._actions.items() if n == name)
            calls = sum(t.calls for _a, t in parts)
            waited = sum(t.waited for _a, t in parts)
            units = sum(t.units for _a, t in parts)
            budgeted = any(t.unit_calls for _a, t in parts)
            head = f"{name}: {calls} API call{'s' if calls != 1 else ''}"
            if budgeted:
                head += f", {units:,} budget units"
                if (rate := self._budget_rates.get(name)) is not None:
                    head += f" (about {units * rate:.0f}s of budget)"
            head += f", {_fmt_seconds(waited)} spent waiting for rate limits"
            lines.append(head)
            detail = []
            for action, tally in parts:
                text = f"{action} x{tally.calls}"
                if tally.unit_calls:
                    if tally.min_cost == tally.max_cost:
                        text += f" ({tally.min_cost:,} each)"
                    else:  # costs differ between calls, so an average would mislead
                        text += f" ({tally.units:,} units, {tally.min_cost:,}-{tally.max_cost:,} each)"
                    if tally.unit_calls < tally.calls:
                        text += f", cost known for {tally.unit_calls}"
                detail.append(text)
            lines.append("   " + ", ".join(detail))
            failed = Counter()
            for _a, t in parts:
                failed.update(t.failures)
            if failed:
                kinds = ", ".join(f"{kind} {n}" for kind, n in sorted(failed.items()))
                lines.append(f"   {sum(failed.values())} attempt{'s' if sum(failed.values()) != 1 else ''} got no usable reply ({kinds}); not counted as calls above")
        hits = sum(self._hit_labels.values()) + self._rescued  # a rescued album is found, just late
        searched = hits + self.search_misses
        if searched:
            by_label = "; ".join(f"{label}: {count}" for label, count in sorted(self._hit_labels.items()))
            lines.append(
                f"Searches: {searched} album{'s' if searched != 1 else ''} searched, {hits} found"
                + (f" ({by_label})" if by_label else "")
                + (f", {self._rescued} of them only after a Discogs name variant" if self._rescued else "")
                + f", {self.search_misses} not found"
            )
            total = self._searches_on_hits + self._searches_on_misses
            lines.append(
                f"   {total} search {'query' if total == 1 else 'queries'} in all (answers reused from the cache included): "
                f"{self._searches_on_hits} to find matches, "
                f"{self._searches_on_misses} on albums that were not found"
            )
            if self._searches_aborted:
                lines.append(f"   plus {self._searches_aborted} queries in attempts that failed and were retried")
        if self._variant_runs:
            lines.append(
                f"   Discogs name variants: {self._variant_runs} tried ({self._variant_searches} tracker searches), "
                f"{self._variant_hits} found a match"
            )
        if self._cache_hits:
            total = sum(self._cache_hits.values())
            detail = ", ".join(f"{t} {a} x{n}" for (t, a), n in sorted(self._cache_hits.items()))
            lines.append(
                f"Cache: {total} answer{'s' if total != 1 else ''} reused without calling a tracker ({detail}); "
                f"{self._cache_misses} fetched"
            )
        if self.policy_skipped:
            lines.append(f"Policy skipped {self.policy_skipped} album{'s' if self.policy_skipped != 1 else ''} without searching")
        return lines


def _fmt_seconds(seconds: float) -> str:
    seconds = max(0.0, seconds)
    if seconds < 60:
        return f"{seconds:.0f}s"
    minutes, rest = divmod(int(round(seconds)), 60)
    return f"{minutes}m {rest:02d}s"


# The one shared ledger. The tracker client and the search write to it; the run's
# end reads it.
ledger = RunLedger()
