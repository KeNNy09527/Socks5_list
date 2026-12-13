import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# 使用拼接防止網址被截斷
BASE_RAW = "https://" + "raw." + "githubusercontent" + ".com/"
SOURCES = [
    BASE_RAW + "iplocate/free-proxy-list/refs/heads/main/protocols/socks5.txt",
    BASE_RAW + "TheSpeedX/PROXY-List/refs/heads/master/socks5.txt",
    BASE_RAW + "hookzof/socks5_list/master/proxy.txt",
]

MEGA_CHECK_URL = "https://" + "mega.nz/favicon.ico"
# 向 Cloudflare 請求 16MB 純數據流，限時 1.5 秒測出真實速度
SPEED_TEST_URL = "https://" + "https://cloudflare.com"

CONNECT_TIMEOUT = 5.0    # 第一階段：5 秒內連通 MEGA
MAX_READ_SECONDS = 1.5   # 每個節點最多只測 1.5 秒，不浪費流量
MAX_WORKERS_CHECK = 200  # 第一階段高併發快篩
MAX_WORKERS_SPEED = 10   # 第二階段低併發精測（避免網卡頻寬互搶）
TARGET_COUNT = 100       # 目標數量：100 個

def fetch_proxies():
    proxies = set()
    for url in SOURCES:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                lines = resp.read().decode("utf-8", errors="ignore").splitlines()
                for line in lines:
                    line = line.strip()
                    if line and ":" in line and not line.startswith("#"):
                        proxies.add(line)
        except Exception as e:
            print(f"抓取失敗 {url}: {e}")
    print(f"去重後共獲取 {len(proxies)} 個候選節點")
    return list(proxies)

def check_mega_alive(proxy):
    """第一階段：5 秒內驗證能否連通 MEGA"""
    proxy_dict = {"http": f"socks5h://{proxy}", "https": f"socks5h://{proxy}"}
    try:
        with requests.get(
            MEGA_CHECK_URL,
            proxies=proxy_dict,
            timeout=CONNECT_TIMEOUT,
            stream=True,
            verify=False,
        ) as resp:
            if resp.status_code == 200:
                next(resp.iter_content(chunk_size=1), None)
                return proxy
    except Exception:
        pass
    return None

def measure_speed(proxy):
    """第二階段：限時 1.5 秒測量真實下載吞吐量 (MB/s)"""
    proxy_dict = {"http": f"socks5h://{proxy}", "https": f"socks5h://{proxy}"}
    try:
        with requests.get(
            SPEED_TEST_URL,
            proxies=proxy_dict,
            timeout=(3.0, MAX_READ_SECONDS + 1.0),
            stream=True,
            verify=False,
        ) as resp:
            if resp.status_code != 200:
                return None

            downloaded_bytes = 0
            start_time = time.perf_counter()

            for chunk in resp.iter_content(chunk_size=65536):
                if not chunk:
                    break
                downloaded_bytes += len(chunk)
                elapsed = time.perf_counter() - start_time
                if elapsed >= MAX_READ_SECONDS:
                    break

            total_elapsed = time.perf_counter() - start_time
            if total_elapsed > 0 and downloaded_bytes > 0:
                speed_mbps = (downloaded_bytes / (1024 * 1024)) / total_elapsed
                # 只要達到最低標準 1.0 MB/s 就先記錄下來
                if speed_mbps >= 1.0:
                    return (proxy, speed_mbps)
    except Exception:
        pass
    return None

def main():
    candidates = fetch_proxies()

    # 1. 快篩 5 秒內能連通 MEGA 的節點
    alive_proxies = []
    with ThreadPoolExecutor(max_workers=MAX_WORKERS_CHECK) as executor:
        futures = {executor.submit(check_mega_alive, p): p for p in candidates}
        for future in as_completed(futures):
            res = future.result()
            if res:
                alive_proxies.append(res)

    print(f"第一階段完成：5 秒內連通 MEGA 的節點共 {len(alive_proxies)} 個")

    # 2. 測量有效節點的真實下載速度
    measured = []
    with ThreadPoolExecutor(max_workers=MAX_WORKERS_SPEED) as executor:
        futures = {executor.submit(measure_speed, p): p for p in alive_proxies}
        for future in as_completed(futures):
            res = future.result()
            if res:
                measured.append(res)

    # 按速度由高到低排序
    measured.sort(key=lambda x: x[1], reverse=True)

    # 3. 分級統計與遞補篩選（10 MB/s -> 5 MB/s -> 1 MB/s，上限 100 個）
    tier_10 = [p for p in measured if p[1] >= 10.0]
    tier_5  = [p for p in measured if 5.0 <= p[1] < 10.0]
    tier_1  = [p for p in measured if 1.0 <= p[1] < 5.0]

    print(f"測速分佈：>=10MB/s 有 {len(tier_10)} 個 | 5~10MB/s 有 {len(tier_5)} 個 | 1~5MB/s 有 {len(tier_1)} 個")

    # 因為 measured 已經按速度由高到低排好序，直接取前 100 個即自動滿足「先拿 10MB/s，不足用 5MB/s 補，再不足用 1MB/s 補」
    final_selection = measured[:TARGET_COUNT]
    result_lines = [p[0] for p in final_selection]

    if final_selection:
        print(f"最終寫入 {len(result_lines)} 個節點，最高速: {final_selection[0][0]} ({final_selection[0][1]:.2f} MB/s)，第 {len(final_selection)} 名: {final_selection[-1][1]:.2f} MB/s")
    else:
        print("本次未找到 >= 1.0 MB/s 的節點。")

    with open("socks5.txt", "w", encoding="utf-8") as f:
        f.write("\n".join(result_lines) + ("\n" if result_lines else ""))

if __name__ == "__main__":
    main()
