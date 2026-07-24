"""
llm_rating.py - 把数据库里的数据组装成上下文，交给大模型生成评级点评

需要：
    pip install anthropic
    export ANTHROPIC_API_KEY=你的key      # Java类比：约等于 System.getenv("XXX_API_KEY")

设计上分两步，方便你后续替换/扩展：
    1. get_stock_context(code)  —— 纯数据组装，不依赖任何大模型SDK，单独测试很方便
    2. generate_comment_for_code(code) —— 调大模型API，如果没配key会抛清晰的错误提示

如果你想换成OpenAI或者其他模型，只需要改 _call_llm() 这一个函数，
其余部分（数据组装、prompt模板）都不用动 —— 这也是为什么要把"取数据"和"调模型"分成两层。
"""

import json
import os

from db import get_conn

SYSTEM_PROMPT = """你是一名严谨的证券分析师。基于用户提供的结构化数据（行情、财务指标、量化因子得分、
近期新闻标题），给出一段150字以内的评级点评，包含：
1. 一句话结论（这只股票值不值得关注）
2. 支撑结论的1-2个关键数据依据，如果近期新闻里有能解释数字变化的具体事件（比如业绩预告、
   行业事件、资金流向），优先引用它，而不是只复述财务数字
3. 一个需要注意的风险点
不要编造数据里没有的信息，新闻标题只是背景参考不代表你认可其准确性，不构成投资建议，语气客观克制。"""


def get_stock_context(code: str) -> dict:
    """把一只股票相关的所有数据拼成一个dict，作为大模型的输入上下文"""
    with get_conn() as conn:
        basic = conn.execute("SELECT * FROM stock_basic WHERE code=?", (code,)).fetchone()
        fin = conn.execute(
            "SELECT * FROM financial_indicator WHERE code=? ORDER BY report_date DESC LIMIT 2", (code,)
        ).fetchall()
        quotes = conn.execute(
            "SELECT * FROM daily_quote WHERE code=? ORDER BY trade_date DESC LIMIT 20", (code,)
        ).fetchall()
        rating = conn.execute(
            "SELECT * FROM stock_rating WHERE code=? ORDER BY rate_date DESC LIMIT 1", (code,)
        ).fetchone()
        news = conn.execute(
            "SELECT title, publish_time, source FROM stock_news WHERE code=? "
            "ORDER BY publish_time DESC LIMIT 10", (code,)
        ).fetchall()
        concepts = conn.execute(
            "SELECT concept_name FROM stock_concept WHERE code=?", (code,)
        ).fetchall()

    if not basic:
        raise ValueError(f"stock_basic 里找不到股票 {code}，请先跑 fetch_basic.py")

    return {
        "basic": dict(basic) if basic else None,
        "recent_financials": [dict(r) for r in fin],
        "recent_20d_quotes": [dict(r) for r in quotes],
        "factor_scores": dict(rating) if rating else None,
        # 只给标题不给正文：正文大多是行情播报噪音，标题足够大模型判断"发生了什么"，
        # 也省token；真要看正文，get_stock_context本身可以按需扩展。
        "recent_news_titles": [dict(r) for r in news],
        "concepts": [r["concept_name"] for r in concepts],
    }


def build_prompt(context: dict) -> str:
    """把context字典渲染成给大模型看的文本，用JSON格式，模型解析结构化数据很稳"""
    return f"请基于以下数据给出评级点评：\n\n{json.dumps(context, ensure_ascii=False, indent=2, default=str)}"


def _call_llm(prompt: str) -> str:
    """实际调用大模型API的地方，换模型只需要改这个函数"""
    try:
        import anthropic
    except ImportError:
        raise RuntimeError("请先安装SDK: pip install anthropic")

    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        raise RuntimeError("请先设置环境变量 ANTHROPIC_API_KEY")

    client = anthropic.Anthropic(api_key=api_key)
    resp = client.messages.create(
        model="claude-sonnet-5",
        max_tokens=300,
        system=SYSTEM_PROMPT,
        messages=[{"role": "user", "content": prompt}],
    )
    return resp.content[0].text


def generate_comment_for_code(code: str, rate_date: str = None) -> str:
    context = get_stock_context(code)
    prompt = build_prompt(context)
    return _call_llm(prompt)


if __name__ == "__main__":
    import sys

    code = sys.argv[1] if len(sys.argv) > 1 else "600519"
    print(f"=== {code} 的上下文数据 ===")
    ctx = get_stock_context(code)
    print(build_prompt(ctx))
    print("\n=== 大模型点评 ===")
    print(generate_comment_for_code(code))
