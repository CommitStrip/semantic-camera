"""Small bounded retry ledger; reads refresh recency."""
from collections import OrderedDict


class LRUCounter(OrderedDict):
    def __init__(self, maxsize=1024):
        super().__init__()
        self.maxsize = max(1, int(maxsize))

    def get(self, key, default=None):
        if key in self:
            self.move_to_end(key)
        return super().get(key, default)

    def __setitem__(self, key, value):
        super().__setitem__(key, value)
        self.move_to_end(key)
        while len(self) > self.maxsize:
            self.popitem(last=False)
