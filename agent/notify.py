"""組成信件並透過 SMTP 寄出。"""
import html
import re
import smtplib
import ssl
from email.message import EmailMessage

import settings
from mask import mask

READ_ONLY = re.compile(r"^\s*kubectl\s+(?:-n\s+\S+\s+|--namespace[= ]\S+\s+)?(get|describe|logs|top|events|explain|version|api-resources|rollout\s+(status|history)|auth\s+can-i)\b")


def is_read_only(cmd):
    return bool(READ_ONLY.match(cmd)) and not re.search(r"[;&`>]|\$\(|\|\s*(xargs|sh|bash|kubectl)", cmd)


def _list(v):
    return [str(x) for x in v] if isinstance(v, list) else [str(v)] if v else []


def render(title, context, result, steps, sections):
    """回傳 (純文字, HTML)。result 為 None 代表 AI 分析失敗，改附上查到的原始資料。"""
    blocks = [("告警內容", context)]
    if result:
        blocks += [("發生什麼事", str(result.get("summary", ""))),
                   (f"可能原因（信心：{result.get('confidence', '未提供')}）", str(result.get("root_cause", ""))),
                   ("影響範圍", str(result.get("impact", ""))),
                   ("證據", "\n".join("• " + x for x in _list(result.get("evidence")))),
                   ("建議處理", "\n".join("• " + x for x in _list(result.get("suggestions")))),
                   ("建議指令（AI 產生，執行前請確認）", "\n".join(
                       x + ("" if is_read_only(x) else "    # ⚠ 會變更環境") for x in _list(result.get("commands"))))]
        if steps:
            blocks.append(("AI 追查過程", "\n".join(f"{i}. {s}" for i, s in enumerate(steps, 1))))
    else:
        blocks.append(("AI 分析失敗", "以下是系統查到的原始資料，請人工判斷。"))
        blocks += [(t, x[:2500]) for t, x in sections]
    blocks = [(t, mask(x)) for t, x in blocks if x]
    text = title + "\n\n" + "\n\n".join(f"【{t}】\n{x}" for t, x in blocks)
    mono = ("建議指令", "AI 追查過程", "告警內容")
    rows = "".join(
        f'<h3 style="margin:18px 0 6px;font-size:15px;color:#1f2937">{html.escape(t)}</h3>'
        f'<div style="white-space:pre-wrap;line-height:1.6;font-size:14px;color:#111827;'
        + ("font-family:monospace;font-size:13px;background:#f3f4f6;padding:10px;border-radius:6px;"
           if t.startswith(mono) or not result else "")
        + f'">{html.escape(x)}</div>' for t, x in blocks)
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
