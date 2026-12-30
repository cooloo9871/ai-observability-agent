"""組成信件並透過 SMTP 寄出。"""
import html
import os
import re
import smtplib
import ssl
from email.message import EmailMessage

import settings
import tz
from mask import mask

READ_ONLY = re.compile(r"^\s*kubectl\s+(?:-n\s+\S+\s+|--namespace[= ]\S+\s+)?(get|describe|logs|wait|top|events|explain|version|api-resources|rollout\s+(status|history)|auth\s+can-i)\b")


def is_read_only(cmd):
    parts = cmd.split("&&")
    return all(READ_ONLY.match(p) and not re.search(r"[;&`>]|\$\(|\|\s*(xargs|sh|bash|kubectl)", p) for p in parts)


# 刪掉就救不回來的動作：PVC、PV、namespace，或直接刪檔案
DESTROYS_DATA = re.compile(r"\bdelete\b.*\b(pvc|pv|persistentvolumeclaims?|persistentvolumes?|ns|namespaces?)\b|\brm\s+-\w*r|\b(destroy|drop\s+(database|table))\b", re.I)

NO_CLUSTER = "未標示叢集"
NOTE = "注意"
PLACE = "對象"   # 由程式查 K8s 得到的告警對象位置
LEFTOVER = "殘留的告警規則"   # 由程式查到的事實：規則來源、服務現況、刪除紀錄（見 orphan.py）

# 信件中固定使用英文的名詞，不論 LLM 怎麼寫都會統一
TERMS = {"容器": "container", "節點": "Node", "映像檔": "image", "命名空間": "namespace", "名稱空間": "namespace"}


def unify_terms(text):
    for zh, en in TERMS.items():
        text = re.sub(rf"{en}\s*[（(]\s*{zh}\s*[）)]|{zh}\s*[（(]\s*{en}\s*[）)]", en, text, flags=re.I)
        text = re.sub(rf"(?<=[^\W_])[ \t]*{zh}", " " + en, text)      # 前後接文字時補空白
        text = re.sub(rf"{zh}", en, text)
        text = re.sub(rf"{en}(?=[\u4e00-\u9fff])", en + " ", text)
    return text


def label_names(title, sections):
    """標題提到告警對象卻沒寫類型時補上，例如 app 連不到 DB -> container app 連不到 DB。"""
    title = unify_terms(title)       # 先把「節點 w3」統一成 Node w3，才不會重複補上類型
    place = next((x for t, x in sections if t == PLACE), "")
    kinds = {}
    for part in re.split(r" / |\n", place):
        kind, _, names = part.partition(" ")
        for n in names.split("、"):
            if n and not kind.startswith("…"):
                kinds.setdefault(n, kind)
    for n in sorted(kinds, key=len, reverse=True):
        m = re.search(rf"(?<![\w./-]){re.escape(n)}(?![\w./-])", title, flags=re.A)
        after = "|".join([re.escape(kinds[n])] + [zh for zh, en in TERMS.items() if en.lower() == kinds[n].lower()])
        if m and re.match(rf"\s*({after})(?![A-Za-z])", title[m.end():], flags=re.I):   # 類型寫在名稱後面，例如 w3 節點
            continue
        if m and not re.search(r"(namespace|Deployment|StatefulSet|DaemonSet|ReplicaSet|Job|Pod|container|Service|HPA|PVC|Node|ConfigMap|叢集|主機名稱|image)\s*$", title[:m.start()], flags=re.I):
            head = title[:m.start()]
            title = head + (" " if re.search(r"[\w]$", head) else "") + f"{kinds[n]} {title[m.start():]}"
    return title


def _list(v):
    return v if isinstance(v, list) else [v] if v else []


def _with_context(cmd, cluster):
    """設定 KUBECTL_CONTEXT=true 時，在 kubectl 後面加上 --context。"""
    if not cluster or not settings.KUBECTL_CONTEXT or "--context" in cmd:
        return cmd
    return re.sub(r"(^|[|;&(]\s*|\n)kubectl(?= )", rf"\1kubectl --context {cluster}", cmd)


def _solution(result, cluster=None):
    out = [f"# 以下指令請在叢集 {cluster} 執行"] if cluster and "kubectl" in str(result.get("solution")) else []
    i = 0
    for x in _list(result.get("solution")):
        x = x if isinstance(x, dict) else {"step": str(x)}
        if x.get("heading"):   # 程式加的小標題，用來分開「主要做法／備選」這類段落
            out.append(f"\n■ {x.get('step', '')}")
            continue
        i += 1
        out.append(f"{i}. {x.get('step', '')}")
        cmd = str(x.get("command") or "").strip()
        if cmd:
            if x.get("check"):
                out.append(f"# 注意：這個指令沒有通過自動檢查（{x['check'][:150]}）")
            if x.get("safe"):   # 程式產生、只讀取叢集的指令（例如把物件匯出成備份檔）
                pass
            elif DESTROYS_DATA.search(cmd):
                out.append("# 會永久刪除資料，執行前請確認有備份或其他完好的副本")
            elif not is_read_only(cmd):
                out.append("# 會變更環境，執行前請確認")
            out.append(_with_context(cmd, cluster) + "\n")   # 不縮排，多行指令才能直接複製執行
    return "\n".join(out).strip()


def render(title, context, result, sections, cluster=None):
    """回傳 (純文字, HTML)。result 為 None 代表 AI 分析失敗，改附上查到的原始資料。"""
    if result:
        blocks = [(t, tz.local(x)) for t, x in sections if t in (PLACE, NOTE, LEFTOVER)]   # AI 寫的欄位在 analyze 已經換算過
        blocks += [("問題", str(result.get("summary", ""))),
                  (f"原因（AI 信心：{result.get('confidence', '未提供')}）", str(result.get("root_cause", ""))),
                  ("解決方法", _solution(result, cluster)),
                  ("確認已修復", _with_context(str(result.get("verify") or ""), cluster))]   # 判斷依據只寫進 log
    else:
        blocks = [("AI 分析失敗", "以下是系統查到的原始資料，請人工判斷。"), ("觸發的告警", tz.local(context))]
        blocks += [(t, tz.local(x)[:2500]) for t, x in sections]
    blocks = [(t, unify_terms(mask(x))) for t, x in blocks if x]
    title = unify_terms(mask(title))
    zone = f"信中的時間都是{tz.label()}。"
    text = title + "\n\n" + "\n\n".join(f"【{t}】\n{x}" for t, x in blocks) + "\n\n" + zone
    rows = ""
    for t, x in blocks:
        style = "white-space:pre-wrap;line-height:1.6;font-size:14px;color:#111827;"
        if t in ("解決方法", "確認已修復"):
            style += "font-family:monospace;background:#eef6ee;border-left:4px solid #2e7d32;padding:10px;"
        elif t == "觸發的告警":
            style += "font-size:12px;color:#6b7280;"
        rows += (f'<h3 style="margin:18px 0 6px;font-size:15px;color:#1f2937">{html.escape(t)}</h3>'
                 f'<div style="{style}">{html.escape(x)}</div>')
    page = (f'<div style="max-width:760px;font-family:sans-serif"><h2 style="font-size:18px">{html.escape(title)}</h2>{rows}'
            f'<p style="margin:22px 0 0;font-size:12px;color:#6b7280">{html.escape(zone)}</p></div>')
    return text, page


def tls_context():
    """預設用公開 CA 驗證；Secret 裡有 ca.crt 就一併信任；SMTP_TLS_SKIP_VERIFY=true 則不驗證。"""
    ctx = ssl.create_default_context()
    if settings.SMTP_TLS_SKIP_VERIFY:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    elif os.path.exists(settings.SMTP_CA_FILE):
        try:
            ctx.load_verify_locations(cafile=settings.SMTP_CA_FILE)
        except ssl.SSLError as e:
            raise ValueError(f"{settings.SMTP_CA_FILE} 不是有效的 PEM 憑證: {e}") from e
    return ctx


def login(timeout=30):
    """連上 SMTP server、切換到加密連線並登入。"""
    s = smtplib.SMTP(settings.SMTP_HOST, settings.SMTP_PORT, timeout=timeout)
    try:
        s.starttls(context=tls_context())
        s.login(settings.SMTP_USER, settings.SMTP_PASSWORD)
    except Exception:
        s.close()
        raise
    return s


def send(subject, text, page):
    m = EmailMessage()
    m["Subject"] = re.sub(r"[\r\n]+", " ", subject)[:200]
    m["From"] = settings.SMTP_USER
    m["To"] = ", ".join(settings.MAIL_TO)
    m.set_content(text)
    m.add_alternative(page, subtype="html")
    with login() as s:
        s.send_message(m)
