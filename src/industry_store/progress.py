import json
from collections import deque
from time import monotonic


class ImportProgress:
    """Make live counters readable without using the database's writer transaction."""
    def __init__(self, path, callback=None):
        self.path = path
        self.callback = callback
        self.samples = deque(maxlen=5)

    def start(self, phase, unit=None, total=None):
        self.phase, self.unit, self.total = phase, unit, total
        self.processed = 0
        self.samples.clear()
        self.previous = monotonic()
        self.flush()

    def advance(self, amount=1):
        clock = monotonic()
        if self.total is not None:
            self.samples.append(clock - self.previous)
        self.previous = clock
        self.processed += amount
        if (self.total is not None and self.processed <= 2) or clock - self.saved_at >= 0.1:
            self.flush()

    def flush(self):
        eta = reason = None
        if self.total is None:
            reason = "Общий объём пока неизвестен."
        elif self.processed >= self.total:
            reason = "Ожидаем фиксацию результата."
        elif len(self.samples) < 2:
            reason = "Оцениваем время."
        else:
            eta = (self.total - self.processed) * sum(self.samples) / len(self.samples)
        temporary = self.path.with_suffix(".tmp")
        snapshot = {
            "phase": self.phase, "unit": self.unit, "total": self.total,
            "processed": self.processed, "eta_seconds": eta, "eta_reason": reason,
        }
        temporary.write_text(json.dumps(snapshot, ensure_ascii=False), encoding="utf-8")
        temporary.replace(self.path)
        self.saved_at = monotonic()
        if self.callback is not None:
            self.callback(snapshot)
