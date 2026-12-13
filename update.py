import argparse
import json
import os
import re
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# 使用單詞拼接防止網址在複製貼上時被系統自動截斷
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
    "speed_test_duration_sec": 1.5,
    "max_fail_count": 3,
    "blacklist_days": 7,
    "output_file": "socks5.txt",
}

MEGA_CHECK_URL = "https://" + "mega.nz/favicon.ico"
SPEED_TEST_URL = "https://" + "speed." + "cloudflare" + ".com/__down?bytes=25000000"
BLACKLIST_FILE = "blacklist.json"
MAX_WORKERS_CHECK = 200
MAX_WORKERS_SPEED = 15

def load_config(config_path="config.json"):
    cfg = DEFAULT_CONFIG.copy()
    try:
        with open(config_path, "r", encoding="utf-8") as f:
            raw_text = f.read()
        # 過濾掉 // 或 # 開頭的註釋行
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

def load_blacklist(blacklist_days):
    """載入黑名單並自動釋放已超過冷卻天數的過期紀錄"""
    if not os.path.exists(BLACKLIST_FILE):
        return {}
    try:
        with open(BLACKLIST_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return {}

    now = time.time()
    cooldown_sec = blacklist_days * 86400
    cleaned = {}
    expired_count = 0

    for proxy, info in data.items():
        banned_at = info.get("banned_at", 0)
        if banned_at > 0 and (now - banned_at) >= cooldown_sec:
            expired_count += 1
            continue
        cleaned[proxy] = info

    if expired_count > 0:
        print(f"已自動釋放 {expired_count} 個超過 {blacklist_days} 天冷卻期的舊節點")
    return cleaned

def save_blacklist(data):
    with open(BLACKLIST_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)

def fetch_proxies(sources):
    proxies = set()
    # 匹配純 IP:Port 或 socks5://IP:Port / socks5h://IP:Port
    proxy_pattern = re.compile(r"^(?:socks5h?://)?(\d{1,3}(?:\.\d{1,3}){3}:\d{1,5})$", re.IGNORECASE)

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
                    match = proxy_pattern.match(line)
                    if match:
                        proxies.add(match.group(1))
            print(f"成功抓取來源: {url}")
        except Exception as e:
            print(f"抓取失敗 {url}: {e}")
    return list(proxies)

def check_mega_alive(proxy, timeout):
    proxy_dict = {"http": f"socks5h://{proxy}", "https": f"socks5h://{proxy}"}
    try:
        with requests.get(
            MEGA_CHECK_URL,
            proxies=proxy_dict,
            timeout=timeout,
            stream=True,
            verify=False,
        ) as resp:
            if resp.status_code == 200:
                next(resp.iter_content(chunk_size=1), None)
                return proxy
    except Exception:
        pass
    return None

def measure_speed(proxy, read_seconds, min_speed):
    proxy_dict = {"http": f"socks5h://{proxy}", "https": f"socks5h://{proxy}"}
    try:
        with requests.get(
            SPEED_TEST_URL,
            proxies=proxy_dict,
            timeout=(4.0, 5.0),
            stream=True,
            verify=False,
        ) as resp:
            if resp.status_code != 200:
                return None

            downloaded_bytes = 0
            start_time = None

            for chunk in resp.iter_content(chunk_size=65536):
                if not chunk:
                    break
                if start_time is None:
                    start_time = time.perf_counter()
                downloaded_bytes += len(chunk)
                if (time.perf_counter() - start_time) >= read_seconds:
                    break

            if start_time is not None and downloaded_bytes > 0:
                total_elapsed = time.perf_counter() - start_time
                if total_elapsed > 0:
                    speed_mbps = (downloaded_bytes / (1024 * 1024)) / total_elapsed
                    if speed_mbps >= min_speed:
                        return (proxy, speed_mbps)
    except Exception:
        pass
    return None

def main():
    parser = argparse.ArgumentParser(description="SOCKS5 代理自動抓取與測速腳本")
    parser.add_argument("--config", default="config.json", help="設定檔路徑")
    parser.add_argument("--count", type=int, help="覆蓋保留節點數量")
    parser.add_argument("--min-speed", type=float, help="覆蓋最低速度門檻 (MB/s)")
    parser.add_argument("--timeout", type=float, help="覆蓋連通超時秒數")
    args = parser.parse_args()

    cfg = load_config(args.config)
    target_count = args.count if args.count is not None else cfg["target_count"]
    min_speed = args.min_speed if args.min_speed is not None else cfg["min_speed_mbps"]
    conn_timeout = args.timeout if args.timeout is not None else cfg["connect_timeout_sec"]
    read_sec = cfg["speed_test_duration_sec"]
    high_mbps = cfg["tier_high_mbps"]
    mid_mbps = cfg["tier_mid_mbps"]
    max_fails = cfg.get("max_fail_count", 3)
    bl_days = cfg.get("blacklist_days", 7)
    output_file = cfg["output_file"]

    blacklist = load_blacklist(bl_days)
    all_raw = fetch_proxies(cfg["sources"])

    # 過濾掉處於 7 天冷卻期的節點
    candidates = []
    skipped_count = 0
    for p in all_raw:
        if p in blacklist and blacklist[p].get("banned_at", 0) > 0:
            skipped_count += 1
        else:
            candidates.append(p)

    print(f"去重後共 {len(all_raw)} 個節點，跳過黑名單冷卻中節點 {skipped_count} 個，本次實際測試 {len(candidates)} 個")

    # 第一階段：驗證連通性
    alive_set = set()
    with ThreadPoolExecutor(max_workers=MAX_WORKERS_CHECK) as executor:
        futures = {executor.submit(check_mega_alive, p, conn_timeout): p for p in candidates}
        for future in as_completed(futures):
            res = future.result()
            if res:
                alive_set.add(res)

    print(f"第一階段完成：{conn_timeout} 秒內連通 MEGA 的節點共 {len(alive_set)} 個")

    # 第二階段：純下載測速（只有 >= min_speed 的才會進入 measured）
    measured = []
    with ThreadPoolExecutor(max_workers=MAX_WORKERS_SPEED) as executor:
        futures = {executor.submit(measure_speed, p, read_sec, min_speed): p for p in alive_set}
        for future in as_completed(futures):
            res = future.result()
            if res:
                measured.append(res)

    # 取得本次「既連通 MEGA 又達到最低速度標準」的最終合格集合
    qualified_set = {p[0] for p in measured}
    slow_or_failed_speed_count = len(alive_set) - len(qualified_set)
    print(f"第二階段完成：速度達標 (>={min_speed} MB/s) 共 {len(qualified_set)} 個，速度過慢淘汰 {slow_or_failed_speed_count} 個（計入失敗次數）")

    # 統一結算所有候選節點的成敗與黑名單狀態
    now = time.time()
    newly_banned = 0
    for p in candidates:
        if p in qualified_set:
            # 只有「連通 MEGA + 速度達標」才算真正成功，失敗計數直接清零
            if p in blacklist:
                del blacklist[p]
        else:
            # 「連不上 MEGA」或「連上但速度低於 min_speed_mbps」一律算失敗 1 次
            fails = blacklist.get(p, {}).get("fails", 0) + 1
            if fails >= max_fails:
                blacklist[p] = {"fails": fails, "banned_at": now}
                newly_banned += 1
            else:
                blacklist[p] = {"fails": fails, "banned_at": 0}

    total_banned = sum(1 for v in blacklist.values() if v.get("banned_at", 0) > 0)
    print(f"黑名單更新：本次新增拉黑 {newly_banned} 個節點（連續失敗達 {max_fails} 次），目前黑名單總計 {total_banned} 個")
    save_blacklist(blacklist)

    # 嚴格依速度由快到慢排序並輸出純 IP:端口
    measured.sort(key=lambda x: x[1], reverse=True)

    tier_high = [p for p in measured if p[1] >= high_mbps]
    tier_mid  = [p for p in measured if mid_mbps <= p[1] < high_mbps]
    tier_low  = [p for p in measured if min_speed <= p[1] < mid_mbps]

    print(f"測速分佈：>={high_mbps}MB/s 有 {len(tier_high)} 個 | {mid_mbps}~{high_mbps}MB/s 有 {len(tier_mid)} 個 | {min_speed}~{mid_mbps}MB/s 有 {len(tier_low)} 個")

    final_selection = measured[:target_count]
    result_lines = [p[0] for p in final_selection]

    if final_selection:
        print(f"最終寫入 {len(result_lines)} 個節點，最高速: {final_selection[0][0]} ({final_selection[0][1]:.2f} MB/s)，第 {len(final_selection)} 名: {final_selection[-1][1]:.2f} MB/s")
    else:
        print(f"本次未找到 >= {min_speed} MB/s 的節點。")

    with open(output_file, "w", encoding="utf-8") as f:
        f.write("\n".join(result_lines) + ("\n" if result_lines else ""))

if __name__ == "__main__":
    main()
