# -*- coding: utf-8 -*-
"""服务端多语言支持。

设计要点：
- 以中文原文作为 key，翻译缺失时自动回落中文，避免启动报错；
- 每个语言一个 lang_XX.py 模块，导出 DICT（中文 -> 译文）；
- 语言选择持久化到 server_config.json 的 lang 字段（由 server.py 负责读写）。
"""

import locale

# 语言清单：(code, 本地自称)
LANGUAGES = [
    ('zh', '中文'),
    ('zh-Hant', '繁體中文'),
    ('en', 'English'),
    ('ja', '日本語'),
    ('ko', '한국어'),
    ('fr', 'Français'),
    ('de', 'Deutsch'),
    ('es', 'Español'),
    ('it', 'Italiano'),
    ('pt', 'Português'),
    ('ru', 'Русский'),
    ('ar', 'العربية'),
    ('th', 'ไทย'),
]

LANG_CODES = [c for c, _ in LANGUAGES]
LANG_NAMES = dict(LANGUAGES)

_current = 'zh'
_cache = {}


def _load(lang):
    """按需加载语言模块，缺失返回空字典。"""
    if lang in _cache:
        return _cache[lang]
    data = {}
    module_name = 'lang_' + lang.replace('-', '_').lower()
    try:
        module = __import__(module_name, fromlist=['DICT'])
        data = getattr(module, 'DICT', {}) or {}
    except Exception:
        data = {}
    _cache[lang] = data
    return data


def _load_all():
    """显式引用全部语言模块，便于 PyInstaller 打包时收集依赖。"""
    for lang in LANG_CODES:
        if lang != 'zh':
            _load(lang)


# 静态引用：PyInstaller 只收集代码里能静态发现的模块
try:
    from lang_zh_hant import DICT as _D_ZH_HANT  # noqa: F401
except Exception:
    _D_ZH_HANT = None
try:
    from lang_en import DICT as _D_EN  # noqa: F401
except Exception:
    _D_EN = None
try:
    from lang_ja import DICT as _D_JA  # noqa: F401
except Exception:
    _D_JA = None
try:
    from lang_ko import DICT as _D_KO  # noqa: F401
except Exception:
    _D_KO = None
try:
    from lang_fr import DICT as _D_FR  # noqa: F401
except Exception:
    _D_FR = None
try:
    from lang_de import DICT as _D_DE  # noqa: F401
except Exception:
    _D_DE = None
try:
    from lang_es import DICT as _D_ES  # noqa: F401
except Exception:
    _D_ES = None
try:
    from lang_it import DICT as _D_IT  # noqa: F401
except Exception:
    _D_IT = None
try:
    from lang_pt import DICT as _D_PT  # noqa: F401
except Exception:
    _D_PT = None
try:
    from lang_ru import DICT as _D_RU  # noqa: F401
except Exception:
    _D_RU = None
try:
    from lang_ar import DICT as _D_AR  # noqa: F401
except Exception:
    _D_AR = None
try:
    from lang_th import DICT as _D_TH  # noqa: F401
except Exception:
    _D_TH = None


def system_language():
    """按 Windows 系统语言猜测默认语言，识别不了时用英文。"""
    try:
        tag = (locale.getdefaultlocale()[0] or '').replace('_', '-')
    except Exception:
        tag = ''
    if not tag:
        try:
            import ctypes
            lang_id = ctypes.windll.kernel32.GetUserDefaultUILanguage()
            primary = lang_id & 0x3FF
            table = {
                0x04: 'zh', 0x11: 'ja', 0x12: 'ko', 0x09: 'en', 0x0C: 'fr',
                0x07: 'de', 0x0A: 'es', 0x10: 'it', 0x16: 'pt', 0x19: 'ru',
                0x01: 'ar', 0x1E: 'th',
            }
            code = table.get(primary, 'en')
            if code == 'zh':
                return 'zh-Hant' if _is_traditional(lang_id) else 'zh'
            return code
        except Exception:
            return 'en'
    low = tag.lower()
    if low.startswith('zh') or low.startswith('chinese'):
        if 'hant' in low or '-tw' in low or '-hk' in low or '-mo' in low \
                or 'taiwan' in low or 'hong kong' in low or 'traditional' in low:
            return 'zh-Hant'
        return 'zh'
    primary = low.split('-')[0]
    for code in LANG_CODES:
        if code.lower() == primary:
            return code
    return 'en'


def _is_traditional(lang_id):
    # 台湾(0x0404)、香港(0x0C04)、澳门(0x1404) 使用繁体
    return lang_id in (0x0404, 0x0C04, 0x1404)


def get_language():
    return _current


def set_language(code):
    """切换当前语言；未知语言码回落中文。"""
    global _current
    if code not in LANG_CODES:
        code = 'zh'
    _current = code
    if code != 'zh':
        _load(code)
    return _current


def t(text, **kwargs):
    """取当前语言文案；支持 {name} 占位符。"""
    if _current == 'zh':
        out = text
    else:
        dict_ = _load(_current)
        out = dict_.get(text) or text
    if kwargs:
        try:
            out = out.format(**kwargs)
        except Exception:
            pass
    return out


def is_translated(text):
    """判断当前语言是否有该文案的翻译（调试用）。"""
    if _current == 'zh':
        return True
    return text in _load(_current)
