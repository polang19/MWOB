"""Aggregate mwob.session.v1 from kcat -C ... -f '%s\\n' or saved JSONL."""
import argparse
from collections import Counter, OrderedDict
import json
import sys


class Stats:
    def __init__(self, window=65536):
        self.window = window
        self.seen = OrderedDict()
        self.totals = Counter()

    def record(self, raw):
        try:
            row = json.loads(raw)
            kind = row["event"]
            sid = row["session"]
            size, duration = row["bytes"], row["duration_ms"]
            if (row["v"] != 1 or kind not in ("opened", "closed")
                    or not isinstance(sid, str) or not 1 <= len(sid) <= 128
                    or any(type(n) is not int or n < 0 for n in (size, duration))
                    or row["reason"] not in ("opened", "eof", "idle", "io_error", "shutdown")):
                raise ValueError()
        except (TypeError, KeyError, ValueError):
            self.totals["invalid"] += 1
            return
        key = (sid, kind)
        if key in self.seen:
            self.totals["duplicates"] += 1
            return
        self.seen[key] = True
        if len(self.seen) > self.window:
            self.seen.popitem(last=False)
        self.totals[kind] += 1
        if kind == "closed":
            self.totals["bytes"] += size
            self.totals["duration_ms"] += duration
            self.totals["closed_" + row["reason"]] += 1

    def report(self):
        result = dict(self.totals)
        if self.totals["closed"]:
            result["avg_duration_ms"] = round(self.totals["duration_ms"] / self.totals["closed"], 2)
        return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--every", type=int, default=100)
    args = parser.parse_args()
    stats = Stats()
    try:
        for i, line in enumerate(sys.stdin, 1):
            stats.record(line)
            if args.every > 0 and not i % args.every:
                print(json.dumps(stats.report()), flush=True)
    except KeyboardInterrupt:
        pass
    print(json.dumps(stats.report()))
