"""所有設定都來自環境變數，密碼與 API key 來自掛載的 Secret 檔案。"""
import os


def _file(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return ""


def _int(name, default):
    return int(os.environ.get(name) or default)


VM_URL = os.environ.get("VM_URL", "http://vmsingle-vmsingle.monitoring.svc:8428").rstrip("/")
VMALERT_URL = os.environ.get("VMALERT_URL", "http://vmalert-vmalert.monitoring.svc:8080").rstrip("/")
VL_URL = os.environ.get("VL_URL", "http://vlsingle-vlsingle.monitoring.svc:9428").rstrip("/")

CLUSTER_NAME = os.environ.get("CLUSTER_NAME", "").strip()       # 這個 Pod 所在的叢集；沒有 cluster 標籤的資料都算它的
KUBECTL_CONTEXT = os.environ.get("KUBECTL_CONTEXT", "").lower() == "true"   # 信件中的 kubectl 加上 --context <叢集名稱>
COLLECT_INTERVAL = _int("COLLECT_INTERVAL", 60)
K8S_STATE_PROJECT = os.environ.get("K8S_STATE_PROJECT", "1")     # K8s 狀態存在 VictoriaLogs 的獨立 tenant，不會混進一般 log

LLM_URL = os.environ.get("LLM_URL", "").rstrip("/")
LLM_MODEL = os.environ.get("LLM_MODEL", "")
LLM_API_KEY = _file(os.environ.get("LLM_API_KEY_FILE", "/secrets/llm/api-key"))
LLM_TIMEOUT = _int("LLM_TIMEOUT", 90)
LLM_MAX_TOKENS = _int("LLM_MAX_TOKENS", 4096)           # 避免模型偶爾生成停不下來
MAX_TOOL_ROUNDS = _int("MAX_TOOL_ROUNDS", 5)
ANALYSIS_BUDGET = _int("ANALYSIS_BUDGET", 300)
LLM_CHECK_INTERVAL = _int("LLM_CHECK_INTERVAL", 300)     # 定期確認 LLM 可用（含 tool calling），0 = 關閉
LLM_CHECK_TIMEOUT = _int("LLM_CHECK_TIMEOUT", 20)

SMTP_HOST = os.environ.get("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = _int("SMTP_PORT", 587)
SMTP_USER = os.environ.get("SMTP_USER", "")
SMTP_PASSWORD = _file(os.environ.get("SMTP_PASSWORD_FILE", "/secrets/smtp/password"))
SMTP_CA_FILE = os.environ.get("SMTP_CA_FILE", "/secrets/smtp/ca.crt")      # 內部 CA 憑證，檔案存在才會使用
SMTP_TLS_SKIP_VERIFY = os.environ.get("SMTP_TLS_SKIP_VERIFY", "").strip().lower() == "true"
MAIL_TO = [x.strip() for x in os.environ.get("MAIL_TO", "").split(",") if x.strip()]

DEDUPE_SECONDS = _int("DEDUPE_SECONDS", 14400)          # 同一事件多久內不重複寄信
BATCH_SECONDS = _int("BATCH_SECONDS", 60)                # 等待相關告警到齊再一起分析
PATROL_INTERVAL = _int("PATROL_INTERVAL", 3600)          # 0 = 關閉巡檢
PATROL_REPEAT_SECONDS = _int("PATROL_REPEAT_SECONDS", 86400)
EXCLUDE_NAMESPACES = {x.strip() for x in os.environ.get("EXCLUDE_NAMESPACES", "").split(",") if x.strip()}

QUERIES_FILE = os.environ.get("QUERIES_FILE", "/config/queries.toml")
KNOWLEDGE_FILE = os.environ.get("KNOWLEDGE_FILE", "/config/knowledge.md")
RUNBOOK_FILE = os.environ.get("RUNBOOK_FILE", "/config/runbook.md")
PORT = _int("PORT", 8080)
TIMEZONE = os.environ.get("TIMEZONE", "").strip() or "Asia/Taipei"   # 信件裡所有時間使用的時區（IANA 名稱）
