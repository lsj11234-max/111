import os, json, requests
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from openai import OpenAI

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
TAVILY_API_KEY = os.getenv("TAVILY_API_KEY", "")
CRM_WEBHOOK_URL = os.getenv("CRM_WEBHOOK_URL", "")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "")

client = OpenAI(api_key=OPENAI_API_KEY)
app = FastAPI()

WELCOME_TEXT = "안녕하세요. 도움행정사사무소 도우미입니다.\n도움이 필요한 내용을 입력해주세요."

# ---------- 유틸 ----------
def push_to_sheet(data: dict):
    if not CRM_WEBHOOK_URL or not WEBHOOK_SECRET:
        return
    payload = {**data, "token": WEBHOOK_SECRET}
    try:
        requests.post(CRM_WEBHOOK_URL, json=payload, timeout=5)
    except Exception as e:
        print("[시트 전송 오류]", e)

def need_web_search(text: str) -> bool:
    if not text: return False
    hot = ["검색", "최신", "최근", "오늘", "이번주", "이번 달", "올해", "변경", "개정", "뉴스", "속보"]
    return any(k in text for k in hot)

def tavily_search(query: str, max_results: int = 5) -> list:
    """Tavily 웹검색: [{title, url, content}]"""
    if not TAVILY_API_KEY:
        return []
    try:
        r = requests.post(
            "https://api.tavily.com/search",
            json={
                "api_key": TAVILY_API_KEY,
                "query": query,
                "search_depth": "advanced",
                "max_results": max_results,
                "include_answer": False,
                "include_raw_content": False
            },
            timeout=12
        )
        r.raise_for_status()
        data = r.json() or {}
        results = data.get("results", []) or []
        out = []
        for it in results:
            out.append({
                "title": it.get("title", "")[:200],
                "url": it.get("url", ""),
                "content": (it.get("content", "") or it.get("snippet", "") or "")[:700]
            })
        return out
    except Exception as e:
        print("[Tavily 오류]", e)
        return []

def build_messages(user_input: str, web_ctx: list):
    sys = (
        "당신은 도움행정사사무소의 상담 도우미입니다. "
        "법률·행정 절차는 신중하게, 사실과 절차를 우선으로 간결히 안내하세요. "
        "확실치 않으면 추정이라고 밝히고, 금액/수임료 견적은 제공하지 마세요."
    )
    msgs = [{"role":"system","content":sys}]
    if web_ctx:
        # 검색 요약을 컨텍스트로 앞에 제공
        ctx_lines = []
        for i, r in enumerate(web_ctx, 1):
            ctx_lines.append(f"[{i}] {r['title']}\n{r['content']}\nsource: {r['url']}")
        ctx = "다음은 최신 웹검색 요약입니다. 사실 확인에 활용하세요:\n\n" + "\n\n".join(ctx_lines)
        msgs.append({"role":"system","content":ctx})
    msgs.append({"role":"user","content":user_input})
    return msgs

def gpt_answer(user_input: str, web_ctx: list):
    messages = build_messages(user_input, web_ctx)
    resp = client.chat.completions.create(
        model="gpt-4o-mini",
        messages=messages,
        temperature=0.3,
        max_tokens=900
    )
    return resp.choices[0].message.content.strip()

def simple_text(text: str):
    return {
        "version": "2.0",
        "template": {
            "outputs": [{"simpleText": {"text": text}}]
        }
    }

# ---------- OpenBuilder 안전 파싱(파라미터로 JSON이 들어오는 케이스 흡수) ----------
def normalize_openbuilder_payload(data: dict) -> dict:
    params = ((data.get("action") or {}).get("params") or {})
    def _j(v):
        if isinstance(v, str):
            try: return json.loads(v)
            except: return None
        return v
    uj = _j(params.get("userRequest"))
    ij = _j(params.get("intent"))
    if uj: data["userRequest"] = uj
    if ij: data["intent"] = ij
    return data

# ---------- 라우팅 ----------
@app.get("/health")
def health():
    return {"ok": True}

@app.post("/message")
async def message(req: Request):
    try:
        data = await req.json()
        data = normalize_openbuilder_payload(data)

        user_obj = (data.get("userRequest", {}) or {}).get("user", {}) or {}
        uid = user_obj.get("id") or "anon"
        utter = ((data.get("userRequest", {}) or {}).get("utterance") or "").strip()
        intent = ((data.get("intent", {}) or {}).get("name") or "").lower()

        # 웰컴(입장) - utterance가 비었거나 intent=welcome
        if not utter or intent == "welcome":
            return JSONResponse(content=simple_text(WELCOME_TEXT))

        # 상담 예약 키워드 (예: 버튼 발화 “상담 예약”)
        if utter.replace(" ", "") in ("상담예약",):
            push_to_sheet({"type":"reservation","user_id":uid,"utterance":utter})
            return JSONResponse(content=simple_text("상담 예약이 접수되었습니다. 곧 연락드리겠습니다."))

        # 웹검색 필요 판단 → 검색 → 컨텍스트와 함께 GPT 답변
        web_ctx = tavily_search(utter, 5) if need_web_search(utter) else []
        answer = gpt_answer(utter, web_ctx)

        # 선택: 웹검색을 썼다면 끝에 출처 힌트(링크는 그대로 노출)
        if web_ctx:
            srcs = "\n".join([f"- {r['title']} ({r['url']})" for r in web_ctx[:3]])
            answer += f"\n\n—\n참고한 최근 자료:\n{srcs}"

        return JSONResponse(content=simple_text(answer))

    except Exception as e:
        return JSONResponse(content=simple_text(f"[오류] {e}"))
