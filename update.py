import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
import requests

# 三個 SOCKS5 來源網址
SOURCES = [
    "https://raw.githubusercontent.com/iplocate/free-proxy-list/refs/heads/main/protocols/socks5.txt",
    "https://githubusercontent.com",
    "https://raw.githubusercontent.com/hookzof/socks5_list/master/proxy.txt",
]

# 測試目標（MEGA 官網，確保節點能正常連通 MEGA）
TEST_URL = "https://mega.nz"
TIMEOUT = 3.0        # 單個代理最大超時秒數（過濾掉太慢的節點）
MAX_WORKERS = 150    # 併發測速線程數
TOP_N = 100          # 只保留最快的前 100 個

def fetch_proxies():
    proxies = set()
    for url in SOURCES:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=10) as resp:
                lines = resp.read().decode("utf-8", errors="ignore").splitlines()
                for line in lines:
                    line = line.strip()
                    if line and ":" in line and not line.startswith("#"):
                        proxies.add(line)
        except Exception as e:
            print(f"抓取失敗 {url}: {e}")
    print(f"去重後共獲取 {len(proxies)} 個候選 SOCKS5 節點")
    return list(proxies)

def check_proxy(proxy):
    # 使用 socks5h 讓代理端解析域名，避免本地 DNS 污染或洩漏
    proxy_dict = {
        "http": f"socks5h://{proxy}",
        "https": f"socks5h://{proxy}",
    }
    start = time.perf_counter()
    try:
        resp = requests.head(TEST_URL, proxies=proxy_dict, timeout=TIMEOUT, allow_redirects=True)
        if resp.status_code < 400:
            latency = time.perf_counter() - start
            return (proxy, latency)
    except Exception:
        pass
    return None

def main():
    candidates = fetch_proxies()
    valid_proxies = []

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        futures = {executor.submit(check_proxy, p): p for p in candidates}
        for future in as_completed(futures):
            result = future.result()
            if result:
                valid_proxies.append(result)

    # 按延遲從低到高排序，取前 100 個
    valid_proxies.sort(key=lambda x: x[1])
    top_proxies = [p[0] for p in valid_proxies[:TOP_N]]

    print(f"測試完成！有效節點: {len(valid_proxies)} 個，已寫入最快前 {len(top_proxies)} 個。")
    if valid_proxies:
        print(f"最快節點: {valid_proxies[0][0]} ({valid_proxies[0][1]:.2f}s)")

    with open("socks5.txt", "w", encoding="utf-8") as f:
        f.write("\n".join(top_proxies) + ("\n" if top_proxies else ""))

if __name__ == "__main__":
    main()
