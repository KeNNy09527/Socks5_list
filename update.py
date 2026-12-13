import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
import requests
import urllib3

# 關閉 SSL 警告訊息，保持日誌乾淨
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# 修正後的完整三個 SOCKS5 來源網址
SOURCES = [
    "https://githubusercontent.com",
    "https://githubusercontent.com",
    "https://githubusercontent.com",
]

# 改用 GET 請求 MEGA 靜態資源或首頁，避免 HEAD 請求被阻擋
TEST_URL = "https://mega.nz"
TIMEOUT = 6.0        # 放寬超時至 6 秒，避免免費代理因 TLS 握手慢被誤殺
MAX_WORKERS = 200    # 提高併發數，加快測試 6000+ 節點的速度
TOP_N = 100          # 只保留最快的前 100 個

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
            print(f"成功抓取: {url}")
        except Exception as e:
            print(f"抓取失敗 {url}: {e}")
    print(f"去重後共獲取 {len(proxies)} 個候選 SOCKS5 節點")
    return list(proxies)

def check_proxy(proxy):
    proxy_dict = {
        "http": f"socks5h://{proxy}",
        "https": f"socks5h://{proxy}",
    }
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
    }
    start = time.perf_counter()
    try:
        # 使用 GET + stream=True 只下載標頭與極少量數據，兼顧真實連通性與測速準確度
        with requests.get(
            TEST_URL,
            proxies=proxy_dict,
            headers=headers,
            timeout=TIMEOUT,
            stream=True,
            verify=False,
        ) as resp:
            if resp.status_code == 200:
                # 讀取 1 個 byte 確認數據流真正暢通
                next(resp.iter_content(chunk_size=1), None)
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
