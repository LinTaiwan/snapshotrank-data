#!/usr/bin/env python3
"""SnapshotRank 排名收集器。

每 2 小時左右跑一次，把 App Store 各國排行榜存成精簡的文字檔，只保留最近 N 天（預設 30）。
長期歷史由手機 App 自己保存，伺服器這邊只當作「最近幾天的緩衝」。

資料來源（都是 Apple 公開的）：
- App Store 官網排行榜頁（apps.apple.com/{cc}/{iphone|mac}/charts/{genre}）：
  頁面內嵌的資料有免費、付費各前 200 名。iPhone 和 Mac 的總榜（genre 36）、分類榜都用這個
- iPhone 營收榜：官方 RSS feed（itunes.apple.com/{cc}/rss/topgrossingapplications），前 100 名

用法（GitHub Actions 會分成好幾台機器同時跑，每台負責一部分國家）：
    python collect.py collect --shard 0 --shards 8 --partial parts/0.json
    python collect.py publish parts/*.json --out site

輸出（out 目錄）：
    manifest.json
    days/2026-11-14/iphone-free.txt        總榜
    days/2026-11-14/6002-iphone-free.txt   分類榜（6002 = 工具程式）
    days/2026-11-14/mac-free.txt           Mac 總榜（官網的 genre 36）
    days/2026-11-14/6002-mac-free.txt
每個 .txt 一行一個國家：「國碼 第1名ID 第2名ID ...」，名次就是排列順序（舊格式，只留 14 天）。
    days/2026-11-14/apps/00.txt … ff.txt   依 App ID 分包（App 現在讀這個，見 write_shards）
    days/2026-11-14/coverage.txt           每個榜抓到了哪些國家
    best/2026-11-14/apps/00.txt … ff.txt   最新兩天「到目前為止的當天最佳」，還沒放進 days/（見 update_best）

days/ 裡每天存的是：最新兩天＝當天最後一次收集的名次；更舊的日子＝當天最佳名次。

只用標準函式庫，GitHub Actions 不用另外安裝套件。
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import datetime as dt
import gzip
import json
import os
import random
import re
import shutil
import sys
import threading
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from config import COUNTRIES, IPHONE_GENRES, MAC_GENRES  # noqa: E402

UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Safari/605.1.15"
MANIFEST_VERSION = 1
SHARDS = 256  # 分包數。App 用「App ID % 256」找檔案，改了舊版 App 會找錯檔，不要動

# 最新幾天存「最後一筆」。今天那份是 App 的「目前名次」，▲▼ 是今天跟昨天比，
# 這兩天存最佳的話兩個都會不準；更舊的日子換成當天最佳
LAST_DAYS = 2
# 換檔之後至少隔多久才改 manifest 的 fetchedAt（叫手機重抓）。GitHub 的檔案快取 5 分鐘，而且不看網址的 ?v=，
# 太早叫手機來抓會拿到換檔前的舊檔，之後也不會再重抓
ANNOUNCE_AFTER = 15 * 60


class RateGate:
    """同一個主機的所有執行緒共用，自動調整速度：
    - 每個請求之間至少隔 interval 秒（全部執行緒加起來的速度上限）
    - 被 Apple 限流（403／429）：暫停一下，間隔拉長 1.5 倍
    - 順利的請求：間隔慢慢縮回原本的速度
    """

    def __init__(self, interval: float, max_interval: float = 4.0) -> None:
        self._lock = threading.Lock()
        self._next_at = 0.0
        self.base = interval
        self.interval = interval
        self.max_interval = max_interval
        self.hits = 0  # 被限流幾次

    def wait(self) -> None:
        while True:
            with self._lock:
                now = time.monotonic()
                if now >= self._next_at:
                    self._next_at = now + self.interval
                    return
                delay = self._next_at - now
            time.sleep(min(delay, 5))

    def ok(self) -> None:
        with self._lock:
            self.interval = max(self.base, self.interval * 0.97)

    def throttled(self, pause: float) -> None:
        with self._lock:
            self.hits += 1
            self.interval = min(self.interval * 1.5, self.max_interval)
            self._next_at = max(self._next_at, time.monotonic() + pause)


def http_get(url: str, gate: RateGate, timeout: float = 30, tries: int = 6) -> bytes | None:
    for attempt in range(tries):
        gate.wait()
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": UA, "Accept-Language": "en-US", "Accept-Encoding": "gzip"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                body = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
            gate.ok()
            return body
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None  # 這個國家沒有這個榜：不用重試
            if e.code in (403, 429):
                # Apple 限流時回 403 或 429：這個請求等久一點再試，整體也放慢一點
                gate.throttled(3)
                time.sleep(2 * 2 ** attempt + random.random() * 2)
            else:
                time.sleep(2 * (attempt + 1) + random.random())
        except Exception:
            time.sleep(2 * (attempt + 1) + random.random())
    return None


# ---------- iPhone：官方 RSS ----------

def rss_url(cc: str, chart: str, genre: str | None) -> str:
    feed = {"free": "topfreeapplications", "paid": "toppaidapplications", "grossing": "topgrossingapplications"}[chart]
    g = f"/genre={genre}" if genre else ""
    return f"https://itunes.apple.com/{cc}/rss/{feed}/limit=100{g}/json"


def parse_rss(body: bytes) -> list[str] | None:
    try:
        d = json.loads(body.decode("utf-8"), strict=False)
    except Exception:
        return None
    entries = d.get("feed", {}).get("entry", [])
    if isinstance(entries, dict):
        entries = [entries]
    ids = []
    for e in entries:
        try:
            ids.append(str(e["id"]["attributes"]["im:id"]))
        except (KeyError, TypeError):
            continue
    return ids


# ---------- Mac：官網排行榜頁 ----------

SERVER_DATA = re.compile(rb'<script type="application/json" id="serialized-server-data">(.*?)</script>', re.S)


def page_url(cc: str, platform: str, genre: str) -> str:
    return f"https://apps.apple.com/{cc}/{platform}/charts/{genre}?chart=top-free"


def parse_chart_page(body: bytes) -> dict[str, list[str]] | None:
    """回傳 {"free": [...], "paid": [...]}，各最多 200 個。"""
    m = SERVER_DATA.search(body)
    if not m:
        return None
    try:
        d = json.loads(m.group(1).decode("utf-8"))
        segments = d["data"][0]["data"]["segments"]
    except Exception:
        return None
    out: dict[str, list[str]] = {}
    for seg in segments:
        chart = seg.get("chart")  # "top-free" / "top-paid"
        kind = {"top-free": "free", "top-paid": "paid"}.get(chart)
        if not kind:
            continue
        ids: list[str] = []
        try:
            for shelf in seg.get("shelves", []):
                for it in shelf.get("items", []):
                    if it.get("adamId"):
                        ids.append(str(it["adamId"]))
            for it in (seg.get("nextPage") or {}).get("remainingContent", []):
                if it.get("id"):
                    ids.append(str(it["id"]))
        except Exception:
            continue
        # 去重但保留順序
        seen: set[str] = set()
        out[kind] = [i for i in ids if not (i in seen or seen.add(i))]
    return out or None


# ---------- 收集（一個分片） ----------

def shard_countries(shard: int, shards: int) -> list[str]:
    return [cc for i, cc in enumerate(COUNTRIES) if i % shards == shard]


def collect(countries: list[str], ig: list[str], mg: list[str], rss_workers: int, web_workers: int) -> dict:
    """抓這些國家的全部榜單，回傳 {"results": {key: {cc: [ids]}}, "stats": {...}, "fetchedAt": ...}"""
    rss_gate = RateGate(0.5)    # iPhone 營收榜 RSS
    web_gate = RateGate(0.35)   # 官網排行榜頁：每台機器每秒最多約 3 頁
    results: dict[str, dict[str, list[str]]] = {}
    lock = threading.Lock()
    stats = {"rss_ok": 0, "rss_fail": 0, "web_ok": 0, "web_fail": 0}

    def put(key: str, cc: str, ids: list[str]) -> None:
        if ids:
            with lock:
                results.setdefault(key, {})[cc] = ids

    def rss_job(cc: str, chart: str, genre: str | None) -> None:
        body = http_get(rss_url(cc, chart, genre), rss_gate)
        ids = parse_rss(body) if body else None
        with lock:
            stats["rss_ok" if ids is not None else "rss_fail"] += 1
        if ids:
            put((f"{genre}-" if genre else "") + f"iphone-{chart}", cc, ids)

    def web_job(cc: str, platform: str, genre: str) -> None:
        body = http_get(page_url(cc, platform, genre), web_gate)
        parsed = parse_chart_page(body) if body else None
        with lock:
            stats["web_ok" if parsed is not None else "web_fail"] += 1
        for kind, ids in (parsed or {}).items():
            put(("" if genre == "36" else f"{genre}-") + f"{platform}-{kind}", cc, ids)

    # 官網排行榜頁：iPhone、Mac 的總榜（36）和分類榜，一頁同時有免費和付費前 200 名
    web_jobs = [(cc, "iphone", g) for cc in countries for g in ["36"] + ig]
    web_jobs += [(cc, "mac", g) for cc in countries for g in mg]
    # 官網沒有營收榜：iPhone 營收總榜用 RSS（前 100 名）
    rss_jobs = [(cc, "grossing", None) for cc in countries]
    print(f"countries={len(countries)} rss={len(rss_jobs)} web={len(web_jobs)}", flush=True)

    def run(jobs, fn, workers, label):
        t0 = time.time()
        with cf.ThreadPoolExecutor(workers) as ex:
            futs = [ex.submit(fn, *j) for j in jobs]
            for i, f in enumerate(cf.as_completed(futs), 1):
                f.result()
                if i % 250 == 0 or i == len(futs):
                    print(f"  {label} {i}/{len(futs)} {time.time() - t0:.0f}s", flush=True)

    t0 = time.time()
    # RSS 和官網是不同主機，同時跑
    with cf.ThreadPoolExecutor(2) as outer:
        a = outer.submit(run, rss_jobs, rss_job, rss_workers, "rss")
        b = outer.submit(run, web_jobs, web_job, web_workers, "web")
        a.result()
        b.result()
    stats["throttled_rss"] = rss_gate.hits
    stats["throttled_web"] = web_gate.hits
    stats["seconds"] = round(time.time() - t0)
    print(f"collected in {stats['seconds']}s  stats={stats}", flush=True)
    return {
        "fetchedAt": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "results": results,
        "stats": stats,
    }


# ---------- 發佈（合併分片、寫檔、只留最近 N 天） ----------

def legacy_files(day_dir: str) -> list[str]:
    """這天還在的舊格式檔案（每個榜一個 .txt，不含 coverage.txt 和 apps/）"""
    return sorted(f[:-4] for f in os.listdir(day_dir) if f.endswith(".txt") and f != "coverage.txt")


def ranked(ids: list[str]) -> list[tuple[str, int]]:
    """一份榜 → [(App ID, 名次)]。不是數字的項目（補位的 "-"）略過；同一份榜裡重複出現只算最前面那次"""
    out: list[tuple[str, int]] = []
    seen: set[str] = set()
    for i, app in enumerate(ids):
        if app.isdigit() and app not in seen:
            seen.add(app)
            out.append((app, i + 1))
    return out


def write_shards(day_dir: str, results: dict[str, dict[str, list[str]]]) -> None:
    """依 App ID 分包：同一個 App 在所有國家、所有榜的名次寫在同一行，
    依「App ID 除以 SHARDS 的餘數」分成 SHARDS 個小檔。手機只要下載自己追蹤的 App 所在的那一包。

    apps/3f.txt   一行一個 App：「AppID<TAB>榜=國:名次,國:名次<TAB>榜=…」
    coverage.txt  這次每個榜抓到了哪些國家：「榜 國 國 …」。App 要靠它分辨
                  「這個國家這個榜查過、沒上榜」和「這個國家這個榜根本沒抓到」
    """
    buckets: list[dict[str, dict[str, list[str]]]] = [dict() for _ in range(SHARDS)]
    coverage: list[str] = []
    for key, by_cc in sorted(results.items()):
        ccs = []
        for cc, ids in sorted(by_cc.items()):
            if not ids:
                continue
            ccs.append(cc)
            for app, rank in ranked(ids):
                buckets[int(app) % SHARDS].setdefault(app, {}).setdefault(key, []).append(f"{cc}:{rank}")
        if ccs:
            coverage.append(key + " " + " ".join(ccs))
    apps_dir = os.path.join(day_dir, "apps")
    os.makedirs(apps_dir)
    for n, bucket in enumerate(buckets):
        lines = [
            app + "\t" + "\t".join(f"{k}={','.join(v)}" for k, v in sorted(keys.items()))
            for app, keys in sorted(bucket.items(), key=lambda kv: int(kv[0]))
        ]
        with open(os.path.join(apps_dir, f"{n:02x}.txt"), "w") as f:
            f.write("\n".join(lines) + ("\n" if lines else ""))
    with open(os.path.join(day_dir, "coverage.txt"), "w") as f:
        f.write("\n".join(coverage) + "\n")


def read_day(day_dir: str) -> dict[str, dict[str, list[str]]]:
    """把已經發布的某一天讀回來（從 apps/ 分包和 coverage.txt 還原成 榜 → 國 → App 名單）。
    名單裡沒有對應 App 的名次（重複或不是數字的項目）用 "-" 補位，名次才不會跑掉。"""
    results: dict[str, dict[str, list[str]]] = {}
    cov_path = os.path.join(day_dir, "coverage.txt")
    apps_dir = os.path.join(day_dir, "apps")
    if not os.path.exists(cov_path) or not os.path.isdir(apps_dir):
        return results
    covered: dict[str, set[str]] = {}
    for line in open(cov_path):
        parts = line.split()
        if parts:
            covered[parts[0]] = set(parts[1:])
    ranks: dict[str, dict[str, dict[int, str]]] = {}
    for name in os.listdir(apps_dir):
        for line in open(os.path.join(apps_dir, name)):
            fields = line.rstrip("\n").split("\t")
            if len(fields) < 2:
                continue
            app = fields[0]
            for field in fields[1:]:
                key, _, entries = field.partition("=")
                for entry in entries.split(","):
                    cc, _, r = entry.partition(":")
                    if cc and r.isdigit():
                        ranks.setdefault(key, {}).setdefault(cc, {})[int(r)] = app
    for key, ccs in covered.items():
        for cc in ccs:
            by_rank = ranks.get(key, {}).get(cc, {})
            if by_rank:
                results.setdefault(key, {})[cc] = [by_rank.get(i, "-") for i in range(1, max(by_rank) + 1)]
    return results


# ---------- 當天最佳 ----------
# 每次收集把每個 App 在每國每榜的最好名次累積在 best/<日期>/（格式跟 days/ 一樣，但 manifest 不列，App 不會讀）。
# 一天過了 LAST_DAYS 天之後，用它換掉 days/<日期>/ 的內容，再把 best/<日期>/ 刪掉。
# 不能用 read_day 還原：最佳名次會有兩個 App 同名次，read_day 是用名次找 App，會蓋掉一個。

Ranks = dict[str, dict[str, dict[str, int]]]  # App → 榜 → 國 → 名次


def read_shard(path: str) -> Ranks:
    out: Ranks = {}
    if not os.path.exists(path):
        return out
    with open(path) as f:
        for line in f:
            app, *fields = line.rstrip("\n").split("\t")
            for field in fields:
                key, _, entries = field.partition("=")
                for entry in entries.split(","):
                    cc, _, r = entry.partition(":")
                    if cc and r.isdigit():
                        out.setdefault(app, {}).setdefault(key, {})[cc] = int(r)
    return out


def read_coverage(path: str) -> dict[str, set[str]]:
    if not os.path.exists(path):
        return {}
    with open(path) as f:
        rows = [line.split() for line in f]
    return {r[0]: set(r[1:]) for r in rows if r}


def merge_min(dst: str, srcs: list[str]) -> int:
    """把幾個資料夾（apps/ ＋ coverage.txt）合成一份：每個 App 每國每榜取最小的名次，coverage 取聯集。
    dst 必須是新的資料夾。回傳名次筆數"""
    os.makedirs(os.path.join(dst, "apps"))
    total = 0
    for n in range(SHARDS):
        name = os.path.join("apps", f"{n:02x}.txt")
        merged: Ranks = {}
        for src in srcs:
            for app, keys in read_shard(os.path.join(src, name)).items():
                mine = merged.setdefault(app, {})
                for key, by_cc in keys.items():
                    slot = mine.setdefault(key, {})
                    for cc, r in by_cc.items():
                        if r < slot.get(cc, r + 1):
                            slot[cc] = r
        lines = []
        for app, keys in sorted(merged.items(), key=lambda kv: int(kv[0])):
            total += sum(len(v) for v in keys.values())
            lines.append(app + "\t" + "\t".join(
                f"{k}=" + ",".join(f"{cc}:{r}" for cc, r in sorted(v.items())) for k, v in sorted(keys.items())))
        with open(os.path.join(dst, name), "w") as f:
            f.write("\n".join(lines) + ("\n" if lines else ""))
    coverage: dict[str, set[str]] = {}
    for src in srcs:
        for key, ccs in read_coverage(os.path.join(src, "coverage.txt")).items():
            coverage.setdefault(key, set()).update(ccs)
    with open(os.path.join(dst, "coverage.txt"), "w") as f:
        f.write("\n".join(k + " " + " ".join(sorted(v)) for k, v in sorted(coverage.items())) + "\n")
    return total


def count_entries(day_dir: str) -> int:
    return sum(len(v) for n in range(SHARDS)
               for keys in read_shard(os.path.join(day_dir, "apps", f"{n:02x}.txt")).values() for v in keys.values())


def update_best(out: str, day: str, results: dict[str, dict[str, list[str]]]) -> None:
    """把這次收集的名次併進 best/<day>/。要在 days/<day>/ 被這次的結果換掉之前呼叫：
    還沒有 best/<day>/ 時（剛上線、或上次沒寫成功），先拿 days/<day>/ 裡前一次的名次當起點"""
    root = os.path.join(out, "best")
    best_dir, tmp, run_dir = (os.path.join(root, x) for x in (day, ".merged", ".run"))
    for d in (tmp, run_dir):
        shutil.rmtree(d, ignore_errors=True)
    os.makedirs(run_dir)
    write_shards(run_dir, results)
    earlier = best_dir if os.path.isdir(best_dir) else os.path.join(out, "days", day)
    total = merge_min(tmp, [d for d in (earlier, run_dir) if os.path.isdir(d)])
    shutil.rmtree(best_dir, ignore_errors=True)
    os.rename(tmp, best_dir)
    shutil.rmtree(run_dir)
    print(f"[{day}] best of day so far: {total} ranks", flush=True)


def finalize_days(out: str, kept: list[str], metas: dict[str, dict], now: dt.datetime) -> None:
    """最新 LAST_DAYS 天以外、還有 best/<日期>/ 的日子：把 days/<日期>/ 換成當天最佳。
    分兩步：這次先換檔案（記下 bestAt），下一次收集（至少隔 ANNOUNCE_AFTER 秒）才改 fetchedAt 讓手機重抓"""
    root = os.path.join(out, "best")
    stamp = "%Y-%m-%dT%H:%M:%SZ"

    # 第二步：上次換好檔案的日子，現在才通知手機
    for day in kept[:-LAST_DAYS]:
        meta = metas.get(day)
        if not meta or meta.get("best") or "bestAt" not in meta:
            continue
        swapped = dt.datetime.strptime(meta["bestAt"], stamp).replace(tzinfo=dt.timezone.utc)
        if (now - swapped).total_seconds() < ANNOUNCE_AFTER:
            continue
        # 手機看到 fetchedAt 變了就會重抓，並用它當這筆名次的時間。記在最後一筆的前 1 分鐘：
        # 不會排在最後一筆後面被當成比較新的名次，換算成各地時間也還是跟原本同一天
        last = dt.datetime.strptime(meta["fetchedAt"], stamp)
        moved = last - dt.timedelta(seconds=60)
        if moved.strftime("%Y-%m-%d") != day:
            moved = last + dt.timedelta(seconds=60)
        meta["fetchedAt"] = moved.strftime(stamp)
        meta["best"] = True
        print(f"[{day}] best of day announced ({meta['fetchedAt']})", flush=True)

    # 第一步：換檔案。某一天失敗就留著最後一筆、下次再試，不影響其他天
    if not os.path.isdir(root):
        return
    for day in sorted(os.listdir(root)):
        best_dir = os.path.join(root, day)
        if day in kept[-LAST_DAYS:]:
            continue
        if day in kept and day in metas:
            try:
                before, total = replace_with_best(os.path.join(out, "days", day), best_dir, root)
                metas[day]["bestAt"] = now.strftime(stamp)
                print(f"[{day}] replaced with best of day: {before} -> {total} ranks", flush=True)
            except Exception as e:
                print(f"::warning::{day} not replaced with best of day: {e!r}", flush=True)
                if day in kept[-LAST_DAYS - 3:]:
                    continue  # 再試幾天；一直失敗就放棄，不要讓 best/ 越積越多
        shutil.rmtree(best_dir)  # 換好了、過期的日子，或是上次沒清掉的暫存資料夾


def replace_with_best(day_dir: str, best_dir: str, root: str) -> tuple[int, int]:
    """把一天的 apps/ 和 coverage.txt 換成當天最佳。檢查過才換，中途失敗會換回來。回傳（原本幾筆, 換完幾筆）"""
    tmp, old, apps = os.path.join(root, ".final"), os.path.join(root, ".old"), os.path.join(day_dir, "apps")
    for d in (tmp, old):
        shutil.rmtree(d, ignore_errors=True)
    try:
        before = count_entries(day_dir)
        total = merge_min(tmp, [day_dir, best_dir])
        old_cov, new_cov = (read_coverage(os.path.join(d, "coverage.txt")) for d in (day_dir, tmp))
        # 最佳一定包含原本的每一筆；少了就是哪裡讀錯，寧可留著最後一筆
        if not before or total < before or any(not ccs <= new_cov.get(k, set()) for k, ccs in old_cov.items()):
            raise RuntimeError(f"best has {total} ranks, last has {before}")
        os.rename(apps, old)
        os.rename(os.path.join(tmp, "apps"), apps)
        os.replace(os.path.join(tmp, "coverage.txt"), os.path.join(day_dir, "coverage.txt"))
        return before, total
    except Exception:
        if os.path.isdir(old):
            shutil.rmtree(apps, ignore_errors=True)
            os.rename(old, apps)
        raise
    finally:
        for d in (tmp, old):
            shutil.rmtree(d, ignore_errors=True)


def publish(partials: list[dict], out: str, keep_days: int, legacy_days: int = 14, now: dt.datetime | None = None) -> int:
    now = now or dt.datetime.now(dt.timezone.utc)
    results: dict[str, dict[str, list[str]]] = {}
    stats: dict[str, int] = {}
    fetched = max(p["fetchedAt"] for p in partials)
    for p in partials:
        for key, by_cc in p["results"].items():
            results.setdefault(key, {}).update(by_cc)
        for k, v in p["stats"].items():
            stats[k] = max(stats.get(k, 0), v) if k == "seconds" else stats.get(k, 0) + v
    day = fetched[:10]

    total = stats.get("rss_ok", 0) + stats.get("rss_fail", 0) + stats.get("web_ok", 0) + stats.get("web_fail", 0)
    ok = stats.get("rss_ok", 0) + stats.get("web_ok", 0)
    print(f"[{day}] merged {len(partials)} shard(s): files={len(results)} stats={stats}", flush=True)
    # 大部分都失敗就讓 workflow 標紅，不要用壞資料蓋掉今天
    if not total or ok / total < 0.6:
        print("too many failures, not publishing", file=sys.stderr)
        return 1

    # 當天最佳是附加的：出錯只留警告，不能擋住今天的名次
    try:
        update_best(out, day, results)
    except Exception as e:
        print(f"::warning::best of day not updated: {e!r}", flush=True)

    days_root = os.path.join(out, "days")
    day_dir = os.path.join(days_root, day)
    if os.path.isdir(day_dir):
        # 同一天重跑：這次有抓到的榜用新的；這次沒抓到（被 Apple 擋掉）的榜和國家，
        # 保留當天前一次的結果，不要因為這次失敗就把早上抓到的資料蓋掉
        kept_from_earlier = 0
        for key, by_cc in read_day(day_dir).items():
            for cc, ids in by_cc.items():
                if cc not in results.get(key, {}):
                    results.setdefault(key, {})[cc] = ids
                    kept_from_earlier += 1
        if kept_from_earlier:
            stats["kept_from_earlier"] = kept_from_earlier
            print(f"[{day}] kept {kept_from_earlier} chart(s) from the earlier run today", flush=True)
        shutil.rmtree(day_dir)
    os.makedirs(day_dir)
    for key, by_cc in sorted(results.items()):
        lines = [f"{cc} " + " ".join(ids) for cc, ids in sorted(by_cc.items())]
        with open(os.path.join(day_dir, key + ".txt"), "w") as f:
            f.write("\n".join(lines) + "\n")

    write_shards(day_dir, results)

    all_days = sorted(d for d in os.listdir(days_root) if re.fullmatch(r"\d{4}-\d{2}-\d{2}", d))
    for old in all_days[:-keep_days]:
        shutil.rmtree(os.path.join(days_root, old))
    kept = all_days[-keep_days:]
    # 舊格式（每個榜一個大檔）只留最近 legacy_days 天，給還沒更新的 App 用；更舊的日子只留分包
    legacy_pruned: set[str] = set()
    for d in (kept[:-legacy_days] if legacy_days > 0 else kept):
        ddir = os.path.join(days_root, d)
        if not os.path.isdir(os.path.join(ddir, "apps")):
            shutil.rmtree(ddir)  # 分包上線前的日子：沒有分包，大檔又過期，整天拿掉
            continue
        for f in legacy_files(ddir):
            os.remove(os.path.join(ddir, f + ".txt"))
        legacy_pruned.add(d)
    kept = [d for d in kept if os.path.isdir(os.path.join(days_root, d))]

    mpath = os.path.join(out, "manifest.json")
    old_days: dict[str, dict] = {}
    if os.path.exists(mpath):
        try:
            for d in json.load(open(mpath)).get("days", []):
                old_days[d["date"]] = d
        except Exception:
            pass
    old_days[day] = {"date": day, "fetchedAt": fetched, "files": sorted(results.keys()), "stats": stats}
    try:
        finalize_days(out, kept, old_days, now)
    except Exception as e:
        print(f"::warning::best of day not finalized: {e!r}", flush=True)
    days_meta = []
    for d in kept:
        ddir = os.path.join(days_root, d)
        # 檔案在但 manifest 沒記到：從資料夾補
        meta = old_days.get(d) or {"date": d, "fetchedAt": d + "T00:00:00Z", "stats": {}}
        meta["files"] = legacy_files(ddir)  # 以實際還在的檔案為準（過期的大檔已經刪掉）
        if os.path.isdir(os.path.join(ddir, "apps")):
            meta["shards"] = SHARDS
        else:
            meta.pop("shards", None)
        days_meta.append(meta)
    manifest = {"version": MANIFEST_VERSION, "updatedAt": fetched, "days": days_meta}
    with open(mpath, "w") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=1)
    print(f"published {day}: {len(results)} files, keeping {len(kept)} day(s)", flush=True)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="SnapshotRank 排名收集器")
    sub = ap.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("collect", help="抓一個分片的國家，存成 partial JSON")
    c.add_argument("--shard", type=int, default=0)
    c.add_argument("--shards", type=int, default=1)
    c.add_argument("--partial", required=True, help="輸出的 partial JSON 路徑")
    c.add_argument("--countries", help="只抓這些國家，逗號分隔（測試用，會忽略分片）")
    c.add_argument("--iphone-genres", help="只抓這些 iPhone 分類；'none' 不抓分類")
    c.add_argument("--mac-genres", help="只抓這些 Mac 分類；'none' 不抓 Mac")
    c.add_argument("--rss-workers", type=int, default=4)
    c.add_argument("--web-workers", type=int, default=3)

    p = sub.add_parser("publish", help="合併 partial JSON，寫進資料目錄")
    p.add_argument("partials", nargs="+")
    p.add_argument("--out", required=True)
    p.add_argument("--keep-days", type=int, default=30)
    p.add_argument("--legacy-days", type=int, default=14, help="舊格式（每個榜一個大檔）留幾天；0 = 不留")

    args = ap.parse_args()
    if args.cmd == "collect":
        countries = args.countries.split(",") if args.countries else shard_countries(args.shard, args.shards)
        ig = IPHONE_GENRES if not args.iphone_genres else ([] if args.iphone_genres == "none" else args.iphone_genres.split(","))
        mg = MAC_GENRES if not args.mac_genres else ([] if args.mac_genres == "none" else args.mac_genres.split(","))
        data = collect(countries, ig, mg, args.rss_workers, args.web_workers)
        os.makedirs(os.path.dirname(os.path.abspath(args.partial)), exist_ok=True)
        with open(args.partial, "w") as f:
            json.dump(data, f)
        return 0
    partials = [json.load(open(x)) for x in args.partials]
    return publish(partials, args.out, args.keep_days, args.legacy_days)


if __name__ == "__main__":
    sys.exit(main())
