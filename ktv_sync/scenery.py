"""Extract a small visual theme locally; never send full lyrics to video search."""
import re

# Label, literal imagery, English search, Chinese search. Stable queries share cache.
THEMES = (
    ("雨夜", r"下雨|雨夜|雨滴|雨水|雨中|大雨|细雨|雨声|rain", "rainy city night cinematic scenery", "雨夜 街道 空镜 风景"),
    ("海边", r"大海|海边|海浪|海岸|海风|海洋|沙滩|海面|ocean|beach|sea\b", "ocean waves coast cinematic scenery", "海边 海浪 空镜 风景"),
    ("星空", r"星空|星河|星辰|星光|银河|宇宙|月光|月亮|starry|moon", "starry night sky landscape timelapse", "星空 银河 延时 空镜"),
    ("雪景", r"下雪|雪花|白雪|风雪|雪山|冰雪|冬天|冬季|snow|winter", "snow winter forest cinematic scenery", "冬天 雪景 森林 空镜"),
    ("黄昏", r"夕阳|落日|日落|黄昏|晚霞|余晖|sunset|dusk", "sunset golden hour landscape scenery", "日落 黄昏 空镜 风景"),
    ("城市夜景", r"霓虹|城市|街灯|路灯|夜色|夜晚|街道|街头|都市|高楼|city|neon", "city night lights cinematic scenery", "城市 夜景 空镜"),
    ("山野", r"高山|山川|山峰|山谷|群山|远山|山野|草原|mountain|valley", "mountain valley aerial cinematic scenery", "山川 山谷 航拍 空镜"),
    ("森林", r"森林|树林|树叶|落叶|枫叶|秋天|秋季|forest|autumn", "forest autumn leaves cinematic scenery", "森林 秋天 空镜 风景"),
    ("旅途", r"公路|远方|旅途|旅行|流浪|火车|列车|车站|road|journey|train", "open road journey landscape cinematic scenery", "公路 旅途 风景 空镜"),
    ("田野", r"田野|田间|麦田|稻田|故乡|家乡|村庄|乡间|河流|小河|field|countryside", "countryside fields river cinematic scenery", "田野 河流 乡间 空镜"),
)
DEFAULT = ("自然风景", "", "nature landscape cinematic scenery", "自然风景 航拍 空镜")
NON_VISUAL = re.compile(r"纯音|音频|hi.?res|无损|黑胶|黑屏|静态|歌词版|歌词视频|lyrics? video|lyric video|audio.only|visualizer", re.I)
CREDITS = re.compile(r"^\s*(作词|作曲|编曲|制作|混音|录音|监制|出品|发行|版权|词|曲|lyrics?\s*by|composed\s*by)\s*[:：]", re.I)
UNWANTED = re.compile(r"教程|教学|解说|游戏|绿幕|素材下载|tutorial|gameplay|reaction|green.screen", re.I)
VISUAL = re.compile(r"空镜|风景|航拍|延时|景色|实拍|landscape|scenery|cinematic|aerial|timelapse|time.lapse|ocean|waves|forest|mountain|sunset|rain|city|nature|snow|sky", re.I)


def theme_for(track, lyrics=None):
    lines = (lyrics or {}).get("lines", []) if isinstance(lyrics, dict) else []
    texts = []
    for line in lines[:800]:
        value = line.get("text", "") if isinstance(line, dict) else ""
        if isinstance(value, str) and not CREDITS.search(value):
            texts.append(value[:300])
    text = "\n".join(dict.fromkeys(texts))[:16000].casefold()
    title = str(track.get("title", ""))[:300].casefold()
    scores = [(min(20, len(re.findall(row[1], text))) * 3 + len(re.findall(row[1], title)), row) for row in THEMES]
    score, theme = max(scores, key=lambda pair: pair[0])
    return theme if score else DEFAULT


def scenic_title(title):
    return bool(VISUAL.search(title) and not NON_VISUAL.search(title) and not UNWANTED.search(title))
