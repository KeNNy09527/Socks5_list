import argparse
from datetime import datetime, timezone, timedelta
import json
import os
import re
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

BASE_RAW = "https://" + "raw." + "githubusercontent" + ".com/"
DEFAULT_CONFIG = {
    "sources": [
        BASE_RAW + "iplocate/free-proxy-list/refs/heads/main/protocols/socks5.txt",
        BASE_RAW + "TheSpeedX/PROXY-List/refs/heads/master/socks5.txt",
        BASE_RAW + "hookzof/socks5_list/master/proxy.txt",
    ],
    "target_count": 100,
    "min_speed_mbps": 1.0,
    "tier_high_mbps": 10.0,
    "tier_mid_mbps": 5.0,
    "connect_timeout_sec": 5.0,
    "speed_test_duration_sec": 2.5,
    "speed_warmup_sec": 0.8,
    "preferred_countries": ["HK", "SG", "JP", "TW", "NL", "DE"],
    "preferred_region_boost": 1.25,
    "max_fail_count": 3,
    "blacklist_days": 7,
    "stale_unbanned_days": 3,
    "output_file": "socks5.txt",
    "jd_output_file": "socks5_jd.txt",
    "report_file": "report.md",
    "vip_file": "vip.txt",
}

MEGA_API_URL = "https://" + "g.api.mega." + "co.nz/cs"
SPEED_TEST_URL = "https://" + "speed." + "cloudflare" + ".com/__down?bytes=40000000"
GEOIP_BATCH_URL = "http://" + "ip-api." + "com/batch?fields=status,countryCode,country,query"
BLACKLIST_FILE = "blacklist.json"

MAX_WORKERS_CHECK = 200
MAX_WORKERS_SPEED = 8
PROXY_REGEX = re.compile(r"^(?:socks5h?://)?(\d{1,3}(?:\.\d{1,3}){3}:\d{1,5})$", re.IGNORECASE)


def load_config(config_path="config.json"):
    cfg = DEFAULT_CONFIG.copy()
    try:
        with open(config_path, "r", encoding="utf-8") as f:
            raw_text = f.read()
        cleaned_lines = [
            line for line in raw_text.splitlines()
            if not line.strip().startswith(("//", "#"))
        ]
        user_cfg = json.loads("\n".join(cleaned_lines))
        for k, v in user_cfg.items():
            if not k.startswith(("//", "_comment")):
                cfg[k] = v
        print(f"已載入設定檔: {config_path}")
    except FileNotFoundError:
        print("未找到 config.json，使用內建預設參數")
    except Exception as e:
        print(f"讀取 config.json 發生錯誤 ({e})，改用內建預設參數")
    return cfg


def load_vip_pool(vip_file):
    vips = set()
    if not os.path.exists(vip_file):
        return vips
    try:
        with open(vip_file, "r", encoding="utf-8") as f:
            for line in f:
                m = PROXY_REGEX.match(line.strip())
                if m:
                    vips.add(m.group(1))
        print(f"已載入 VIP 歷史高速節點池: {len(vips)} 個")
    except Exception:
        pass
    return vips


def load_blacklist(blacklist_days, stale_days):
    if not os.path.exists(BLACKLIST_FILE):
        return {}
    try:
        with open(BLACKLIST_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return {}

    now = time.time()
    cooldown_sec = blacklist_days * 86400
    stale_sec = stale_days * 86400
    cleaned = {}
    expired_banned = 0
    purged_stale = 0

    for proxy, info in data.items():
        banned_at = info.get("banned_at", 0)
        last_seen = info.get("last_seen", now)
        if banned_at > 0 and (now - banned_at) >= cooldown_sec:
            expired_banned += 1
            continue
        if banned_at == 0 and (now - last_seen) >= stale_sec:
            purged_stale += 1
            continue
        cleaned[proxy] = info

    if expired_banned > 0 or purged_stale > 0:
        print(f"黑名單維護：釋放過期拉黑 {expired_banned} 個，清理長期未出現舊紀錄 {purged_stale} 個")
    return cleaned


def save_blacklist(data):
    with open(BLACKLIST_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def fetch_proxies(sources):
    proxies = set()
    for url in sources:
        url = url.strip()
        if not url or url.startswith(("#", "//")):
            continue
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                lines = resp.read().decode("utf-8", errors="ignore").splitlines()
                for line in lines:
                    line = line.strip()
                    if not line or line.startswith("#"):
                        continue
                    match = PROXY_REGEX.match(line)
                    if match:
                        proxies.add(match.group(1))
            print(f"成功抓取來源: {url}")
        except Exception as e:
            print(f"抓取失敗 {url}: {e}")
    return proxies
    
def check_mega_api_and_quota(proxy, timeout):
    """第一階段：驗證連通 MEGA API 且未被標記配額超限 (-17)"""
    proxy_dict = {"http": f"socks5h://{proxy}", "https": f"socks5h://{proxy}"}
    payload = [{"a": "g", "g": 1, "p": "00000000"}]
    try:
        resp = requests.post(
            MEGA_API_URL,
            json=payload,
            proxies=proxy_dict,
            timeout=timeout,
            verify=False,
        )
        if resp.status_code == 200:
            data = resp.json()
            if isinstance(data, list) and len(data) > 0:
                # 只要不是 -17 (配額超限) 或 -3 (暫時封鎖)，即視為有效健康節點
                if data[0] not in (-17, -3):
                    return proxy
    except Exception:
        pass
    return None

def lookup_geoip(proxies):
    geo_map = {}
    unique_ips = list({p.split(":")[0] for p in proxies})
    for i in range(0, len(unique_ips), 100):
        batch = unique_ips[i:i + 100]
        try:
            resp = requests.post(GEOIP_BATCH_URL, json=batch, timeout=10)
            if resp.status_code == 200:
                for item in resp.json():
                    if item.get("status") == "success":
                        ip = item.get("query")
                        geo_map[ip] = (
                            item.get("countryCode", "UN"),
                            item.get("country", "Unknown"),
                        )
        except Exception as e:
            print(f"GeoIP 批量查詢部分失敗: {e}")
        time.sleep(0.5)
    return geo_map
    
def measure_sustained_speed(proxy, total_sec, warmup_sec, min_speed):
    proxy_dict = {"http": f"socks5h://{proxy}", "https": f"socks5h://{proxy}"}
    try:
        with requests.get(
            SPEED_TEST_URL,
            proxies=proxy_dict,
            timeout=(4.0, 6.0),
            stream=True,
            verify=False,
        ) as resp:
            if resp.status_code != 200:
                return None

            first_byte_time = None
            measure_start_time = None
            steady_bytes = 0
            total_bytes = 0

            for chunk in resp.iter_content(chunk_size=65536):
                if not chunk:
                    break
                now = time.perf_counter()
                if first_byte_time is None:
                    first_byte_time = now

                elapsed_since_first = now - first_byte_time
                total_bytes += len(chunk)

                if elapsed_since_first >= warmup_sec:
                    if measure_start_time is None:
                        measure_start_time = now
                    steady_bytes += len(chunk)

                if elapsed_since_first >= total_sec:
                    break

            if first_byte_time is None or total_bytes == 0:
                return None

            end_time = time.perf_counter()
            steady_elapsed = (end_time - measure_start_time) if measure_start_time else 0.0

            # 只有當穩定階段真正持續了至少 0.5 秒以上，才採用穩定階段計算；否則用總耗時計算，防止除以極小時間導致虛高
            if steady_elapsed >= 0.5 and steady_bytes > 0:
                speed_mbps = (steady_bytes / (1024 * 1024)) / steady_elapsed
            else:
                total_elapsed = max(end_time - first_byte_time, 0.2)
                speed_mbps = (total_bytes / (1024 * 1024)) / total_elapsed

            # 過濾掉明顯異常的緩存假速度（超過 300 MB/s 視為異常數據）
            if min_speed <= speed_mbps <= 300.0:
                return (proxy, speed_mbps)
    except Exception:
        pass
    return None

def main():
    parser = argparse.ArgumentParser(description="MEGA 專用 SOCKS5 代理自動抓取與進階測速腳本")
    parser.add_argument("--config", default="config.json", help="設定檔路徑")
    parser.add_argument("--count", type=int, help="覆蓋保留節點數量")
    parser.add_argument("--min-speed", type=float, help="覆蓋最低速度門檻 (MB/s)")
    parser.add_argument("--timeout", type=float, help="覆蓋連通超時秒數")
    args = parser.parse_args()

    cfg = load_config(args.config)
    target_count = args.count if args.count is not None else cfg["target_count"]
    min_speed = args.min_speed if args.min_speed is not None else cfg["min_speed_mbps"]
    conn_timeout = args.timeout if args.timeout is not None else cfg["connect_timeout_sec"]
    total_sec = cfg["speed_test_duration_sec"]
    warmup_sec = cfg.get("speed_warmup_sec", 0.8)
    high_mbps = cfg["tier_high_mbps"]
    mid_mbps = cfg["tier_mid_mbps"]
    pref_countries = set(cfg.get("preferred_countries", []))
    region_boost = cfg.get("preferred_region_boost", 1.25)
    max_fails = cfg.get("max_fail_count", 3)
    bl_days = cfg.get("blacklist_days", 7)
    stale_days = cfg.get("stale_unbanned_days", 3)

    output_file = cfg["output_file"]
    jd_output_file = cfg.get("jd_output_file", "socks5_jd.txt")
    report_file = cfg.get("report_file", "report.md")
    vip_file = cfg.get("vip_file", "vip.txt")

    blacklist = load_blacklist(bl_days, stale_days)
    vip_set = load_vip_pool(vip_file)
    fetched_set = fetch_proxies(cfg["sources"])

    all_raw = fetched_set | vip_set

    candidates = []
    skipped_count = 0
    for p in all_raw:
        if p in blacklist and blacklist[p].get("banned_at", 0) > 0:
            skipped_count += 1
        else:
            candidates.append(p)

    print(f"去重後共 {len(all_raw)} 個節點（含 VIP 池），跳過冷卻中 {skipped_count} 個，本次實測 {len(candidates)} 個")

    alive_set = set()
    with ThreadPoolExecutor(max_workers=MAX_WORKERS_CHECK) as executor:
        futures = {executor.submit(check_mega_api_and_quota, p, conn_timeout): p for p in candidates}
        for future in as_completed(futures):
            res = future.result()
            if res:
                alive_set.add(res)

    print(f"第一階段完成：通過 MEGA API 連通與配額檢測共 {len(alive_set)} 個")

    geo_map = lookup_geoip(alive_set)

    measured = list()
    with ThreadPoolExecutor(max_workers=MAX_WORKERS_SPEED) as executor:
        futures = {
            executor.submit(measure_sustained_speed, p, total_sec, warmup_sec, min_speed): p
            for p in alive_set
        }
        for future in as_completed(futures):
            res = future.result()
            if res:
                proxy, real_speed = res
                ip = proxy.split(":")[0]
                cc, cname = geo_map.get(ip, ("UN", "Unknown"))
                score = real_speed * (region_boost if cc in pref_countries else 1.0)
                is_vip = proxy in vip_set
                measured.append({
                    "proxy": proxy,
                    "speed": real_speed,
                    "score": score,
                    "cc": cc,
                    "country": cname,
                    "is_vip": is_vip,
                })

    qualified_set = {item["proxy"] for item in measured}
    failed_speed_count = len(alive_set) - len(qualified_set)
    print(f"第二階段完成：持續速度達標 (>={min_speed} MB/s) 共 {len(qualified_set)} 個，淘汰 {failed_speed_count} 個")

    now = time.time()
    newly_banned = 0
    for p in candidates:
        if p in qualified_set:
            if p in blacklist:
                del blacklist[p]
        else:
            fails = blacklist.get(p, {}).get("fails", 0) + 1
            if fails >= max_fails:
                blacklist[p] = {"fails": fails, "banned_at": now, "last_seen": now}
                newly_banned += 1
            else:
                blacklist[p] = {"fails": fails, "banned_at": 0, "last_seen": now}

    total_banned = sum(1 for v in blacklist.values() if v.get("banned_at", 0) > 0)
    print(f"黑名單更新：新增拉黑 {newly_banned} 個，目前冷卻池總計 {total_banned} 個")
    save_blacklist(blacklist)

    measured.sort(key=lambda x: x["score"], reverse=True)

    tier_high = [m for m in measured if m["speed"] >= high_mbps]
    tier_mid = [m for m in measured if mid_mbps <= m["speed"] < high_mbps]
    tier_low = [m for m in measured if min_speed <= m["speed"] < mid_mbps]
    print(f"速度分佈：>={high_mbps}MB/s 有 {len(tier_high)} 個 | {mid_mbps}~{high_mbps}MB/s 有 {len(tier_mid)} 個 | {min_speed}~{mid_mbps}MB/s 有 {len(tier_low)} 個")

    new_vips = [m["proxy"] for m in tier_high]
    with open(vip_file, "w", encoding="utf-8") as f:
        f.write("\n".join(new_vips) + ("\n" if new_vips else ""))

    final_selection = measured[:target_count]
    pure_lines = [m["proxy"] for m in final_selection]
    jd_lines = [f"socks5://{m['proxy']}" for m in final_selection]

    with open(output_file, "w", encoding="utf-8") as f:
        f.write("\n".join(pure_lines) + ("\n" if pure_lines else ""))

    with open(jd_output_file, "w", encoding="utf-8") as f:
        f.write("\n".join(jd_lines) + ("\n" if jd_lines else ""))

    hkt = timezone(timedelta(hours=8))
    now_str = datetime.now(hkt).strftime("%Y-%m-%d %H:%M:%S HKT")
    report_lines = [
        "# MEGA 專用高速 SOCKS5 代理測速報告",
        "",
        f"- **最後更新時間**：`{now_str}`",
        f"- **通過 MEGA API 與配額驗證**：`{len(alive_set)}` 個",
        f"- **最終收錄高速節點**：`{len(final_selection)}` 個（`>={high_mbps}MB/s`: {len(tier_high)} 個 | `{mid_mbps}~{high_mbps}MB/s`: {len(tier_mid)} 個 | `{min_speed}~{mid_mbps}MB/s`: {len(tier_low)} 個）",
        f"- **優先加權地區**：`{', '.join(sorted(pref_countries))}`（排序權重 ×{region_boost}）",
        "",
        "| 排名 | 代理地址 (`IP:Port`) | 國家/地區 | 持續速度 (MB/s) | 狀態標記 |",
        "| :---: | :--- | :--- | :---: | :---: |",
    ]
    for idx, m in enumerate(final_selection, 1):
        badges = list()
        if m["cc"] in pref_countries:
            badges.append("優先地區")
        if m["is_vip"]:
            badges.append("VIP複測")
        badge_str = " / ".join(badges) if badges else "-"
        report_lines.append(
            f"| {idx} | `{m['proxy']}` | {m['country']} (`{m['cc']}`) | **{m['speed']:.2f}** | {badge_str} |"
        )

    with open(report_file, "w", encoding="utf-8") as f:
        f.write("\n".join(report_lines) + "\n")

    if final_selection:
        top = final_selection[0]
        print(f"最終寫入 {len(pure_lines)} 個節點，第 1 名: {top['proxy']} [{top['cc']}] ({top['speed']:.2f} MB/s)")


if __name__ == "__main__":
    main()
