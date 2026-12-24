"""One answer per database, kept and refreshed behind the callers' backs (corruption.flags, keyflags.flags, nodeids.info).

These are read for every radio on every upload, alert check and page, and working one out reads the whole log. When
the kept answer expired, everyone used to wait for the next one: on a busy desk that held uploads from other stations
for over 30 s, 68 times in a week. Now an answer older than max_age_s is still returned at once, and one background
thread works out the next. Callers wait only when there's nothing usable: the first time, when the answer is over
STALE_S old (nobody asked for a while), or when they ask for a fresh one (max_age=0).
"""
import logging
import sqlite3
import threading
import time

log = logging.getLogger("meshdash")

STALE_S = 900   # never hand out an answer older than this


class KeptCache:
    def __init__(self, name, compute, empty, max_age_s):
        """compute(db_path) -> the answer; empty() -> the answer while the database can't be read yet."""
        self.name, self.compute, self.empty, self.max_age_s = name, compute, empty, max_age_s
        self._lock = threading.Lock()   # guards the dicts below; never held while computing
        self._kept = {}                 # db path -> (computed_at, answer)
        self._computing = {}            # db path -> a lock: one computation at a time
        self._refreshing = set()        # db paths a background thread is working on
        self._retry_at = {}             # db path -> no background try before this (the last one failed)

    def get(self, db_path, max_age=None):
        key = str(db_path)
        max_age = self.max_age_s if max_age is None else max_age
        with self._lock:
            hit = self._kept.get(key)
            age = time.time() - hit[0] if hit else None
            if hit and age < max_age:
                return hit[1]
            if hit and max_age > 0 and age < max(STALE_S, max_age):
                if key not in self._refreshing and time.time() >= self._retry_at.get(key, 0):
                    self._refreshing.add(key)
                    threading.Thread(target=self._refresh, args=(key, max_age), daemon=True,
                                     name=f"refresh {self.name}").start()
                return hit[1]
        return self._work_out(key, max_age)

    def clear(self):
        with self._lock:
            self._kept.clear()
            self._retry_at.clear()

    def _work_out(self, key, max_age, keep_old=False):
        with self._lock:
            computing = self._computing.setdefault(key, threading.Lock())
        with computing:   # one caller works it out, the rest wait for it
            with self._lock:
                hit = self._kept.get(key)
                if hit and time.time() - hit[0] < max_age:
                    return hit[1]
            try:
                answer = self.compute(key)
            except sqlite3.Error:
                if keep_old:
                    raise
                answer = self.empty()
            with self._lock:
                self._kept[key] = (time.time(), answer)
                self._retry_at.pop(key, None)
            return answer

    def _refresh(self, key, max_age):
        try:
            self._work_out(key, max_age, keep_old=True)
        except Exception as e:  # noqa: BLE001 - the last answer stays; tried again in a while
            log.warning("refreshing %s failed, keeping the last answer: %s", self.name, e)
            with self._lock:
                self._retry_at[key] = time.time() + self.max_age_s
        finally:
            with self._lock:
                self._refreshing.discard(key)
