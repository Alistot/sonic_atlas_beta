"""前端拆分完整性守卫（2026-12-22 事故回归）。

Phase 7 拆分 web/index.html 时遗漏了 addUser()，send() 在置 busy/禁用按钮
之后调用它抛 ReferenceError（pageerror 不进 console，静默卡死发送）。
本测试静态交叉检查 web/js 里所有裸调用标识符都有定义，防止同类遗漏。
"""
import re
from pathlib import Path

WEB_JS = Path(__file__).resolve().parent.parent / "web" / "js"

KEYWORDS = {"if", "for", "while", "switch", "catch", "function", "return",
            "typeof", "new", "delete", "void", "in", "of", "do", "else",
            "await", "async", "yield"}
BUILTINS = {"document", "window", "App", "fetch", "localStorage", "sessionStorage",
            "crypto", "JSON", "Math", "console", "setTimeout", "clearTimeout",
            "setInterval", "clearInterval", "Number", "String", "Array", "Object",
            "Boolean", "Date", "RegExp", "Error", "TypeError", "Promise", "Map",
            "Set", "structuredClone", "matchMedia", "requestAnimationFrame",
            "cancelAnimationFrame", "getComputedStyle", "FormData", "URL",
            "URLSearchParams", "history", "location", "navigator", "alert",
            "confirm", "parseInt", "parseFloat", "isNaN", "encodeURIComponent",
            "decodeURIComponent", "TextDecoder", "TextEncoder", "AbortController",
            "CustomEvent", "Event", "MutationObserver", "IntersectionObserver",
            "Blob", "FileReader", "escape", "unescape", "onEvent"}


def _collect_definitions(src: str) -> set[str]:
    defs = set(re.findall(r'\b(?:function|const|let|var|class)\s+([A-Za-z_$][\w$]*)', src))
    # 解构：const { esc, fmtStars } = App;  /  const {a, b: c} = ...
    for m in re.finditer(r'\b(?:const|let|var)\s*\{([^}]*)\}\s*=', src):
        for part in m.group(1).split(','):
            part = part.strip().split(':')[0].strip()
            if re.fullmatch(r'[A-Za-z_$][\w$]*', part):
                defs.add(part)
    defs |= {f"App.{m}" for m in re.findall(r'App\.([A-Za-z_$][\w$]*)\s*=', src)}
    return defs


def _strip_comments(src: str) -> str:
    """去掉 /* */ 与 // 注释，避免注释里的示例调用（如 sse()）误报。"""
    src = re.sub(r'/\*.*?\*/', ' ', src, flags=re.S)
    src = re.sub(r'(?m)(?<!:)//[^\n]*', ' ', src)
    return src


def test_no_undefined_identifier_calls_in_frontend_js():
    """web/js 中每个裸调用 ident( ) 必须在**本文件内**有定义（防拆分遗漏事故）。

    2026-12-29 事故：api.js 的 dimensionChips 内裸引用 esc/DIM_NAMES——
    其他文件有 const esc = App.esc，全局合集检查因此漏报；实际运行时
    esc 在 api.js 作用域内不存在，带维度数据的专辑详情全部读取失败。
    每个模块都是 IIFE，跨文件共享只能走 App.xxx，所以按文件检查才准确。
    """
    files = sorted(WEB_JS.glob("*.js"))
    assert files, "web/js 目录不存在或为空"

    missing: list[str] = []
    for f in files:
        src = _strip_comments(f.read_text(encoding="utf-8"))
        defs = _collect_definitions(src)
        for m in re.finditer(r'(?<![\w$.])([A-Za-z_$][\w$]*)\s*\(', src):
            ident = m.group(1)
            if ident in defs or ident in BUILTINS or ident in KEYWORDS:
                continue
            line_no = src[:m.start()].count("\n") + 1
            missing.append(f"{f.name}:{line_no} 调用了未定义的 {ident}()")

    assert not missing, "前端存在未定义标识符调用（拆分遗漏）：\n" + "\n".join(missing)


def test_send_flow_critical_functions_exist():
    """send() 链路上的关键函数必须真实存在（曾因 addUser 缺失卡死发送）。"""
    chat = (WEB_JS / "chat.js").read_text(encoding="utf-8")
    for fn in ("addUser", "addAgent", "addNotice", "autoGrow", "send", "traceItemHtml"):
        assert re.search(rf'function {fn}\b', chat), f"chat.js 缺少关键函数 {fn}"
    api = (WEB_JS / "api.js").read_text(encoding="utf-8")
    for fn in ("esc", "readSSE", "dimensionChips"):
        assert f"App.{fn}" in api, f"api.js 缺少共享工具 {fn}"


def _js_bundle_hash() -> str:
    import hashlib
    h = hashlib.sha1()
    for f in sorted(WEB_JS.glob("*.js")):
        h.update(f.read_bytes())
    return h.hexdigest()[:10]


def test_index_html_script_version_matches_js_hash():
    """index.html 的 script ?v= 必须与 js 内容 hash 一致（2026-12-29 缓存事故：
    api.js 已修复但浏览器仍缓存旧版，用户持续看到已修复的报错）。改 js 后必须
    同步更新 index.html 里的版本参数。"""
    import hashlib
    web = WEB_JS.parent
    html = (web / "index.html").read_text(encoding="utf-8")
    current = _js_bundle_hash()
    srcs = re.findall(r'<script src="js/[^"]+?\?v=([a-f0-9]{10})"', html)
    assert len(srcs) == len(re.findall(r'<script src="js/', html)), \
        "index.html 有 script 标签没带 ?v= 版本参数（浏览器会缓存旧 JS）"
    bad = {s for s in srcs if s != current}
    assert not bad, (
        f"index.html 的 script 版本参数 {bad} 与当前 JS 内容 hash {current} 不一致；"
        f"改了 web/js 后请把 index.html 里所有 ?v= 更新为 {current}")
