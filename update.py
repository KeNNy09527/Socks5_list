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

MEGA_API_URL = "https://" + "g.api.mega." + "co.nz/cs"
SPEED_TEST_HTTPS = "https://" + "speed." + "cloudflare" + ".com/__down?bytes=30000000"
SPEED_TEST_HTTP = "http://" + "speed." + "cloudflare" + ".com/__down?bytes=30000000"
GEOIP_BATCH_URL = "http://" + "ip-api." + "com/batch?fields=status,countryCode,country,city,isp,query"

MAX_WORKERS_CHECK = 220
MAX_WORKERS_SPEED = 10
PROXY_REGEX = re.compile(r"^(?:(?:socks5h?|socks4a?|https?)://)?(\d{1,3}(?:\.\d{1,3}){3}:\d{1,5})$", re.IGNORECASE)

def load_config(config_path="config.json"):
    with open(config_path, "r", encoding="utf-8") as f:
        raw_text = f.read()
    cleaned_lines = [
        line for line in raw_text.splitlines()
        if not line.strip().startswith(("//", "#"))
    ]
    user_cfg = json.loads("\n".join(cleaned_lines))
    return {k: v for k, v in user_cfg.items() if not k.startswith(("//", "_comment"))}

def fetch_proxies(url_list):
    proxies = set()
    for url in url_list:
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
                    m = PROXY_REGEX.match(line)
                    if m:
                        proxies.add(m.group(1))
        except Exception as e:
            print(f"抓取失敗 {url}: {e}")
    return proxies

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
                        geo_map[item.get("query")] = (
                            item.get("countryCode", "UN"),
                            item.get("country", "Unknown"),
                            item.get("city", ""),
                            item.get("isp", "Unknown"),
                        )
        except Exception:
            pass
        time.sleep(0.5)
    return geo_map

def build_proxy_dict(proto, proxy):
    if proto == "socks5":
        return {"http": f"socks5h://{proxy}", "https": f"socks5h://{proxy}"}
    elif proto == "socks4":
        return {"http": f"socks4a://{proxy}", "https": f"socks4a://{proxy}"}
    else:
        return {"http": f"http://{proxy}", "https": f"http://{proxy}"}

def check_mega_api(proxy, timeout):
    proxy_dict = build_proxy_dict("socks5", proxy)
    payload = [{"a": "g", "g": 1, "p": "00000000"}]
    try:
        resp = requests.post(MEGA_API_URL, json=payload, proxies=proxy_dict, timeout=timeout, verify=False)
        if resp.status_code == 200:
            data = resp.json()
            if isinstance(data, list) and len(data) > 0 and data[0] not in (-17, -3):
                return proxy
    except Exception:
        pass
    return None

def check_general_alive(proto, proxy, timeout):
    proxy_dict = build_proxy_dict(proto, proxy)
    test_url = SPEED_TEST_HTTP if proto == "http" else SPEED_TEST_HTTPS
    try:
        with requests.get(test_url, proxies=proxy_dict, timeout=timeout, stream=True, verify=False) as resp:
            if resp.status_code == 200:
                chunk = next(resp.iter_content(chunk_size=16), None)
                if chunk:
                    return proxy
    except Exception:
        pass
    return None

def measure_speed(proto, proxy, total_sec, warmup_sec, min_speed):
    proxy_dict = build_proxy_dict(proto, proxy)
    test_url = SPEED_TEST_HTTP if proto == "http" else SPEED_TEST_HTTPS
    try:
        with requests.get(test_url, proxies=proxy_dict, timeout=(4.0, 6.0), stream=True, verify=False) as resp:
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
                elapsed = now - first_byte_time
                total_bytes += len(chunk)

                if elapsed >= warmup_sec:
                    if measure_start_time is None:
                        measure_start_time = now
                    steady_bytes += len(chunk)

                if elapsed >= total_sec:
                    break

            if first_byte_time is None or total_bytes == 0:
                return None

            end_time = time.perf_counter()
            steady_elapsed = (end_time - measure_start_time) if measure_start_time else 0.0

            if steady_elapsed >= 0.5 and steady_bytes > 0:
                speed_mbps = (steady_bytes / (1024 * 1024)) / steady_elapsed
            else:
                total_elapsed = max(end_time - first_byte_time, 0.2)
                speed_mbps = (total_bytes / (1024 * 1024)) / total_elapsed

            if min_speed <= speed_mbps <= 300.0:
                return (proxy, speed_mbps)
    except Exception:
        pass
    return None

def write_report(report_file, title, summary_lines, items, pref_countries, boost):
    hkt = timezone(timedelta(hours=8))
    now_str = datetime.now(hkt).strftime("%Y-%m-%d %H:%M:%S HKT")
    lines = [
        f"# {title}",
        "",
        f"- **最後更新時間**：`{now_str}`",
    ] + summary_lines + [
        f"- **優先地區加權**：`{', '.join(sorted(pref_countries))}`（排序權重 ×{boost}）",
        "",
        "| 排名 | 代理地址 (`IP:Port`) | 國家/城市 | 機房 / 電信商 (ISP) | 實測速度 (MB/s) | 標記 |",
        "| :---: | :--- | :--- | :--- | :---: | :---: |",
    ]
    for idx, m in enumerate(items, 1):
        badges = []
        if m["cc"] in pref_countries:
            badges.append("優先地區")
        if m.get("is_vip"):
            badges.append("VIP")
        badge_str = " / ".join(badges) if badges else "-"
        loc = f"{m['country']} {m['city']}".strip() + f" (`{m['cc']}`)"
        lines.append(
            f"| {idx} | `{m['proxy']}` | {loc} | {m['isp']} | **{m['speed']:.2f}** | {badge_str} |"
        )
    with open(report_file, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")

def run_mega_pipeline(cfg):
    print("\n=== 開始執行 MEGA 專用 SOCKS5 流水線 ===")
    m_cfg = cfg["mega_socks5"]
    sources = cfg["sources"].get("socks5", [])
    bl_file = m_cfg["blacklist_file"]
    vip_file = m_cfg["vip_file"]

    blacklist = {}
    if os.path.exists(bl_file):
        try:
            with open(bl_file, "r", encoding="utf-8") as f:
                raw_bl = json.load(f)
            now = time.time()
            for p, info in raw_bl.items():
                if info.get("banned_at", 0) > 0 and (now - info["banned_at"]) >= m_cfg["blacklist_days"] * 86400:
                    continue
                if info.get("banned_at", 0) == 0 and (now - info.get("last_seen", now)) >= m_cfg["stale_unbanned_days"] * 86400:
                    continue
                blacklist[p] = info
        except Exception:
            pass

    vip_set = set()
    if os.path.exists(vip_file):
        with open(vip_file, "r", encoding="utf-8") as f:
            for line in f:
                m = PROXY_REGEX.match(line.strip())
                if m:
                    vip_set.add(m.group(1))

    all_raw = fetch_proxies(sources) | vip_set
    candidates = [p for p in all_raw if not (p in blacklist and blacklist[p].get("banned_at", 0) > 0)]
    print(f"[MEGA] 去重後 {len(all_raw)} 個，跳過冷卻 {len(all_raw) - len(candidates)} 個，實測 {len(candidates)} 個")

    alive_set = set()
    with ThreadPoolExecutor(max_workers=MAX_WORKERS_CHECK) as ex:
        for res in as_completed({ex.submit(check_mega_api, p, m_cfg["connect_timeout_sec"]): p for p in candidates}):
            r = res.result()
            if r:
                alive_set.add(r)

    now = time.time()
    for p in candidates:
        if p in alive_set:
            blacklist.pop(p, None)
        else:
            fails = blacklist.get(p, {}).get("fails", 0) + 1
            blacklist[p] = {"fails": fails, "banned_at": now if fails >= m_cfg["max_fail_count"] else 0, "last_seen": now}
    with open(bl_file, "w", encoding="utf-8") as f:
        json.dump(blacklist, f, indent=2)

    geo_map = lookup_geoip(alive_set)
    pref = set(m_cfg["preferred_countries"])
    boost = m_cfg["preferred_region_boost"]

    measured = []
    with ThreadPoolExecutor(max_workers=MAX_WORKERS_SPEED) as ex:
        futs = {ex.submit(measure_speed, "socks5", p, m_cfg["speed_test_duration_sec"], m_cfg["speed_warmup_sec"], m_cfg["min_speed_mbps"]): p for p in alive_set}
        for f in as_completed(futs):
            res = f.result()
            if res:
                p, spd = res
                cc, cname, city, isp = geo_map.get(p.split(":")[0], ("UN", "Unknown", "", "Unknown"))
                measured.append({"proxy": p, "speed": spd, "score": spd * (boost if cc in pref else 1.0), "cc": cc, "country": cname, "city": city, "isp": isp, "is_vip": p in vip_set})

    measured.sort(key=lambda x: x["score"], reverse=True)
    new_vips = [m["proxy"] for m in measured if m["speed"] >= m_cfg["tier_high_mbps"]]
    with open(vip_file, "w", encoding="utf-8") as f:
        f.write("\n".join(new_vips) + ("\n" if new_vips else ""))

    final_items = measured[:m_cfg["target_count"]]
    with open(m_cfg["output_file"], "w", encoding="utf-8") as f:
        f.write("\n".join(m["proxy"] for m in final_items) + ("\n" if final_items else ""))

    write_report(
        m_cfg["report_file"],
        "MEGA 專用高速 SOCKS5 代理測速報告",
        [f"- **通過 MEGA API 與配額驗證**：`{len(alive_set)}` 個", f"- **最終收錄有效節點**：`{len(final_items)}` 個"],
        final_items,
        pref,
        boost,
    )
    print(f"[MEGA] 完成，寫入 {len(final_items)} 個節點至 {m_cfg['output_file']}")

def run_general_pipeline(proto, cfg):
    print(f"\n=== 開始執行通用 {proto.upper()} 流水線 ===")
    g_cfg = cfg["general"]
    sources = cfg["sources"].get(proto, [])
    all_raw = list(fetch_proxies(sources))
    print(f"[{proto.upper()}] 抓取並去重共 {len(all_raw)} 個候選節點")

    alive_set = set()
    with ThreadPoolExecutor(max_workers=MAX_WORKERS_CHECK) as ex:
        for f in as_completed({ex.submit(check_general_alive, proto, p, g_cfg["connect_timeout_sec"]): p for p in all_raw}):
            r = f.result()
            if r:
                alive_set.add(r)

    print(f"[{proto.upper()}] 連通存活共 {len(alive_set)} 個")
    geo_map = lookup_geoip(alive_set)
    pref = set(g_cfg["hk_preferred_countries"])
    boost = g_cfg["hk_region_boost"]

    measured = []
    with ThreadPoolExecutor(max_workers=MAX_WORKERS_SPEED) as ex:
        futs = {ex.submit(measure_speed, proto, p, g_cfg["speed_test_duration_sec"], 0.3, g_cfg["min_speed_mbps"]): p for p in alive_set}
        for f in as_completed(futs):
            res = f.result()
            if res:
                p, spd = res
                cc, cname, city, isp = geo_map.get(p.split(":")[0], ("UN", "Unknown", "", "Unknown"))
                measured.append({"proxy": p, "speed": spd, "score": spd * (boost if cc in pref else 1.0), "cc": cc, "country": cname, "city": city, "isp": isp})

    measured.sort(key=lambda x: x["score"], reverse=True)
    final_items = measured[:g_cfg["target_count"]]

    out_txt = f"{proto}.txt"
    out_md = f"report_{proto}.md"
    with open(out_txt, "w", encoding="utf-8") as f:
        f.write("\n".join(m["proxy"] for m in final_items) + ("\n" if final_items else ""))

    write_report(
        out_md,
        f"通用高速 {proto.upper()} 代理測速報告（香港線路優化）",
        [f"- **連通存活總數**：`{len(alive_set)}` 個", f"- **最終收錄有效節點**：`{len(final_items)}` 個"],
        final_items,
        pref,
        boost,
    )
    print(f"[{proto.upper()}] 完成，寫入 {len(final_items)} 個節點至 {out_txt}")

def main():
    cfg = load_config("config.json")
    run_mega_pipeline(cfg)
    for proto in ["socks5", "http", "https", "socks4"]:
        run_general_pipeline(proto, cfg)

if __name__ == "__main__":
    main()
