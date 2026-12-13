import argparse
import json
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# 預設後備設定（若找不到 config.json 時使用）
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
    "output_file": "socks5.txt",
}

MEGA_CHECK_URL = "https://" + "mega.nz/favicon.ico"
SPEED_TEST_URL = "https://" + "speed." + "cloudflare" + ".com/__down?bytes=25000000"
MAX_WORKERS_CHECK = 200
MAX_WORKERS_SPEED = 15

def load_config(config_path="config.json"):
    cfg = DEFAULT_CONFIG.copy()
    try:
        with open(config_path, "r", encoding="utf-8") as f:
            user_cfg = json.load(f)
            cfg.update(user_cfg)
        print(f"已載入設定檔: {config_path}")
    except FileNotFoundError:
        print("未找到 config.json，使用內建預設參數")
    return cfg

def fetch_proxies(sources):
    proxies = set()
    for url in sources:
        url = url.strip()
        if not url or url.startswith("#"):
            continue
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                lines = resp.read().decode("utf-8", errors="ignore").splitlines()
                for line in lines:
                    line = line.strip()
                    # 自動相容帶有 socks5:// 前綴的來源並清理為純 IP:Port
                    if line.startswith("socks5://"):
                        line = line.replace("socks5://", "", 1)
                    if line and ":" in line and not line.startswith("#"):
                        proxies.add(line)
            print(f"成功抓取來源: {url}")
        except Exception as e:
            print(f"抓取失敗 {url}: {e}")
    print(f"去重後共獲取 {len(proxies)} 個候選節點")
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
    output_file = cfg["output_file"]

    candidates = fetch_proxies(cfg["sources"])

    # 第一階段：驗證連通性
    alive_proxies = []
    with ThreadPoolExecutor(max_workers=MAX_WORKERS_CHECK) as executor:
        futures = {executor.submit(check_mega_alive, p, conn_timeout): p for p in candidates}
        for future in as_completed(futures):
            res = future.result()
            if res:
                alive_proxies.append(res)

    print(f"第一階段完成：{conn_timeout} 秒內連通 MEGA 的節點共 {len(alive_proxies)} 個")

    # 第二階段：純下載測速
    measured = []
    with ThreadPoolExecutor(max_workers=MAX_WORKERS_SPEED) as executor:
        futures = {executor.submit(measure_speed, p, read_sec, min_speed): p for p in alive_proxies}
        for future in as_completed(futures):
            res = future.result()
            if res:
                measured.append(res)

    # 嚴格依速度由快到慢排序
    measured.sort(key=lambda x: x[1], reverse=True)

    tier_high = [p for p in measured if p[1] >= high_mbps]
    tier_mid  = [p for p in measured if mid_mbps <= p[1] < high_mbps]
    tier_low  = [p for p in measured if min_speed <= p[1] < mid_mbps]

    print(f"測速分佈：>={high_mbps}MB/s 有 {len(tier_high)} 個 | {mid_mbps}~{high_mbps}MB/s 有 {len(tier_mid)} 個 | {min_speed}~{mid_mbps}MB/s 有 {len(tier_low)} 個")

    final_selection = measured[:target_count]
    # 保持純 IP:端口 格式
    result_lines = [p[0] for p in final_selection]

    if final_selection:
        print(f"最終寫入 {len(result_lines)} 個節點，最高速: {final_selection[0][0]} ({final_selection[0][1]:.2f} MB/s)，第 {len(final_selection)} 名: {final_selection[-1][1]:.2f} MB/s")
    else:
        print(f"本次未找到 >= {min_speed} MB/s 的節點。")

    with open(output_file, "w", encoding="utf-8") as f:
        f.write("\n".join(result_lines) + ("\n" if result_lines else ""))

if __name__ == "__main__":
    main()
