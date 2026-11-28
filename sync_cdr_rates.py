#!/usr/bin/env python3
"""
澳洲银行 CDR (Consumer Data Right) 公开利率同步脚本
- 数据源：澳洲联邦政府 CDR Register & 各持牌银行 Product Reference Data API (免费、免登录)
- 规范参考：https://www.cdr.gov.au/for-providers/how-find-data-holders-product-data-request-service
- 功能：
  1. 从 CDR 注册表获取各银行 publicBaseUri
  2. 拉取 TRANS_AND_SAVINGS_ACCOUNTS 类目下的产品与利率明细
  3. 计算内容指纹 (SHA-256) 与本地 rates.json 比对：无变化则直接跳过；有变化则更新并生成调息快讯
  4. 零第三方依赖（仅使用 Python 标准库），可直接配合 GitHub Actions 定时运行
"""

import hashlib
import json
import os
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

CDR_REGISTER_URL = "https://api.cdr.gov.au/cdr-register/v1/all/data-holders/brands/summary"
OUTPUT_FILE = "rates.json"
TIMEOUT_SEC = 15

# 目标监控银行关键字与对应前端卡片 ID 映射（可根据需要扩充）
TARGET_BANKS = {
    "ing": {"id": "ing", "bank": "ING"},
    "ubank": {"id": "ubank", "bank": "ubank"},
    "rabobank": {"id": "rabobank", "bank": "Rabobank"},
    "bank of queensland": {"id": "boq", "bank": "BOQ"},
    "bankwest": {"id": "bankwest", "bank": "Bankwest"},
    "westpac": {"id": "westpac", "bank": "Westpac"},
    "bank australia": {"id": "bankaust", "bank": "Bank Australia"},
    "great southern bank": {"id": "gsb", "bank": "Great Southern Bank"},
    "up": {"id": "up", "bank": "Up Bank"},
    "amp": {"id": "amp", "bank": "AMP Bank"},
    "commonwealth bank": {"id": "cba_netbank", "bank": "CommBank"},
    "nab": {"id": "nab", "bank": "NAB"},
    "st.george": {"id": "stgeorge", "bank": "St.George / BankSA"},
    "anz": {"id": "anz_plus", "bank": "ANZ Plus"},
    "suncorp": {"id": "suncorp", "bank": "Suncorp Bank"},
    "bank of china": {"id": "boc_au", "bank": "中国银行（澳洲）"},
    "macquarie": {"id": "macquarie", "bank": "Macquarie"},
    "bendigo": {"id": "bendigo", "bank": "Bendigo Bank"},
    "virgin money": {"id": "virgin", "bank": "Virgin Money"},
}


def http_get_json(url: str, x_v: str = "1") -> Dict[str, Any]:
    """发起符合 CDR 标准的 GET 请求（必须携带 x-v 版本头）"""
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "x-v": x_v,
            "User-Agent": "AUSavingsRadar-CDRSync/1.0",
        },
    )
    with urllib.request.urlopen(req, timeout=TIMEOUT_SEC) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_data_holders() -> List[Dict[str, Any]]:
    """获取 CDR 注册表中所有持牌银行的 publicBaseUri"""
    payload = http_get_json(CDR_REGISTER_URL, x_v="1")
    return payload.get("data", [])


def extract_savings_rates(detail: Dict[str, Any]) -> Dict[str, Optional[float]]:
    """从 CDR 产品详情 JSON 中提取基础利率、最高奖励利率与迎新利率"""
    deposit_rates = detail.get("depositRates", [])
    base_rate = 0.0
    bonus_total = 0.0
    intro_rate = 0.0

    for item in deposit_rates:
        rate_str = item.get("rate")
        if not rate_str:
            continue
        pct = round(float(rate_str) * 100, 2)
        rtype = item.get("depositRateType", "")

        if rtype == "VARIABLE":
            base_rate = max(base_rate, pct)
        elif rtype == "BONUS":
            bonus_total = max(bonus_total, pct)
        elif rtype == "INTRODUCTORY":
            intro_rate = max(intro_rate, pct)

    # 部分银行 BONUS 字段直接给出总利率，部分给出额外加息，这里做保守合并展示
    ongoing_rate = max(base_rate, bonus_total)
    max_rate = max(ongoing_rate, intro_rate)

    return {
        "maxRate": max_rate,
        "ongoingRate": ongoing_rate,
        "baseRate": base_rate,
    }


def fetch_bank_savings_products(base_uri: str) -> List[Dict[str, Any]]:
    """拉取单家银行的储蓄账户列表及首款高息产品详情"""
    list_url = f"{base_uri.rstrip('/')}/cds-au/v1/banking/products?product-category=TRANS_AND_SAVINGS_ACCOUNTS&page-size=50"
    products_resp = http_get_json(list_url, x_v="3")
    products = products_resp.get("data", {}).get("products", [])

    parsed = []
    for prod in products:
        pid = prod.get("productId")
        name = prod.get("name", "")
        if not pid:
            continue
        # 过滤掉纯日常交易卡，聚焦 Saver / Savings 产品
        if "save" not in name.lower() and "boost" not in name.lower():
            continue
        detail_url = f"{base_uri.rstrip('/')}/cds-au/v1/banking/products/{pid}"
        try:
            detail_resp = http_get_json(detail_url, x_v="4")
            detail = detail_resp.get("data", {})
            rates = extract_savings_rates(detail)
            if rates["maxRate"] > 0:
                parsed.append({
                    "productId": pid,
                    "account": name,
                    "description": prod.get("description", ""),
                    **rates,
                    "sourceUrl": prod.get("additionalInformation", {}).get("overviewUri", base_uri),
                })
        except (urllib.error.URLError, ValueError, KeyError):
            continue

    parsed.sort(key=lambda x: x["maxRate"], reverse=True)
    return parsed


def compute_hash(records: List[Dict[str, Any]]) -> str:
    """计算核心利率数据指纹，用于判断官网是否有实质变动"""
    canonical = json.dumps(records, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def load_existing(path: str) -> Dict[str, Any]:
    if not os.path.exists(path):
        return {"hash": "", "banks": [], "news": []}
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def diff_and_generate_news(old_banks: List[Dict[str, Any]], new_banks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """比对新旧利率，自动生成调息快讯条目"""
    old_map = {b["id"]: b for b in old_banks}
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    alerts = []

    for nb in new_banks:
        ob = old_map.get(nb["id"])
        if not ob:
            continue
        if ob["maxRate"] != nb["maxRate"]:
            direction = "上调" if nb["maxRate"] > ob["maxRate"] else "下调"
            alerts.append({
                "id": f"auto_{nb['id']}_{today}",
                "date": today,
                "category": "调息动态",
                "bankId": nb["id"],
                "title": f"{nb['bank']} {nb['account']} 最高利率{direction}至 {nb['maxRate']:.2f}%",
                "summary": f"CDR 官方接口监测到利率由 {ob['maxRate']:.2f}% 调整为 {nb['maxRate']:.2f}% p.a.（保底 {nb['baseRate']:.2f}%）。",
                "sourceUrl": nb["sourceUrl"],
            })
    return alerts


def main() -> None:
    print("[1/4] 正在连接澳洲 CDR 注册表获取银行开放接口...")
    holders = fetch_data_holders()

    synced_banks: List[Dict[str, Any]] = []
    seen_ids = set()

    print(f"[2/4] 共发现 {len(holders)} 个注册机构，开始筛选目标银行...")
    for h in holders:
        brand_name = (h.get("brandName") or "").lower()
        base_uri = h.get("endpointDetail", {}).get("publicBaseUri")
        if not base_uri:
            continue

        matched_cfg = None
        for key, cfg in TARGET_BANKS.items():
            if key in brand_name and cfg["id"] not in seen_ids:
                matched_cfg = cfg
                break
        if not matched_cfg:
            continue

        try:
            products = fetch_bank_savings_products(base_uri)
            if products:
                top = products[0]
                synced_banks.append({
                    "id": matched_cfg["id"],
                    "bank": matched_cfg["bank"],
                    "account": top["account"],
                    "maxRate": top["maxRate"],
                    "ongoingRate": top["ongoingRate"],
                    "baseRate": top["baseRate"],
                    "sourceUrl": top["sourceUrl"],
                })
                seen_ids.add(matched_cfg["id"])
                print(f"  ✓ {matched_cfg['bank']}: {top['account']} -> {top['maxRate']:.2f}%")
        except Exception as exc:
            print(f"  ✗ {matched_cfg['bank']} 拉取失败（跳过）: {exc}")

    if not synced_banks:
        print("未拉取到有效银行数据，保持原文件不变。")
        return

    print("[3/4] 正在进行指纹比对...")
    existing = load_existing(OUTPUT_FILE)
    new_hash = compute_hash(synced_banks)

    if new_hash == existing.get("hash"):
        print("数据无任何变化，跳过写入（0 改动）。")
        return

    print("[4/4] 检测到利率变化，正在生成最新 rates.json 与调息快讯...")
    new_alerts = diff_and_generate_news(existing.get("banks", []), synced_banks)
    merged_news = new_alerts + existing.get("news", [])

    output_payload = {
        "lastSyncedAt": datetime.now(timezone.utc).isoformat(),
        "hash": new_hash,
        "banks": synced_banks,
        "news": merged_news[:30],
    }

    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        json.dump(output_payload, f, ensure_ascii=False, indent=2)

    print(f"同步完成！已更新 {OUTPUT_FILE}，新增 {len(new_alerts)} 条调息快讯。")


if __name__ == "__main__":
    main()