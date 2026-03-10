from flask import Flask, render_template, request, jsonify
import requests
import re
import json
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

app = Flask(__name__)

EDGAR_HEADERS = {"User-Agent": "hemannkim research@test.com"}
COMPANY_TICKERS_CACHE = None


def load_company_tickers():
    global COMPANY_TICKERS_CACHE
    if COMPANY_TICKERS_CACHE is None:
        try:
            r = requests.get(
                "https://www.sec.gov/files/company_tickers.json",
                headers=EDGAR_HEADERS, timeout=10,
            )
            COMPANY_TICKERS_CACHE = list(r.json().values())
        except Exception:
            COMPANY_TICKERS_CACHE = []
    return COMPANY_TICKERS_CACHE


def find_company(query):
    tickers = load_company_tickers()
    query_upper = query.upper().strip()
    for c in tickers:
        if c["ticker"].upper() == query_upper:
            return c
    results = []
    for c in tickers:
        if query_upper in c["title"].upper():
            results.append(c)
    if results:
        return results[0] if len(results) == 1 else results[:10]
    return None


def pad_cik(cik):
    return str(cik).zfill(10)


def get_company_info(cik):
    url = f"https://data.sec.gov/submissions/CIK{pad_cik(cik)}.json"
    r = requests.get(url, headers=EDGAR_HEADERS, timeout=15)
    return r.json()


def get_company_facts(cik):
    url = f"https://data.sec.gov/api/xbrl/companyfacts/CIK{pad_cik(cik)}.json"
    r = requests.get(url, headers=EDGAR_HEADERS, timeout=15)
    if r.status_code != 200:
        return None
    return r.json()


def search_filings(q, forms="", start_date="", end_date="", size=100):
    params = {"q": q}
    if forms:
        params["forms"] = forms
    if start_date and end_date:
        params["dateRange"] = "custom"
        params["startdt"] = start_date
        params["enddt"] = end_date
    url = "https://efts.sec.gov/LATEST/search-index"
    r = requests.get(url, params=params, headers=EDGAR_HEADERS, timeout=15)
    return r.json()


def extract_latest_metric(facts, concept, taxonomy="us-gaap"):
    """단일 최신값만 추출"""
    try:
        concept_data = facts["facts"][taxonomy][concept]
        units = concept_data["units"]
        unit_key = list(units.keys())[0]
        entries = units[unit_key]
        # 연간(10-K) 우선, 없으면 분기
        annual = [e for e in entries if e.get("form") == "10-K"]
        if annual:
            annual.sort(key=lambda x: x.get("end", ""), reverse=True)
            return annual[0].get("val"), unit_key, annual[0].get("end", "")
        quarterly = [e for e in entries if e.get("form") == "10-Q"]
        if quarterly:
            quarterly.sort(key=lambda x: x.get("end", ""), reverse=True)
            return quarterly[0].get("val"), unit_key, quarterly[0].get("end", "")
    except (KeyError, IndexError):
        pass
    return None, None, None


def extract_financial_metric(facts, concept, taxonomy="us-gaap"):
    """재무 항목 시계열 추출"""
    try:
        concept_data = facts["facts"][taxonomy][concept]
        units = concept_data["units"]
        unit_key = list(units.keys())[0]
        entries = units[unit_key]
        filtered = [e for e in entries if e.get("form") in ("10-K", "10-Q")]
        filtered.sort(key=lambda x: x.get("end", ""), reverse=True)
        return {
            "label": concept_data.get("label", concept),
            "unit": unit_key,
            "recent": filtered[:8],
        }
    except (KeyError, IndexError):
        return None


def get_ipo_company_detail(cik_str):
    """IPO 리스트용 개별 기업 상세 정보 (병렬 호출용)"""
    cik = pad_cik(cik_str)
    result = {
        "cik": cik_str,
        "name": "",
        "tickers": [],
        "exchanges": [],
        "sic": "",
        "sicDescription": "",
        "listingDate": "",
        "revenue": None,
        "operatingIncome": None,
        "ebitda": None,
        "marketCap": None,
        "sharesOutstanding": None,
    }
    try:
        # 1. 기본 정보
        info = get_company_info(cik_str)
        result["name"] = info.get("name", "")
        result["tickers"] = info.get("tickers", [])
        result["exchanges"] = info.get("exchanges", [])
        result["sic"] = info.get("sic", "")
        result["sicDescription"] = info.get("sicDescription", "")

        # 상장일 추정: EFFECT 또는 가장 오래된 공시
        recent = info.get("filings", {}).get("recent", {})
        forms = recent.get("form", [])
        dates = recent.get("filingDate", [])
        # EFFECT 찾기 (IPO 효력 발생)
        for i, f in enumerate(forms):
            if f == "EFFECT":
                result["listingDate"] = dates[i]
                break
        # 없으면 S-1/F-1의 마지막(가장 오래된) 날짜
        if not result["listingDate"]:
            for i in range(len(forms) - 1, -1, -1):
                if forms[i] in ("S-1", "F-1", "S-1/A", "F-1/A"):
                    result["listingDate"] = dates[i]
                    break
        # 그래도 없으면 가장 오래된 공시일
        if not result["listingDate"] and dates:
            result["listingDate"] = dates[-1]

        # 2. 재무 데이터 (rate limit 고려해서 0.12초 대기)
        time.sleep(0.12)
        facts = get_company_facts(cik_str)
        if facts:
            # 매출
            for concept in ["Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax",
                            "SalesRevenueNet", "RevenueFromContractWithCustomerIncludingAssessedTax"]:
                val, unit, end = extract_latest_metric(facts, concept)
                if val is not None:
                    result["revenue"] = val
                    break

            # 영업이익
            val, unit, end = extract_latest_metric(facts, "OperatingIncomeLoss")
            if val is not None:
                result["operatingIncome"] = val

            # EBITDA 직접 또는 계산
            val, unit, end = extract_latest_metric(facts, "EarningsBeforeInterestTaxesDepreciationAndAmortization")
            if val is not None:
                result["ebitda"] = val
            else:
                # 영업이익 + D&A로 추정
                da_val, _, _ = extract_latest_metric(facts, "DepreciationDepletionAndAmortization")
                if result["operatingIncome"] is not None and da_val is not None:
                    result["ebitda"] = result["operatingIncome"] + da_val

            # 발행주식수 (market cap 추정용)
            for concept in ["EntityCommonStockSharesOutstanding",
                            "CommonStockSharesOutstanding"]:
                val, unit, end = extract_latest_metric(facts, concept, "dei")
                if val is None:
                    val, unit, end = extract_latest_metric(facts, concept)
                if val is not None:
                    result["sharesOutstanding"] = val
                    break

    except Exception as e:
        result["error"] = str(e)

    return result


def search_ipo_list(exchange_keyword, forms="F-1,S-1,F-1/A,S-1/A"):
    """특정 거래소의 IPO 기업 리스트 + 재무 데이터"""
    # EDGAR 전문 검색으로 IPO 공시 찾기
    exchange_terms = {
        "amex": '"NYSE American"',
        "nyse american": '"NYSE American"',
        "nasdaq": '"Nasdaq"',
        "nyse": '"New York Stock Exchange"',
    }
    exchange_q = exchange_terms.get(exchange_keyword.lower(), f'"{exchange_keyword}"')
    search_q = f'"initial public offering" "selling" {exchange_q}'

    data = search_filings(search_q, forms=forms)
    hits = data.get("hits", {})

    # CIK별로 중복 제거
    seen_ciks = {}
    for h in hits.get("hits", []):
        s = h["_source"]
        for name_str in s.get("display_names", []):
            cik_match = re.search(r"CIK\s*([\d]+)", name_str)
            if cik_match:
                cik = cik_match.group(1)
                if cik not in seen_ciks:
                    seen_ciks[cik] = {
                        "display_name": name_str,
                        "file_date": s.get("file_date", ""),
                    }

    # 각 기업의 상세 정보 병렬 수집 (최대 30개)
    cik_list = list(seen_ciks.keys())[:30]
    companies = []

    with ThreadPoolExecutor(max_workers=5) as executor:
        future_map = {
            executor.submit(get_ipo_company_detail, cik): cik
            for cik in cik_list
        }
        for future in as_completed(future_map):
            try:
                detail = future.result()
                companies.append(detail)
            except Exception:
                pass

    # 상장일 기준 정렬 (최신 먼저)
    companies.sort(key=lambda x: x.get("listingDate", ""), reverse=True)

    return {
        "total_found": hits.get("total", {}).get("value", 0),
        "companies_shown": len(companies),
        "exchange": exchange_keyword,
        "companies": companies,
    }


def parse_question(question):
    q = question.strip()
    results = {"type": "", "data": None, "query": q}

    # 0. IPO 리스트 패턴 (최우선)
    ipo_match = re.search(
        r"(?:IPO|상장|비상장|구주매출|listing|listed)",
        q, re.IGNORECASE,
    )
    exchange_match = re.search(
        r"(?:AMEX|NYSE\s*American|NASDAQ|NYSE|뉴욕)",
        q, re.IGNORECASE,
    )
    if ipo_match and exchange_match:
        exchange = exchange_match.group(0).strip()
        # 양식 필터
        forms = "F-1,S-1,F-1/A,S-1/A"
        if re.search(r"\bF-1\b", q, re.IGNORECASE):
            forms = "F-1,F-1/A"
        elif re.search(r"\bS-1\b", q, re.IGNORECASE):
            forms = "S-1,S-1/A"
        try:
            data = search_ipo_list(exchange, forms=forms)
            results["type"] = "ipo_list"
            results["data"] = data
        except Exception as e:
            results["type"] = "error"
            results["data"] = str(e)
        return results

    # 1. 따옴표 검색어 + 공시 키워드 → 전문 검색
    has_quoted = bool(re.findall(r'["\u201c\u201d](.+?)["\u201c\u201d]', q))
    filing_match = re.search(
        r"(?:filing|공시|보고서|10-K|10-Q|8-K|F-1|S-1|IPO|상장|검색|search|찾아|find)",
        q, re.IGNORECASE,
    )
    if has_quoted and filing_match:
        search_q = q
        forms = ""
        form_match = re.search(r"\b(10-K|10-Q|8-K|F-1|S-1|20-F|6-K)\b", q, re.IGNORECASE)
        if form_match:
            forms = form_match.group(1).upper()
        quoted = re.findall(r'["\u201c\u201d](.+?)["\u201c\u201d]', q)
        if quoted:
            search_q = " ".join(f'"{w}"' for w in quoted)
        try:
            data = search_filings(search_q, forms=forms)
            hits = data.get("hits", {})
            total = hits.get("total", {}).get("value", 0)
            filing_results = []
            for h in hits.get("hits", [])[:20]:
                s = h["_source"]
                filing_results.append({
                    "names": s.get("display_names", []),
                    "date": s.get("file_date", ""),
                    "form": s.get("form_type", ""),
                    "file_num": s.get("file_num", ""),
                })
            results["type"] = "search"
            results["data"] = {"total": total, "results": filing_results}
        except Exception as e:
            results["type"] = "error"
            results["data"] = str(e)
        return results

    # 2. 회사 매칭 시도
    ticker_match = re.search(r"\b([A-Z]{1,5})\b", q)
    name_patterns = re.findall(
        r"(?:Apple|Tesla|Microsoft|Google|Amazon|Meta|Netflix|"
        r"AAPL|TSLA|MSFT|GOOG|AMZN|META|NFLX|NVDA|"
        r"[A-Z][a-z]+(?:\s+[A-Z][a-z]+)*)", q)

    target = None
    if name_patterns:
        for name in name_patterns:
            found = find_company(name)
            if found and not isinstance(found, list):
                target = found
                break
            elif found and isinstance(found, list):
                target = found
                break
    if not target and ticker_match:
        found = find_company(ticker_match.group(1))
        if found:
            target = found

    if target and not isinstance(target, list):
        cik = target["cik_str"]
        financial_kw = any(
            kw in q.lower()
            for kw in ["매출", "revenue", "수익", "profit", "순이익", "income",
                        "자산", "asset", "재무", "financial", "eps", "주당",
                        "부채", "debt", "현금", "cash"]
        )
        if financial_kw:
            try:
                facts = get_company_facts(cik)
                metrics = {}
                concepts = [
                    ("Revenues", "매출"),
                    ("RevenueFromContractWithCustomerExcludingAssessedTax", "매출(계약)"),
                    ("NetIncomeLoss", "순이익"),
                    ("Assets", "총자산"),
                    ("Liabilities", "총부채"),
                    ("StockholdersEquity", "자기자본"),
                    ("EarningsPerShareBasic", "주당순이익(EPS)"),
                    ("CashAndCashEquivalentsAtCarryingValue", "현금성자산"),
                    ("OperatingIncomeLoss", "영업이익"),
                ]
                for concept, label in concepts:
                    metric = extract_financial_metric(facts, concept)
                    if metric:
                        metrics[label] = metric
                results["type"] = "financial"
                results["data"] = {"company": target, "metrics": metrics}
            except Exception as e:
                results["type"] = "error"
                results["data"] = str(e)
        else:
            try:
                info = get_company_info(cik)
                recent = info["filings"]["recent"]
                filings_list = []
                for i in range(min(15, len(recent["accessionNumber"]))):
                    filings_list.append({
                        "date": recent["filingDate"][i],
                        "form": recent["form"][i],
                        "description": recent.get("primaryDocDescription", [""])[i]
                        if i < len(recent.get("primaryDocDescription", [])) else "",
                        "accession": recent["accessionNumber"][i],
                        "doc": recent["primaryDocument"][i],
                    })
                results["type"] = "company_info"
                results["data"] = {
                    "name": info["name"], "cik": info["cik"],
                    "tickers": info.get("tickers", []),
                    "exchanges": info.get("exchanges", []),
                    "sic": info.get("sic", ""),
                    "sicDescription": info.get("sicDescription", ""),
                    "category": info.get("category", ""),
                    "stateOfIncorporation": info.get("stateOfIncorporation", ""),
                    "addresses": info.get("addresses", {}),
                    "phone": info.get("phone", ""),
                    "filings": filings_list,
                }
            except Exception as e:
                results["type"] = "error"
                results["data"] = str(e)

    elif target and isinstance(target, list):
        results["type"] = "company_list"
        results["data"] = target

    else:
        # fallback: 전문 검색
        try:
            data = search_filings(q)
            hits = data.get("hits", {})
            total = hits.get("total", {}).get("value", 0)
            filing_results = []
            for h in hits.get("hits", [])[:20]:
                s = h["_source"]
                filing_results.append({
                    "names": s.get("display_names", []),
                    "date": s.get("file_date", ""),
                    "form": s.get("form_type", ""),
                })
            results["type"] = "search"
            results["data"] = {"total": total, "results": filing_results}
        except Exception as e:
            results["type"] = "error"
            results["data"] = str(e)

    return results


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/ask", methods=["POST"])
def ask():
    data = request.get_json()
    question = data.get("question", "")
    if not question:
        return jsonify({"error": "질문을 입력해주세요"})
    result = parse_question(question)
    return jsonify(result)


@app.route("/api/company/<ticker>")
def company_detail(ticker):
    found = find_company(ticker)
    if not found or isinstance(found, list):
        return jsonify({"error": "회사를 찾을 수 없습니다"})
    return jsonify(get_company_info(found["cik_str"]))


@app.route("/api/financials/<ticker>")
def financials(ticker):
    found = find_company(ticker)
    if not found or isinstance(found, list):
        return jsonify({"error": "회사를 찾을 수 없습니다"})
    return jsonify(get_company_facts(found["cik_str"]))


if __name__ == "__main__":
    import os
    port = int(os.environ.get("PORT", 5000))
    debug = os.environ.get("FLASK_DEBUG", "0") == "1"
    app.run(debug=debug, host="0.0.0.0", port=port)
