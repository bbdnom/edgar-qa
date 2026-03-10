from flask import Flask, render_template, request, jsonify
import requests
import re
import json

app = Flask(__name__)

EDGAR_HEADERS = {"User-Agent": "hemannkim research@test.com"}
COMPANY_TICKERS_CACHE = None


def load_company_tickers():
    """SEC company tickers JSON 캐시 로드"""
    global COMPANY_TICKERS_CACHE
    if COMPANY_TICKERS_CACHE is None:
        try:
            r = requests.get(
                "https://www.sec.gov/files/company_tickers.json",
                headers=EDGAR_HEADERS,
                timeout=10,
            )
            data = r.json()
            COMPANY_TICKERS_CACHE = list(data.values())
        except Exception:
            COMPANY_TICKERS_CACHE = []
    return COMPANY_TICKERS_CACHE


def find_company(query):
    """회사명 또는 티커로 CIK 검색"""
    tickers = load_company_tickers()
    query_upper = query.upper().strip()
    # 티커 정확 매치
    for c in tickers:
        if c["ticker"].upper() == query_upper:
            return c
    # 회사명 부분 매치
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
    """회사 기본 정보 + 최근 공시"""
    url = f"https://data.sec.gov/submissions/CIK{pad_cik(cik)}.json"
    r = requests.get(url, headers=EDGAR_HEADERS, timeout=15)
    return r.json()


def get_company_facts(cik):
    """XBRL 재무 데이터"""
    url = f"https://data.sec.gov/api/xbrl/companyfacts/CIK{pad_cik(cik)}.json"
    r = requests.get(url, headers=EDGAR_HEADERS, timeout=15)
    return r.json()


def search_filings(q, forms="", start_date="", end_date=""):
    """EDGAR 전문 검색"""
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


def extract_financial_metric(facts, concept, taxonomy="us-gaap"):
    """재무 항목에서 최근 데이터 추출"""
    try:
        concept_data = facts["facts"][taxonomy][concept]
        units = concept_data["units"]
        unit_key = list(units.keys())[0]
        entries = units[unit_key]
        # 10-K, 10-Q 필터링 후 최근순 정렬
        filtered = [e for e in entries if e.get("form") in ("10-K", "10-Q")]
        filtered.sort(key=lambda x: x.get("end", ""), reverse=True)
        return {
            "label": concept_data.get("label", concept),
            "unit": unit_key,
            "recent": filtered[:8],
        }
    except (KeyError, IndexError):
        return None


def parse_question(question):
    """질문을 분석하여 적절한 EDGAR API 호출"""
    q = question.strip()
    results = {"type": "", "data": None, "query": q}

    # 1. 회사 검색 패턴
    company_match = re.search(
        r"(?:about|info|정보|회사|기업|what is|tell me about)\s+(.+)",
        q,
        re.IGNORECASE,
    )

    # 2. 재무 데이터 패턴
    financial_match = re.search(
        r"(?:매출|revenue|수익|profit|순이익|net income|자산|assets|부채|debt|EPS|주당)"
        r".*?(?:of|의|for)?\s*(.+?)(?:\?|$)",
        q,
        re.IGNORECASE,
    )

    # 3. 공시 검색 패턴
    filing_match = re.search(
        r"(?:filing|공시|보고서|10-K|10-Q|8-K|F-1|S-1|IPO|상장)",
        q,
        re.IGNORECASE,
    )

    # 4. 전문 검색 패턴
    search_match = re.search(
        r'(?:search|검색|찾아|find|who|어떤|which).*["\']?(.+?)["\']?$',
        q,
        re.IGNORECASE,
    )

    # 티커/회사명 추출 시도
    ticker_match = re.search(r"\b([A-Z]{1,5})\b", q)
    # 한글 회사명이나 영문 회사명
    name_patterns = re.findall(r"(?:Apple|Tesla|Microsoft|Google|Amazon|Meta|Netflix|"
                                r"AAPL|TSLA|MSFT|GOOG|AMZN|META|NFLX|NVDA|"
                                r"[A-Z][a-z]+(?:\s+[A-Z][a-z]+)*)", q)

    # 검색 대상 회사 찾기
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

    # 질문 유형별 처리
    # 검색/공시 키워드가 있고 따옴표 검색어가 있으면 → 전문 검색 우선
    has_quoted = bool(re.findall(r'["\u201c\u201d](.+?)["\u201c\u201d]', q))
    if (filing_match or search_match) and has_quoted:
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

    if target and not isinstance(target, list):
        cik = target["cik_str"]

        if financial_match or any(
            kw in q.lower()
            for kw in [
                "매출", "revenue", "수익", "profit", "순이익", "income",
                "자산", "asset", "재무", "financial", "eps", "주당",
                "부채", "debt", "현금", "cash",
            ]
        ):
            # 재무 데이터 요청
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
                results["data"] = {
                    "company": target,
                    "metrics": metrics,
                }
            except Exception as e:
                results["type"] = "error"
                results["data"] = str(e)

        else:
            # 회사 기본 정보 + 최근 공시
            try:
                info = get_company_info(cik)
                recent = info["filings"]["recent"]
                filings_list = []
                for i in range(min(15, len(recent["accessionNumber"]))):
                    filings_list.append({
                        "date": recent["filingDate"][i],
                        "form": recent["form"][i],
                        "description": recent.get("primaryDocDescription", [""])[i]
                        if i < len(recent.get("primaryDocDescription", []))
                        else "",
                        "accession": recent["accessionNumber"][i],
                        "doc": recent["primaryDocument"][i],
                    })
                results["type"] = "company_info"
                results["data"] = {
                    "name": info["name"],
                    "cik": info["cik"],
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

    elif filing_match or search_match:
        # 전문 검색
        search_q = q
        forms = ""
        # 양식 유형 추출
        form_match = re.search(r"\b(10-K|10-Q|8-K|F-1|S-1|20-F|6-K)\b", q, re.IGNORECASE)
        if form_match:
            forms = form_match.group(1).upper()
        # 따옴표 안 검색어
        quoted = re.findall(r'["\'](.+?)["\']', q)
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

    else:
        # 기본: 회사 검색 시도
        words = re.findall(r"\w+", q)
        for word in words:
            if len(word) >= 2:
                found = find_company(word)
                if found and not isinstance(found, list):
                    target = found
                    break
        if target:
            try:
                info = get_company_info(target["cik_str"])
                recent = info["filings"]["recent"]
                filings_list = []
                for i in range(min(10, len(recent["accessionNumber"]))):
                    filings_list.append({
                        "date": recent["filingDate"][i],
                        "form": recent["form"][i],
                        "description": recent.get("primaryDocDescription", [""])[i]
                        if i < len(recent.get("primaryDocDescription", []))
                        else "",
                        "accession": recent["accessionNumber"][i],
                        "doc": recent["primaryDocument"][i],
                    })
                results["type"] = "company_info"
                results["data"] = {
                    "name": info["name"],
                    "cik": info["cik"],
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
        else:
            # 최후: 전문 검색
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
    cik = found["cik_str"]
    info = get_company_info(cik)
    return jsonify(info)


@app.route("/api/financials/<ticker>")
def financials(ticker):
    found = find_company(ticker)
    if not found or isinstance(found, list):
        return jsonify({"error": "회사를 찾을 수 없습니다"})
    cik = found["cik_str"]
    facts = get_company_facts(cik)
    return jsonify(facts)


if __name__ == "__main__":
    import os
    port = int(os.environ.get("PORT", 5000))
    debug = os.environ.get("FLASK_DEBUG", "0") == "1"
    app.run(debug=debug, host="0.0.0.0", port=port)
