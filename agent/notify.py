"""組成信件並透過 SMTP 寄出。"""
import html
import re
import smtplib
import ssl
from email.message import EmailMessage

import settings
from mask import mask

READ_ONLY = re.compile(r"^\s*kubectl\s+(?:-n\s+\S+\s+|--namespace[= ]\S+\s+)?(get|describe|logs|wait|top|events|explain|version|api-resources|rollout\s+(status|history)|auth\s+can-i)\b")


def is_read_only(cmd):
    parts = cmd.split("&&")
    return all(READ_ONLY.match(p) and not re.search(r"[;&`>]|\$\(|\|\s*(xargs|sh|bash|kubectl)", p) for p in parts)


# 信件中固定使用英文的名詞，不論 LLM 怎麼寫都會統一
TERMS = {"容器": "container", "節點": "Node", "映像檔": "image", "命名空間": "namespace", "名稱空間": "namespace"}


def unify_terms(text):
    for zh, en in TERMS.items():
        text = re.sub(rf"{en}\s*[（(]\s*{zh}\s*[）)]|{zh}\s*[（(]\s*{en}\s*[）)]", en, text, flags=re.I)
        text = re.sub(rf"(?<=[^\W_])[ \t]*{zh}", " " + en, text)      # 前後接文字時補空白
        text = re.sub(rf"{zh}", en, text)
        text = re.sub(rf"{en}(?=[\u4e00-\u9fff])", en + " ", text)
    return text


def _list(v):
    return v if isinstance(v, list) else [v] if v else []


def _solution(result):
    out = []
    for i, x in enumerate(_list(result.get("solution")), 1):
        x = x if isinstance(x, dict) else {"step": str(x)}
        out.append(f"{i}. {x.get('step', '')}")
        cmd = str(x.get("command") or "").strip()
        if cmd:
            if x.get("check"):
                out.append(f"# 注意：這個指令沒有通過自動檢查（{x['check'][:150]}）")
            if not is_read_only(cmd):
                out.append("# 會變更環境，執行前請確認")
            out.append(cmd + "\n")   # 不縮排，多行指令才能直接複製執行
    return "\n".join(out).rstrip()


def render(title, context, result, sections):
    """回傳 (純文字, HTML)。result 為 None 代表 AI 分析失敗，改附上查到的原始資料。"""
    if result:
        blocks = [("問題", str(result.get("summary", ""))),
                  (f"原因（AI 信心：{result.get('confidence', '未提供')}）", str(result.get("root_cause", ""))),
                  ("解決方法", _solution(result)),
                  ("確認已修復", str(result.get("verify") or "")),
                  ("判斷依據", "\n".join("• " + str(x) for x in _list(result.get("evidence"))[:4])),
                  ("觸發的告警", context)]
    else:
        blocks = [("AI 分析失敗", "以下是系統查到的原始資料，請人工判斷。"), ("觸發的告警", context)]
        blocks += [(t, x[:2500]) for t, x in sections]
    blocks = [(t, unify_terms(mask(x))) for t, x in blocks if x]
    title = unify_terms(mask(title))
    text = title + "\n\n" + "\n\n".join(f"【{t}】\n{x}" for t, x in blocks)
    rows = ""
    for t, x in blocks:
        style = "white-space:pre-wrap;line-height:1.6;font-size:14px;color:#111827;"
        if t in ("解決方法", "確認已修復"):
            style += "font-family:monospace;background:#eef6ee;border-left:4px solid #2e7d32;padding:10px;"
        elif t in ("判斷依據", "觸發的告警"):
            style += "font-size:12px;color:#6b7280;"
        rows += (f'<h3 style="margin:18px 0 6px;font-size:15px;color:#1f2937">{html.escape(t)}</h3>'
                 f'<div style="{style}">{html.escape(x)}</div>')
    page = f'<div style="max-width:760px;font-family:sans-serif"><h2 style="font-size:18px">{html.escape(title)}</h2>{rows}</div>'
    return text, page


def send(subject, text, page):
    m = EmailMessage()
    m["Subject"] = re.sub(r"[\r\n]+", " ", subject)[:200]
    m["From"] = settings.SMTP_USER
    m["To"] = ", ".join(settings.MAIL_TO)
    m.set_content(text)
    m.add_alternative(page, subtype="html")
    with smtplib.SMTP(settings.SMTP_HOST, settings.SMTP_PORT, timeout=30) as s:
        s.starttls(context=ssl.create_default_context())
        s.login(settings.SMTP_USER, settings.SMTP_PASSWORD)
        s.send_message(m)
