"""資料送給 LLM 或寄出之前，先遮罩敏感內容。"""
import re

_KEY = r"(?:[\w.-]*(?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key|credential)[\w.-]*)"

_RULES = [
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S), "[私鑰已遮罩]"),
    (re.compile(r"\beyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]*"), "[JWT 已遮罩]"),
    (re.compile(r"(?i)\b(bearer|basic)\s+[\w.~+/=-]{8,}"), r"\1 ***"),
    (re.compile(r"(\b[a-z][a-z0-9+.-]*://[^\s:/@]*):[^\s/@]+@", re.I), r"\1:***@"),
    (re.compile(r"\b(?:sk-[\w-]{16,}|gh[pousr]_\w{20,}|AKIA[0-9A-Z]{16}|xox[abprs]-[\w-]{10,})"), "***"),
    # key=value、key: value、"key":"value"（含跳脫的引號）
    (re.compile(r"(?i)(" + _KEY + r"""\\?["']?\s*[=:]\s*)(\\?["'])(.*?)\2"""), r"\1\2***\2"),
    (re.compile(r"(?i)(" + _KEY + r"""\s*[=:]\s*)(?!\\?["'*])[^\s,;&"'}]+"""), r"\1***"),
    (re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]*[a-zA-Z]\b"), "[email 已遮罩]"),
]
_NAME = re.compile(_KEY + "$", re.I)


def secret_name(name):
    """欄位名稱看起來是密碼、token 這類：整個值都不該送出去（值裡有空白時，上面的規則只遮得到第一段）。"""
    return bool(_NAME.match(name))


def mask(text):
    for pattern, repl in _RULES:
        text = pattern.sub(repl, text)
    return text
