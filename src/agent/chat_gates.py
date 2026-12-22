"""聊专辑输出闸门：去自述式废话（scrub）、艺人锚定（anchor）、无来源断言过滤（fact_guard）。

从 ChatAgent 拆出（2.2）：纯文本规则，不依赖 KB/LLM，可独立测试。
"""
from __future__ import annotations

import re

from datetime import datetime

_META_SENT = re.compile(
    r"(不是|并非)(引用|转述)"
    r"|凭我(自己)?的(耳朵|音乐知识|经验)"
    r"|不(拿|用)你的口味(去)?(硬)?套"
    r"|不硬扯你的口味"
    r"|对不上号|同名作|那条页面"
    r"|库里没有能.{0,8}(跟|和|与).{0,8}对得上"
    r"|没(有)?[^，。；]{0,8}(原文|乐评|材料|资料)"
    r"|(这块|这段|这一块|这一点).{0,6}跳过"
    r"|(从|由).{0,22}(里|中)?(能|可以|会)?(读到|听出|看出|听得到)"
    r"|(把握|确定|了解)(不足|不够)"
    r"|(就|先)不(硬)?(说|写|展开)了"
    r"|不确定[^，。；]{0,8}(说|写|略|跳)"
    r"|先略过"
    r"|(还|也|暂时)?看(不|没)出"
    r"|(这张|它)?太新|(还)?太早"
    r"|不好说|难说"
    r"|(不打算|不想|不便|不好|不愿)(硬)?(猜|揣测|推测)"
    r"|至于(标题|封面|专名|线索).{0,10}(我就不|我不|不打算|不猜)"
    r"|(年份|年代|发行年|时间).{0,10}(对不上|不清楚|拿不准|记不准|不确定|说不准)"
    r"|(不硬报|不敢报|就不报了|没法报)"
    r"|(你)?手头.{0,8}(准确)?(年份|年代).{0,8}(告诉我|补充|说一声)"
)

_RETRIEVAL = re.compile(r"(没取到|没抓到|没有取到|取不到|没有拿到|没拿到|没找到|找不到|没查到|"
                      r"没材料|没有材料|没资料|没有资料|查不到)")

_MATERIAL = re.compile(r"(原文|乐评|评语|分数|页面|材料|链接|Pitchfork|RYM|RateYourMusic|两家)")

_INVENTED = re.compile(
    r"(取名|命名|得名)(自|于|来自)"
    r"|(标题|专辑名|名字|名称)(来自|取自|源于|出自|指的是)"
    r"|(取自|出自|源于|致敬于?).{0,14}(小说|电影|画作|油画|神话|圣经|传说|地名|人名|星)"
    r"|(小行星|矮行星|行星|卫星|恒星|星座|星系|天体)"
    r"|(封面|内页|封底|视觉设计|美术设计|插画|摄影).{0,18}(是|为|由|画|拍|呈现|走|用|出现|藏|像|朝)"
    r"|(采样|翻唱|interpolat)"
    r"|(评价|口碑|评论).{0,6}(两极|分裂|两半|一半|对半)"
    r"|很多人(心里|认为|觉得|说)"
    r"|(沉迷于|迷上了|一心想|决意|铁了心|专门为这张)"
    r"|(一批|一众|不少|很多|无数).{0,30}(音乐人|乐队|后辈|后来者|制作人).{0,12}(接着|跟着|往下|模仿|学|抄)"
    r"|(被|让).{0,6}(后辈|后来者|后摇乐队).{0,6}(奉为|当成|视作)"
    r"|(条|人次|个人)\s*(评分|评价|打分)|(评分|评价)(人数|条数)"
)

_IMPACT = re.compile(r"(这张|它)?(之后|后来).{0,20}(被|影响|带动|启发|改变|推动)"
                     r"|(影响|启发)了.{0,12}(一代|后来|之后)")

_SITE = re.compile(r"(Pitchfork|RateYourMusic|RYM|AllMusic|NME|滚石|The Quietus|Stereogum|"
                  r"豆瓣|网易云|知乎|维基|Wikipedia|Discogs|Bandcamp|Paste|PopMatters|"
                  r"卫报|MOJO|Uncut)", re.I)

_RATED = re.compile(r"(评分|打分|评了|给出|给了|给过|拿到|拿了|拿过|打出|得分)")

_SCORE_NUM = re.compile(r"(\d+(?:\.\d+)?)\s*(分|/\s*10|／\s*10|颗星|星)")

_EN_FIX = (
    (re.compile(r"\blo-?fi\b", re.I), "低保真"),
    (re.compile(r"\bpost-?rock\b", re.I), "后摇"),
    (re.compile(r"\bambient\b", re.I), "氛围"),
    (re.compile(r"\bindie\b", re.I), "独立"),
    (re.compile(r"\bvocals?\b", re.I), "人声"),
    (re.compile(r"\briff\b", re.I), "段落"),
    (re.compile(r"\bhook\b", re.I), "副歌"),
    (re.compile(r"\bmixing\b", re.I), "混音"),
)

_ORPHAN = re.compile(r"在?他(?:的)?(目录|作品序列|作品里|创作序列|唱片序列)")

def fact_guard(text: str, ed: dict | None = None,
                my: dict | None = None, year: int | None = None) -> str:
    """按句删掉没有来源的具体断言（专名来历/封面/评分人数/无来源分数）。"""
    if not text:
        return text
    blob = " ".join((h.get("summary") or "") + " " + " ".join(h.get("excerpts") or [])
                    for h in (ed or {}).get("hits") or [])
    backed: set[float] = set()
    for m in re.finditer(r"\d+(?:\.\d+)?", blob):
        try:
            backed.add(float(m.group(0)))
        except ValueError:
            pass
    if my and my.get("stars") is not None:
        backed.add(float(my["stars"]))
    if year:
        backed.add(float(year))

    paras: list[str] = []
    for para in re.split(r"\n\s*\n", text):
        kept: list[str] = []
        for sent in re.split(r"(?<=[。！？!?；;])", para):
            if not sent.strip():
                continue
            if _INVENTED.search(sent):
                continue
            if _IMPACT.search(sent):
                if year and int(year) > datetime.now().year - 5:
                    continue
            if _SITE.search(sent) or _RATED.search(sent):
                nums = [float(m.group(1)) for m in _SCORE_NUM.finditer(sent)]
                if nums and not any(n in backed for n in nums):
                    continue
            kept.append(sent)
        body = "".join(kept).strip()
        if body:
            paras.append(body)
    return "\n\n".join(paras).strip()

def anchor(text: str, artist: str) -> str:
    if not text or not artist:
        return text
    return _ORPHAN.sub(f"在 {artist} 的作品序列里", text)

def scrub(text: str) -> str:
    """删掉自述式废话，并压掉因此留下的空段与空行。不限制段数、不强制提问。"""
    if not text:
        return text

    def _bad(s: str) -> bool:
        if _META_SENT.search(s):
            return True
        return bool(_RETRIEVAL.search(s) and _MATERIAL.search(s))

    raw = re.split(r"(?<=[。！？!?；;])", text)
    kept = [s for s in raw if s.strip() and not _bad(s)]
    out = "".join(kept)
    for pat, zh in _EN_FIX:
        out = pat.sub(zh, out)
    out = re.sub(r"(?<=[\u4e00-\u9fff])[ \t]+(?=[\u4e00-\u9fff])", "", out)
    paras = [p.strip() for p in re.split(r"\n\s*\n", out) if p.strip()]
    paras = [re.sub(r"[ \t]+", " ", p) for p in paras]
    return "\n\n".join(paras).strip()
