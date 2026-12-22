"""专辑"线索"不许编：专名来历、封面画面、评分人数、无名氏口碑一律删。

真实事故：聊 Candy Claws《Ceres & Calypso in the Deep Time》时，模型写道
"Ceres 和 Calypso 是两颗小行星的名字""封面和内页往远古海床、化石与浮游生物走"
"RateYourMusic 上它拿到 3.87 分（两万六千多条评分）"——本轮抓到的 RYM 摘要里
既没有分数也没有人数，封面更是没有任何来源。

提示词已经点名禁掉这四类，但模型会为了"把步骤填满"继续编，所以这里锁住确定性的
`ChatAgent._fact_guard()`：按句删除，宁可少一句。
"""
import pytest

from src.agent.chat_agent import ChatAgent


BAD = (
    "《Ceres & Calypso in the Deep Time》是 Candy Claws 的作品，2013 年发行，"
    "走的是梦幻流行和噪音流行交织的路子。"
    "RateYourMusic 上它拿到 3.87 分（两万六千多条评分），评价两极，"
    "有人觉得旋律抓耳到不行，也有人嫌它铺得太满、低频和鼓压得人喘不过气。"
    "这张的母题是深时，标题里的 Ceres 和 Calypso 是两颗小行星的名字，"
    "封面和内页的视觉也往一片远古海床、化石与浮游生物的方向走。"
    "曲目之间靠环境音和短小的过渡段串起来，开头和收尾都像慢慢沉入又浮出水面。"
    "你第一次听这张，是被哪种处理抓住？"
)


def test_invented_clues_are_removed():
    out = ChatAgent._fact_guard(BAD)
    for bad in ("3.87", "两万六千", "评价两极", "小行星", "封面和内页", "远古海床"):
        assert bad not in out
    # 能听出来的结构线索要留下
    assert "梦幻流行和噪音流行" in out
    assert "过渡段" in out and out.rstrip().endswith("？")


@pytest.mark.parametrize("sent", [
    "标题取自某部 1968 年的科幻小说。",
    "专辑名来自主唱小时候住的那条街。",
    "封面由他们的朋友用胶片拍成。",
    "这张被很多人认为是他们最好的一张。",
    "它在豆瓣拿到 8.9 分。",
    "前卫摇滚圈里评价两极。",
])
def test_specific_unverifiable_claims_are_dropped(sent):
    out = ChatAgent._fact_guard("鼓很稳。" + sent + "你更吃哪段？")
    assert sent not in out
    assert "鼓很稳。" in out and out.rstrip().endswith("？")


# ---------- 分数只认两处来源 ----------

def test_score_without_source_is_dropped():
    assert "8.6" not in ChatAgent._fact_guard("Pitchfork 给了 8.6 分。")


def test_score_backed_by_this_round_material_survives():
    ed = {"hits": [{"site": "Pitchfork", "summary": "Pitchfork 评分 8.6。Best New Music.",
                    "excerpts": []}]}
    assert "8.6" in ChatAgent._fact_guard("Pitchfork 给了 8.6 分。", ed)


def test_score_not_matching_material_is_dropped():
    ed = {"hits": [{"site": "Pitchfork", "summary": "Pitchfork 评分 8.6。", "excerpts": []}]}
    assert "9.1" not in ChatAgent._fact_guard("Pitchfork 给了 9.1 分。", ed)


def test_his_own_rating_is_not_treated_as_invented():
    text = "你给过它 3.9，说很有夏日感。"
    assert "3.9" in ChatAgent._fact_guard(text, None, {"stars": 3.9, "body": "很有夏日感"})


def test_rating_count_is_always_dropped():
    """人数与"多少条评分"本机从来拿不到，出现就是编的。"""
    assert "两万" not in ChatAgent._fact_guard("这张有两万三千条评分。")


# ---------- 不误伤 ----------

def test_normal_listening_sentences_survive():
    text = ("鼓在第二拍跳过后半截，落得很稳。人声被混响裹住，像从水下传来。"
            "整张是一条线，中间靠两段环境音换气。你更吃哪一面？")
    assert ChatAgent._fact_guard(text) == text


def test_refusing_to_guess_is_also_noise():
    """实测模型会写"至于标题和封面，我不打算硬猜它对应哪颗星"——同样是自述，删。"""
    text = "这张的母题是深时间。至于标题和封面，我不打算硬猜它对应哪颗星或哪段神话。鼓很稳。"
    out = ChatAgent._scrub(text)
    assert "硬猜" not in out and "母题是深时间" in out and "鼓很稳" in out
