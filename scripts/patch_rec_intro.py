"""把推荐卡片的「介绍 + 理由」双段式写进 recommend_agent。"""
import pathlib

p = pathlib.Path("src/agent/recommend_agent.py")
s = p.read_text()

old_start = '''    def _explain(self, cands: list[Candidate], profile: PreferenceProfile,
                 mode: str | None = None, artist: str | None = None) -> list[Candidate]:
        top = cands[:5]
        if not top:
            return cands
        if self.llm and self.llm.available:
            try:
                payload = "\\n".join(
                    f"{i}. 《{c.title}》{c.artist}（{c.year or '?'}·{'/'.join(c.genres)}）"
                    for i, c in enumerate(top, 1))
                quotes = "；".join(f"“{q}”" for q in profile.praise_themes[:3]) or "无"
                data = self.llm.json(
                    prompts.REC_REASON_SYSTEM,
                    f"用户画像：{self.kb.analyzer.brief()}\\n用户原话：{quotes}\\n候选：{payload}",
                    max_tokens=1800)   # 推理型模型的 thinking 也吃这个预算
                if isinstance(data, list):
                    for item in data:
                        idx = int(item.get("index", 0)) - 1
                        if 0 <= idx < len(top) and item.get("reason"):
                            top[idx].reason = str(item["reason"])[:80]
                else:
                    self._llm_notes.append(f"理由 JSON 形状不符（{type(data).__name__}），已用规则理由")
            except Exception as e:
                self._llm_notes.append(f"模型写理由失败，退回规则理由：{type(e).__name__}: {e}")
        for i, c in enumerate(top):
            if not c.reason:
                c.reason = self._rule_reason(c, profile, i, mode, artist)
            c.evidence = self._evidence(c, profile)
        return cands'''

new_block = '''    def _explain(self, cands: list[Candidate], profile: PreferenceProfile,
                 mode: str | None = None, artist: str | None = None,
                 text: str = "") -> list[Candidate]:
        top = cands[:5]
        if not top:
            return cands

        # 前三张补一点外部资料：写"介绍"时才能给到具体的关联（成员、制作、同源），
        # 而不是每张都只有"库里还没有"这一句。只抓 3 张，控制请求量与等待时间。
        snippets: dict[int, str] = {}
        for i, c in enumerate(top[:3]):
            try:
                ext = tools.tool_web_research(self.kb, c.title, c.artist, c.mb_rg_id)
            except Exception:
                ext = None
            if ext and ext.get("summary"):
                snippets[i] = f"[{ext.get('provider')}] {ext['summary'][:320]}"

        if self.llm and self.llm.available:
            try:
                payload = ""
                for i, c in enumerate(top):
                    payload += (f"{i+1}. 《{c.title}》{c.artist}"
                                f"（{c.year or '?'}·{'/'.join(c.genres)}）")
                    if i in snippets:
                        payload += f"\\n   外部资料：{snippets[i]}"
                    payload += "\\n"
                quotes = "；".join(f"“{q}”" for q in profile.praise_themes[:3]) or "无"
                data = self.llm.json(
                    prompts.REC_REASON_SYSTEM,
                    f"用户说：{text or '给我推荐'}\\n用户画像：{self.kb.analyzer.brief()}\\n"
                    f"用户原话：{quotes}\\n候选：\\n{payload}",
                    max_tokens=2400)   # 推理型模型的 thinking 也吃这个预算
                if isinstance(data, list):
                    for item in data:
                        idx = int(item.get("index", 0)) - 1
                        if not (0 <= idx < len(top)):
                            continue
                        if item.get("reason"):
                            top[idx].reason = str(item["reason"])[:80]
                        if item.get("intro"):
                            top[idx].intro = str(item["intro"])[:110]
                else:
                    self._llm_notes.append(f"理由 JSON 形状不符（{type(data).__name__}），已用规则理由")
            except Exception as e:
                self._llm_notes.append(f"模型写理由失败，退回规则理由：{type(e).__name__}: {e}")

        for i, c in enumerate(top):
            if not c.reason:
                c.reason = self._rule_reason(c, profile, i, mode, artist)
            if not c.intro:
                c.intro = self._rule_intro(c, snippets.get(i))
            c.evidence = self._evidence(c, profile)
        return cands

    @staticmethod
    def _rule_intro(c: Candidate, snippet: str | None = None) -> str:
        """没有模型时的介绍：只用已知字段拼，不编事实。"""
        bits = []
        if c.year:
            bits.append(f"{c.year} 年")
        if c.genres:
            bits.append("／".join(c.genres[:2]))
        head = f"{c.artist}" + (" 的 " + "·".join(bits) if bits else "")
        if c.mb_score is not None:
            head += f"，MusicBrainz {c.mb_score:g}/5"
        if snippet:
            tail = snippet.split("] ", 1)[-1].strip()
            return (head + "。" + tail[:70]).strip()
        return head + "。"'''

assert old_start in s, "锚点未命中"
s = s.replace(old_start, new_block, 1)

# 调用处补 text
s = s.replace('cands = self._explain(cands, profile, plan.get("mode"), filters.get("artist"))',
              'cands = self._explain(cands, profile, plan.get("mode"), filters.get("artist"), text)')
p.write_text(s)
print("_explain 已重写为双段式")
