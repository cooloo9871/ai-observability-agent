"""信件裡的時間一律是 TIMEZONE 設定的時區（預設 Asia/Taipei），而且都由程式換算，不交給 LLM 算。

給 LLM 的資料先換好（local）；LLM 寫回來的文字若還有 UTC 就再換一次（prose）；
指令和查詢語法裡的時間參數改寫成同一個時刻的本地寫法（2026-12-29T11:58:36+08:00），只在確定安全的位置改（for_query）。
"""
import re
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import settings

UTC = timezone.utc
NAMES = {"Asia/Taipei": "台灣時間"}


def zone_of(name):
    try:
        return ZoneInfo(name)
    except (KeyError, ValueError, OSError):
        if name == "Asia/Taipei":   # 就算執行環境沒有時區資料也不退回 UTC；台灣沒有日光節約時間，固定 +8 就是正確的
            return timezone(timedelta(hours=8), name)
        raise SystemExit(f"TIMEZONE 設定不正確：找不到時區 {name!r}，要寫成 Asia/Taipei 這種名稱") from None


ZONE = zone_of(settings.TIMEZONE)


def _now():
    return datetime.fromtimestamp(time.time(), UTC)


def offset(at=None):
    """ZONE 在 at 這個時刻與 UTC 的差距，寫成 +08:00。"""
    minutes = int((at or _now()).astimezone(ZONE).utcoffset().total_seconds() // 60)
    return f"{'-' if minutes < 0 else '+'}{abs(minutes) // 60:02d}:{abs(minutes) % 60:02d}"


def label():
    """寫在信裡和提示詞裡的時區名稱，例如「台灣時間（UTC+8）」。"""
    sign, hours, minutes = offset()[0], int(offset()[1:3]), offset()[4:]
    return f"{NAMES.get(settings.TIMEZONE, settings.TIMEZONE)}（UTC{sign}{hours}{'' if minutes == '00' else ':' + minutes}）"


def now_text():
    return _text(_now().astimezone(ZONE), True)


def at(epoch):
    """Unix 時間 -> 本地時間的文字。"""
    return _text(datetime.fromtimestamp(epoch, ZONE), True)


def _text(at, seconds):
    return at.strftime("%Y-%m-%d %H:%M:%S" if seconds else "%Y-%m-%d %H:%M")


_DATE = r"\d{4}-\d{2}-\d{2}"
_SECONDS = r"(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d(?:[.,]\d{1,9})?"
_CLOCK = r"(?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d(?:[.,]\d{1,9})?)?"
_UTC = r"(?:UTC|GMT)"
_NAME = r"A-Za-z0-9_"
# 前面緊接著名稱、路徑、另一段數字（00:11:22:33）或 name- 的不算時間；Z- 和數字- 例外，那是「03:58:36Z-03:58:37Z」這種範圍
_START = rf"(?<![{_NAME}./])(?<!\d:)(?<![^Z\d\s]-)"
_TS = re.compile(
    _START
    # 帶數字時區的完整時間：2026-12-29T12:58:36+09:00
    + rf"(?:(?P<d1>{_DATE})(?P<s1>[T ])(?P<c1>{_SECONDS})(?P<o1>\s?[+-](?:[01]\d|2[0-3]):?[0-5]\d)(?![\d:])(?:\s{_UTC}(?![{_NAME}+-]))?"
    # 其他：日期可有可無，後面的 Z、UTC、(UTC) 或前面的「UTC 」代表 UTC；都沒有就是沒標時區
    + rf"|(?P<pre>{_UTC}(?:\s*時間)?[\s:：]{{0,2}})?(?:(?P<d2>{_DATE})(?P<s2>[T ]))?(?P<c2>{_CLOCK})(?![\d:])"
    + rf"(?P<m2>Z(?![{_NAME}])|\s?{_UTC}(?![{_NAME}+-])|\s?[（(]\s*{_UTC}\s*[)）])?)")
_JOIN = re.compile(r"\s*(?:到|至|~|～|–|—|-|→|to|and|和|與|及|、)\s*")


def _token(m):
    """比對結果 -> dict。zone：None 沒標時區、UTC、或它自己帶的時區；skip：看起來像時區其實不是，原樣保留。"""
    if m.group("c1"):
        sign, digits = m.group("o1").strip()[0], re.sub(r"\D", "", m.group("o1"))
        zone = timezone((1 if sign == "+" else -1) * timedelta(hours=int(digits[:2]), minutes=int(digits[2:])))
        t = {"date": m.group("d1"), "sep": m.group("s1"), "clock": m.group("c1"), "zone": zone,
             "skip": sign == "-" and m.group("s1") == " "}   # 「11:58:36-12:00」是一段時間，不是時區
    else:
        t = {"date": m.group("d2"), "sep": m.group("s2"), "clock": m.group("c2"),
             "zone": UTC if m.group("m2") or m.group("pre") else None, "skip": False}
    t["clock"], _, fraction = t["clock"].replace(",", ".").partition(".")
    t["fraction"] = "." + fraction[:3] if fraction else ""
    return t


def _has(seen, text):
    return re.search(rf"(?<![\d:]){re.escape(text)}(?![\d:])", seen) is not None


def _mislabelled(seen, converted, written):
    """LLM 看到的資料都已經是本地時間。它寫的「UTC」時間若換算後在資料裡找不到、原樣卻找得到，就是把本地時間多標了 Z。"""
    return bool(seen) and not _has(seen, converted) and _has(seen, written)


def _one(t, raw, anchor, seen, prose):
    """換算一個時間，回傳 (文字, 新的基準)。anchor 是前一個有日期的時間，只有時分秒的時間靠它決定日期。"""
    zone, clock = t["zone"], t["clock"]
    if zone is None or t["skip"]:
        if prose and t["date"] and t["sep"] == "T" and not t["skip"]:
            return f"{t['date']} {clock}{t['fraction']}", anchor
        return raw, anchor
    seconds = clock.count(":") == 2
    h, m, s = (int(x) for x in (clock + ":00").split(":")[:3])
    if t["date"]:
        try:
            naive = datetime(*(int(x) for x in t["date"].split("-")), h, m, s)
        except ValueError:
            return raw, anchor
        at = naive.replace(tzinfo=zone).astimezone(ZONE)
        if zone is UTC and _mislabelled(seen, _text(at, seconds), _text(naive, seconds)):
            at = naive.replace(tzinfo=ZONE)
        return _text(at, seconds) + t["fraction"], at
    if anchor:      # 離基準最近的那一天，「23:59:58Z 到 00:00:03Z」才會算到隔天
        day = anchor.astimezone(zone).date()
        at = min((datetime(day.year, day.month, day.day, h, m, s, tzinfo=zone) + timedelta(days=d) for d in (-1, 0, 1)),
                 key=lambda x: abs(x - anchor))
    else:           # 沒有日期可參考：告警講的是剛發生的事，取最近一次出現這個時分秒的時刻
        limit = _now() + timedelta(minutes=5)
        day = limit.astimezone(zone).date()
        at = datetime(day.year, day.month, day.day, h, m, s, tzinfo=zone)
        at -= timedelta(days=1) * (at > limit)
    here = at.astimezone(ZONE)
    short = here.strftime("%H:%M:%S" if seconds else "%H:%M")
    if zone is UTC and _mislabelled(seen, short, clock):
        return clock + t["fraction"], anchor
    same_day = here.date() == (anchor.astimezone(ZONE).date() if anchor else at.date())
    return (short if same_day else _text(here, seconds)) + t["fraction"], at   # 換算後跨日就把日期寫出來


def _rewrite(text, seen=None, prose=False):
    found = [(m, _token(m)) for m in _TS.finditer(text)]
    if prose:       # 「03:58:36Z 到 03:58:37」：範圍的兩端是同一個時區
        for (m1, a), (m2, b) in zip(found, found[1:]):
            if _JOIN.fullmatch(text[m1.end():m2.start()]) and (a["zone"] is None) != (b["zone"] is None) and not (a["skip"] or b["skip"]):
                a["zone"] = b["zone"] = a["zone"] or b["zone"]
    out, pos, anchor = [], 0, None
    for m, t in found:
        new, anchor = _one(t, m.group(), anchor, seen, prose)
        out += [text[pos:m.start()], new]
        pos = m.end()
    return "".join(out) + text[pos:]


def local(text):
    """程式查到的資料（K8s 物件、Events、log、指標）：所有標了時區的時間都換成本地時間。沒標時區的不動，無從得知它是哪個時區。"""
    return _rewrite(text)


# ---------- 指令和查詢語法 ----------
_Q_TIME = re.compile(rf"(?<![{_NAME}.+-])(?P<d>{_DATE})(?:[T ](?P<c>\d{{2}}(?::\d{{2}}(?::\d{{2}}(?:\.\d+)?)?)?))?"
                     r"(?P<z>Z|(?:[+-]|%2B)\d{2}:?\d{2})?(?![\d:])")
_ABSOLUTE = rf"{_DATE}(?:[T ]\d{{2}}(?::\d{{2}}(?::\d{{2}}(?:\.\d+)?)?)?)?(?:Z|(?:[+-]|%2B)\d{{2}}:?\d{{2}})?"
_TIME_FILTER = rf"_time:\s*(?:[<>]=?\s*)?(?:[\[(][^\])\n]*[\])]|{_ABSOLUTE}|\S+)"
_URL_KEY = rf"(?<![{_NAME}])(?:start|end|time)=[\"']?{_ABSOLUTE}"
# 只有這三種位置的時間會被改寫，其他位置（SQL、YAML 的值、名稱……）不確定對方接受什麼寫法，一律不動
_SPOT = re.compile(rf"(?P<since>--since-time(?:=|\s+)[\"']?{_ABSOLUTE})|(?P<filter>{_TIME_FILTER})|(?P<key>{_URL_KEY})")
_DATA = re.compile(r"--data-urlencode|(?<![\w-])(?:-d|--data(?:-raw|-binary|-ascii)?)(?=[\s=])")
PLAIN, ENCODED, AS_WRITTEN = ("+", True), ("%2B", False), ("+", False)   # (時區的正號怎麼寫, 要不要把 Z 換成本地時間)


def _carrier(text, pos):
    """pos 這個位置的文字是怎麼送出去的，決定時區的 + 能不能直接寫。看不出來回傳 None。"""
    line = re.split(r"(?<!\\)\n", text[:pos])[-1]
    sent = list(_DATA.finditer(line))
    if sent and sent[-1].group() == "--data-urlencode":
        return PLAIN                      # curl 會編碼，+ 不會變成空白
    if sent:                              # -d 原樣送出：表單裡的 + 會被當成空白，要寫成 %2B；JSON 不會
        return AS_WRITTEN if line[sent[-1].end():].lstrip(" ='\"")[:1] in ("{", "[") else ENCODED
    if re.search(r"https?://[^\s'\"]*\?[^'\"]*$", line):
        return ENCODED                    # 直接寫在網址裡
    return None


def _param(m, seen, sign, convert):
    """參數裡的一個絕對時間，改寫後指的必須是同一個時刻。

    沒寫時區：補上本地的時區，不補的話對方會當成 UTC 或它自己的時區。
    Z：convert 時換成本地時間加時區（2026-12-29T03:58:36Z -> 2026-12-29T11:58:36+08:00）；本地時間被誤標成 Z 的只換掉 Z。
    """
    date, clock, zone = m.group("d"), m.group("c") or "", m.group("z")
    whole, _, fraction = clock.partition(".")
    parts = (whole.split(":") + ["00", "00"])[:3] if clock else ["00", "00", "00"]
    try:
        naive = datetime(*(int(x) for x in date.split("-")), *(int(x) for x in parts))
    except ValueError:
        return m.group()

    def written(at):
        text = at.strftime(("%Y-%m-%d", "%Y-%m-%dT%H", "%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S")[len(whole.split(":")) if clock else 0])
        return text + ("." + fraction if fraction else "") + offset(at).replace("+", sign)
    if zone is None:
        return written(naive.replace(tzinfo=ZONE))
    if zone != "Z":
        return m.group()
    at = naive.replace(tzinfo=UTC).astimezone(ZONE)
    if whole.count(":") == 2 and _mislabelled(seen, _text(at, True), _text(naive, True)):
        return written(naive.replace(tzinfo=ZONE))
    exact = clock and (":" in clock or at.utcoffset().total_seconds() % 3600 == 0)   # 2026-12-29Z 是 UTC 的一整天，換不成本地的一整天
    return written(at) if convert and exact else m.group()


def for_query(text, seen=None, mail=False):
    """指令或查詢語法裡的時間參數：改寫後必須是同一個時刻。

    mail=False（LLM 呼叫工具的查詢）：只替 _time: 裡沒寫時區的時間補上時區，LLM 照抄本地時間時常常不帶。
    mail=True（寫進信裡給人複製的）：kubectl --since-time、LogsQL 的 _time:、curl --data-urlencode 的時間參數，
    連 Z 也換成本地時間加時區，信裡才不會還有 UTC。直接寫在網址或 -d 裡的不能有 +，Z 保留，要補時區時寫成 %2B。
    """
    def spot(m):
        if m.group("since"):
            how = PLAIN if mail else None
        elif not mail:
            how = AS_WRITTEN if m.group("filter") else None
        else:
            how = _carrier(text, m.start()) or (PLAIN if m.group("filter") else None)
        return _Q_TIME.sub(lambda t: _param(t, seen, *how), m.group()) if how else m.group()
    return _SPOT.sub(spot, text)


# ---------- LLM 寫的文字 ----------
# 句子裡夾帶的指令片段：反引號、--flag 值、_time: 篩選、網址參數。這些照 for_query 處理，不當成句子換算
_INLINE = re.compile(r"`[^`\n]+`|--[A-Za-z][\w-]*(?:=|\s+)(?:\"[^\"\n]*\"|'[^'\n]*'|[^\s\"'，。；、）)]+)|" + _TIME_FILTER + "|" + _URL_KEY)


def prose(text, seen=None):
    """LLM 寫的句子：殘留的 UTC 換成本地時間；seen 是它看過的所有資料，用來認出誤標成 UTC 的本地時間。"""
    kept = []

    def keep(m):
        kept.append(for_query(m.group(), seen, True))
        return f"\x00{len(kept) - 1}\x00"
    out = _rewrite(_INLINE.sub(keep, text), seen, True)
    return re.sub(r"\x00(\d+)\x00", lambda m: kept[int(m.group(1))], out)


def localize(result, seen=None):
    """LLM 的結論：說明文字換成本地時間，指令裡的時間改寫成帶時區的本地時間。直接修改 result。"""
    for k in ("title", "summary", "root_cause"):
        if isinstance(result.get(k), str):
            result[k] = prose(result[k], seen)
    if isinstance(result.get("verify"), str):
        result["verify"] = for_query(result["verify"], seen, True)
    if isinstance(result.get("evidence"), list):
        result["evidence"] = [prose(x, seen) if isinstance(x, str) else x for x in result["evidence"]]
    solution = result.get("solution")
    if isinstance(solution, str):
        result["solution"] = prose(solution, seen)
    for i, x in enumerate(solution if isinstance(solution, list) else []):
        if isinstance(x, str):
            solution[i] = prose(x, seen)
        elif isinstance(x, dict):
            if isinstance(x.get("step"), str):
                x["step"] = prose(x["step"], seen)
            if isinstance(x.get("command"), str):
                x["command"] = for_query(x["command"], seen, True)
    return result
