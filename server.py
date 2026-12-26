#!/usr/bin/env python3
"""B站UP主视频速览 Web 服务 - 支持登录+关注UP主+AI概括+字幕"""

import json, re, hashlib, time, io, base64, os, threading
from http.server import HTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs, urlencode
import requests

try:
    import qrcode
    QR_AVAILABLE = True
except:
    QR_AVAILABLE = False

try:
    from PIL import Image
    PIL_AVAILABLE = True
except:
    PIL_AVAILABLE = False

PORT = int(os.environ.get('PORT', 3457))

# ── 环境变量 / 配置 ──────────────────────────────────
LLM_API_KEY = os.environ.get('LLM_API_KEY', '')
LLM_API_BASE = os.environ.get('LLM_API_BASE', 'https://api.deepseek.com/v1')
LLM_MODEL = os.environ.get('LLM_MODEL', 'deepseek-chat')

MIXIN_KEY_ENC_TAB = [
    46,47,18,2,53,8,23,32,15,50,10,31,58,3,45,35,
    27,43,5,49,33,9,42,19,29,28,14,39,12,38,41,13,
    37,48,7,16,24,55,40,61,26,17,0,1,60,51,30,4,
    22,25,54,21,56,59,6,63,57,62,11,36,20,52,44,34,
]
HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
    'Referer': 'https://www.bilibili.com/',
}
_public_session = None
_login_session = None
_login_info = None
_wbi_cache = None
_wbi_cache_time = 0
_LOGIN_STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), '.login_state.json')
_GITHUB_TOKEN = os.environ.get('GITHUB_TOKEN', '')
_GITHUB_REPO = 'YYYcjj/bilibili-up-digest'
_GITHUB_STATE_PATH = '.login_state.json'

def _save_login_state():
    """保存登录状态到文件"""
    if not _login_info: return
    try:
        cookies = {}
        if _login_session:
            for cookie in _login_session.cookies:
                if cookie.name in ('SESSDATA', 'bili_jct', 'DedeUserID', 'DedeUserID__ckMd5'):
                    cookies[cookie.name] = cookie.value
        with open(_LOGIN_STATE_FILE, 'w') as f:
            json.dump({'info': _login_info, 'cookies': cookies}, f, ensure_ascii=False)
        # 同步到 GitHub 持久化
        if _GITHUB_TOKEN:
            _save_to_github()
    except Exception as e:
        print(f'[WARN] 保存登录状态失败: {e}')

def _repo_is_private():
    """确认仓库私有，避免把登录 Cookie 传到公开仓库"""
    try:
        r = requests.get(f'https://api.github.com/repos/{_GITHUB_REPO}',
                         headers={'Authorization': f'Bearer {_GITHUB_TOKEN}'}, timeout=10)
        return bool(r.json().get('private'))
    except Exception:
        return False

def _save_to_github():
    """上传登录状态到 GitHub（仅私有仓库，持久化）"""
    try:
        if not _repo_is_private():
            print('[WARN] 仓库是公开的，拒绝上传登录 Cookie（请把仓库设为私有）')
            return
        with open(_LOGIN_STATE_FILE) as f:
            content = f.read()
        b64 = base64.b64encode(content.encode()).decode()
        # 先获取当前文件的 sha
        url = f'https://api.github.com/repos/{_GITHUB_REPO}/contents/{_GITHUB_STATE_PATH}'
        r = requests.get(url, headers={'Authorization': f'Bearer {_GITHUB_TOKEN}'}, timeout=10)
        sha = r.json().get('sha', '') if r.status_code == 200 else ''
        # 更新文件
        body = {'message': 'save login state', 'content': b64, 'branch': 'main'}
        if sha:
            body['sha'] = sha
        requests.put(url, headers={'Authorization': f'Bearer {_GITHUB_TOKEN}'}, json=body, timeout=10)
        print('[INFO] 登录状态已同步到 GitHub')
    except Exception as e:
        print(f'[WARN] GitHub 同步失败: {e}')

def _load_from_github():
    """从 GitHub 下载登录状态"""
    try:
        url = f'https://api.github.com/repos/{_GITHUB_REPO}/contents/{_GITHUB_STATE_PATH}'
        r = requests.get(url, headers={'Authorization': f'Bearer {_GITHUB_TOKEN}'}, timeout=10)
        if r.status_code != 200:
            return
        data = r.json()
        import base64 as _b64
        decoded = _b64.b64decode(data.get('content', '')).decode()
        with open(_LOGIN_STATE_FILE, 'w') as f:
            f.write(decoded)
        print('[INFO] 从 GitHub 恢复登录状态')
    except Exception as e:
        print(f'[WARN] GitHub 下载失败: {e}')

def _load_login_state():
    """从文件加载登录状态"""
    global _login_session, _login_info
    if not os.path.exists(_LOGIN_STATE_FILE):
        if _GITHUB_TOKEN:
            _load_from_github()
    if not os.path.exists(_LOGIN_STATE_FILE):
        return False
    try:
        with open(_LOGIN_STATE_FILE) as f:
            state = json.load(f)
        _login_info = state.get('info')
        cookies = state.get('cookies', {})
        if _login_info and cookies:
            s = _ensure_login()
            for name, value in cookies.items():
                s.cookies.set(name, value, domain='.bilibili.com')
            try:
                nav = s.get('https://api.bilibili.com/x/web-interface/nav', timeout=10).json()
                if nav.get('data', {}).get('isLogin'):
                    _login_info = {'uid': nav['data']['mid'], 'uname': nav['data']['uname'],
                                   'face': _fix_url(nav['data'].get('face',''))}
                    _save_login_state()
                    return True
                else:
                    _login_info = None
            except: pass
        return False
    except: return False

def _fix_url(url):
    """统一转为 https:// 防止混合内容"""
    if not url:
        return url
    if url.startswith('//'):
        return 'https:' + url
    if url.startswith('http://'):
        return url.replace('http://', 'https://', 1)
    return url

def _fetch_buvid(session):
    """为 session 补充 buvid3/buvid4（B站风控必需）"""
    if session.cookies.get('buvid3'):
        return
    try:
        spi = session.get('https://api.bilibili.com/x/frontend/finger/spi', timeout=10).json()
        d = spi.get('data', {})
        if d.get('b_3'):
            session.cookies.set('buvid3', d['b_3'], domain='.bilibili.com')
        if d.get('b_4'):
            session.cookies.set('buvid4', d['b_4'], domain='.bilibili.com')
    except:
        pass

def _ensure_public():
    global _public_session
    if _public_session is None:
        _public_session = requests.Session()
        _public_session.headers.update(HEADERS)
        try:
            _public_session.get('https://www.bilibili.com/', timeout=10)
        except:
            pass
        _fetch_buvid(_public_session)
    return _public_session

def _ensure_login():
    global _login_session
    if _login_session is None:
        _login_session = requests.Session()
        _login_session.headers.update(HEADERS)
    _fetch_buvid(_login_session)
    return _login_session

def _get_session():
    if _login_session is not None and _login_info is not None:
        return _login_session
    return _ensure_public()

def _get_wbi_keys():
    global _wbi_cache, _wbi_cache_time
    now = time.time()
    if _wbi_cache and (now - _wbi_cache_time) < 900:
        return _wbi_cache
    s = _ensure_public()
    resp = s.get('https://api.bilibili.com/x/web-interface/nav', timeout=10)
    data = resp.json()
    wbi = data['data']['wbi_img']
    ik = re.search(r'wbi/(.*?)\.', wbi['img_url']).group(1)
    sk = re.search(r'wbi/(.*?)\.', wbi['sub_url']).group(1)
    mk = ''.join((ik+sk)[i] for i in MIXIN_KEY_ENC_TAB)[:32]
    _wbi_cache = {'mixin_key': mk}
    _wbi_cache_time = now
    return _wbi_cache

def _sign_params(params):
    wbi = _get_wbi_keys()
    params['wts'] = int(time.time())
    params = dict(sorted(params.items()))
    query = urlencode(params)
    params['w_rid'] = hashlib.md5((query + wbi['mixin_key']).encode()).hexdigest()
    return params

# ── 响应缓存（规避 B站频率风控） ─────────────────────
_CACHE = {}
_CACHE_LOCK = threading.Lock()
_CACHE_TTL = 600   # 正常缓存 10 分钟

def _cache_get(key, allow_stale=False):
    with _CACHE_LOCK:
        item = _CACHE.get(key)
    if not item:
        return None
    at, val = item
    if allow_stale or (time.time() - at) < _CACHE_TTL:
        return val
    return None

def _cache_set(key, val):
    with _CACHE_LOCK:
        if len(_CACHE) > 300:
            _CACHE.clear()
        _CACHE[key] = (time.time(), val)

def _is_risk(err):
    s = str(err)
    return ('-352' in s) or ('风控' in s) or ('-412' in s) or ('412' in s)

def _bili_signed_get(path, build_params, retries=2):
    """WBI 签名请求 + 风控自动重试（清空 wbi 缓存后重新签名）"""
    global _wbi_cache, _wbi_cache_time
    last = None
    for attempt in range(retries + 1):
        try:
            params = _sign_params(build_params())
            return _bili_get(path, params)
        except Exception as e:
            last = e
            if _is_risk(e) and attempt < retries:
                _wbi_cache = None
                _wbi_cache_time = 0
                time.sleep(0.7 + attempt * 1.0)
                continue
            raise
    raise last

def compute_scores(vid_meta):
    """基于学习价值的评分 (1-10)"""
    import math
    play = max(vid_meta.get('play', 0), 1)
    length_str = vid_meta.get('length', '00:00')
    parts = length_str.split(':')
    d = max(int(parts[0]) * 60 + int(parts[1]) if len(parts) >= 2 else 60, 10)
    if d < 60: dur_s = 2
    elif d < 300: dur_s = 3 + (d-60) / 120
    elif d < 900: dur_s = 5 + (d-300) / 300
    elif d < 1800: dur_s = 7
    else: dur_s = max(3, 8 - (d-1800) / 900)
    learning = round(dur_s * 0.6 + 1.5, 1)
    knowledge = round(dur_s * 0.65 + 0.5, 1)
    horizon = round(max(2, dur_s * 0.55) + 1, 1)
    overall = round(learning * 0.4 + knowledge * 0.35 + horizon * 0.25, 1)
    return {k: max(1, min(10, v)) for k, v in {
        'learning': learning, 'knowledge': knowledge,
        'horizon': horizon, 'overall': overall,
    }.items()}

def _bili_get(path, params=None):
    s = _get_session()
    resp = s.get('https://api.bilibili.com' + path, params=params, timeout=15)
    resp.raise_for_status()
    data = resp.json()
    if data.get('code') != 0:
        raise Exception(f"B站API错误({data.get('code')}): {data.get('message','unknown')}")
    return data

def _get_view(bvid):
    """获取视频基础信息：带缓存 + 风控重试"""
    ck = 'view:' + bvid
    cached = _cache_get(ck)
    if cached:
        return cached
    data = None
    try:
        data = _bili_signed_get('/x/web-interface/view', lambda: {'bvid': bvid}, retries=1)
    except Exception:
        data = _bili_get('/x/web-interface/view', {'bvid': bvid})
    if data.get('code') == 0 and data.get('data'):
        _cache_set(ck, data)
    return data

# ── LLM 工具 ────────────────────────────────────────
def _llm_chat(prompt, max_tokens=500, temperature=0.4, timeout=30):
    """通用 LLM 调用；无 Key 或失败返回 None"""
    if not LLM_API_KEY:
        return None
    try:
        r = requests.post(f"{LLM_API_BASE}/chat/completions",
                          headers={"Authorization": f"Bearer {LLM_API_KEY}"},
                          json={"model": LLM_MODEL,
                                "messages": [{"role": "user", "content": prompt}],
                                "temperature": temperature,
                                "max_tokens": max_tokens},
                          timeout=timeout)
        d = r.json()
        txt = d['choices'][0]['message']['content'].strip()
        return txt or None
    except Exception as e:
        print(f'[WARN] LLM 调用失败: {str(e)[:120]}')
        return None

def _extract_json(txt):
    """从 LLM 输出里尽量抠出 JSON 对象"""
    if not txt:
        return None
    candidates = [txt]
    if '```json' in txt:
        candidates.insert(0, txt.split('```json')[1].split('```')[0])
    elif '```' in txt:
        candidates.insert(0, txt.split('```')[1].split('```')[0])
    m = re.search(r'\{[\s\S]*\}', txt)
    if m:
        candidates.append(m.group(0))
    for c in candidates:
        try:
            v = json.loads(c.strip())
            if isinstance(v, dict):
                return v
        except Exception:
            pass
    return None

# ── LLM 概括 ────────────────────────────────────────
def summarize_video(vid):
    """调用LLM对视频进行概括；失败返回 None（由调用方兜底）"""
    title = vid.get('title', '') or ''
    desc = (vid.get('description', '') or vid.get('desc', '') or '').strip()
    tags = vid.get('tags') or []
    if tags and isinstance(tags[0], dict):
        tags = [t.get('tag_name', '') for t in tags]
    sub = (vid.get('subtitle', '') or '').strip()

    lines = []
    lines.append('标题：' + title)
    if desc:
        lines.append('简介：' + desc[:300])
    if vid.get('tname'):
        lines.append('分区：' + str(vid.get('tname')))
    if tags:
        lines.append('标签：' + '、'.join([t for t in tags if t][:10]))
    if vid.get('length'):
        lines.append('时长：' + str(vid.get('length')))
    if sub:
        lines.append('字幕节选（前 2500 字）：\n' + sub[:2500])

    prompt = ('对以下B站视频做总结，并根据内容判断观看推荐度。\n\n'
              + '\n'.join(lines)
              + '\n\n请只输出 JSON：{"topic":"一句话主题","summary":"60-120字概括","category":"分类标签","recommendation":"强烈推荐/推荐/可选/可跳过"}')

    txt = _llm_chat(prompt, max_tokens=500, temperature=0.3, timeout=35)
    if not txt:
        return None
    obj = _extract_json(txt)
    if isinstance(obj, dict) and obj.get('summary'):
        return obj
    # 不是 JSON —— 直接把文本当概括，不丢弃
    clean = re.sub(r'^[\s\S]*?\{', '{', txt)  # 去掉 JSON 前缀垃圾
    return {'topic': title, 'summary': clean[:300], 'category': vid.get('tname', '') or '未知',
            'recommendation': '可选'}

# ── 字幕获取 ────────────────────────────────────────
def _pick_subtitle(subs):
    """从字幕列表中选一条可用的；过滤风控伪造的单条 ai-* 字幕"""
    if not subs:
        return None
    # 实测：B站风控时会返回单条 ai-zh（内容是别的视频/随机），无 urls 也不全
    if len(subs) == 1 and str(subs[0].get('lan', '')).startswith('ai-'):
        return None
    has_url = [s for s in subs if s.get('subtitle_url')]
    if not has_url:
        return None
    for s in has_url:
        lan = str(s.get('lan', ''))
        if lan.startswith('zh') or lan.startswith('ai-zh'):
            return s
    return has_url[0]

def get_subtitle(bvid, cid=None, attempts=4):
    """获取B站视频 CC 字幕（带伪造数据重试）"""
    try:
        # 1. 获取视频信息（cid）
        if not cid:
            info = _get_view(bvid)
            cid = info['data']['cid']
        # 2. 获取播放器信息（字幕列表），风控假数据时重试
        pick = None
        subs = []
        for i in range(attempts):
            player = _bili_get('/x/player/v2', {'bvid': bvid, 'cid': cid})
            subs = player.get('data', {}).get('subtitle', {}).get('subtitles', [])
            pick = _pick_subtitle(subs)
            if pick:
                break
            if i < attempts - 1:
                time.sleep(0.4)
        if not pick:
            if subs:
                print(f'[WARN] 字幕疑似风控伪造/无可用 URL，已重试 {attempts} 次')
            return {'subtitles': [], 'text': '该视频没有字幕'}
        # 3. 下载字幕正文
        sub_url = _fix_url(pick['subtitle_url'])
        sub_resp = requests.get(sub_url, timeout=15)
        sub_data = sub_resp.json()
        body = sub_data.get('body', [])
        text = '\n'.join([f"{i+1}. {item['content']}" for i, item in enumerate(body[:5000])])
        if len(body) > 5000:
            text += f'\n...（共{len(body)}句，省略剩余）'
        return {'source': 'cc', 'subtitles': [{'lan': pick.get('lan',''), 'lan_doc': pick.get('lan_doc','')}], 'text': text}
    except Exception as e:
        return {'subtitles': [], 'text': f'获取字幕失败: {str(e)}'}

# ── B站 AI 总结 ─────────────────────────────────────
def _get_bilibili_ai(bvid, cid, up_mid=0):
    """调用B站自带的AI总结API（结果缓存，避免重复请求）"""
    ck = 'bai:' + bvid
    cached = _cache_get(ck)
    if cached is not None:
        return cached
    try:
        data = _bili_signed_get('/x/web-interface/view/conclusion/get',
                                lambda: {'bvid': bvid, 'cid': cid, 'up_mid': up_mid},
                                retries=1)
        d = data.get('data', {})
        if d.get('code') != 0:
            return None
        mr = d.get('model_result', {})
        summary = mr.get('summary', '')
        outline = mr.get('outline', [])
        subtitle_list = mr.get('subtitle', [])
        subtitle_text = ''
        if subtitle_list and subtitle_list[0].get('part_subtitle'):
            parts = subtitle_list[0]['part_subtitle']
            subtitle_text = '\n'.join([
                f"[{int(p['start_timestamp'])//60:02d}:{int(p['start_timestamp'])%60:02d}] {p['content']}"
                for p in parts[:2000]
            ])
        res = {
            'summary': summary,
            'outline': [{'title': o.get('title',''), 'timestamp': o.get('timestamp',0),
                         'points': [{'ts': p.get('timestamp',0), 'text': p.get('content','')} for p in o.get('part_outline',[])]}
                        for o in outline],
            'subtitle_text': subtitle_text,
            'has_summary': bool(summary),
            'has_subtitle': bool(subtitle_text),
        }
        # 有内容才缓存；空结果（风控/无总结）也缓存 2 分钟，避免短时间重复打接口
        if res['has_summary'] or res['has_subtitle']:
            _cache_set(ck, res)
        return res
    except:
        return None

# ── API 处理 ────────────────────────────────────────
def handle_api(path, query):
    global _login_session, _login_info

    # ---- 状态诊断（只返回布尔/模型名，不含密钥） ----
    if path == '/api/status':
        return 200, {
            'login': bool(_login_info),
            'uname': (_login_info or {}).get('uname', ''),
            'llm': bool(LLM_API_KEY),
            'llm_base': LLM_API_BASE,
            'llm_model': LLM_MODEL,
            'github_persist': bool(_GITHUB_TOKEN),
            'cache_size': len(_CACHE),
        }

    # ---- 登录 ----
    if path == '/api/login/generate':
        if not QR_AVAILABLE:
            return 500, {'error': 'qrcode模块未安装'}
        s = _ensure_login()
        resp = s.get('https://passport.bilibili.com/x/passport-login/web/qrcode/generate', timeout=10)
        data = resp.json()
        if data.get('code') != 0:
            return 500, {'error': data.get('message','生成二维码失败')}
        qr_url = data['data']['url']
        qr_key = data['data']['qrcode_key']
        img = qrcode.make(qr_url)
        buf = io.BytesIO()
        img.save(buf, format='PNG')
        b64 = base64.b64encode(buf.getvalue()).decode()
        return 200, {'qrcode_key': qr_key, 'qr_image': f'data:image/png;base64,{b64}'}

    if path == '/api/login/poll':
        key = query.get('key', [''])[0]
        if not key:
            return 400, {'error': '缺少 key'}
        s = _ensure_login()
        resp = s.get('https://passport.bilibili.com/x/passport-login/web/qrcode/poll', params={'qrcode_key': key}, timeout=10)
        data = resp.json()
        code = data.get('data', {}).get('code', -1)
        if code == 0:
            try:
                nav = s.get('https://api.bilibili.com/x/web-interface/nav', timeout=10).json()
                if nav.get('data', {}).get('isLogin'):
                    _login_info = {'uid': nav['data']['mid'], 'uname': nav['data']['uname'], 'face': _fix_url(nav['data'].get('face',''))}
                    _save_login_state()
            except:
                pass
        return 200, {'code': code, 'message': data.get('data', {}).get('message',''), 'user': _login_info}

    if path == '/api/login/info':
        return 200, {'logged_in': bool(_login_info), 'user': _login_info}

    if path == '/api/login/logout':
        _login_session = None
        _login_info = None
        if os.path.exists(_LOGIN_STATE_FILE):
            os.remove(_LOGIN_STATE_FILE)
        return 200, {'ok': True}

    # ---- 关注列表 ----
    if path == '/api/followings':
        if not _login_info:
            return 401, {'error': '请先登录'}
        page = int(query.get('page', ['1'])[0])
        try:
            s = _login_session
            resp = s.get('https://api.bilibili.com/x/relation/followings', params={'vmid': _login_info['uid'], 'pn': page, 'ps': 50, 'order': 'desc', 'order_type': 'attention'}, timeout=15)
            data = resp.json()
            if data.get('code') != 0:
                return 500, {'error': data.get('message', 'unknown')}
            users = []
            for u in data.get('data', {}).get('list', []):
                users.append({'mid': u['mid'], 'uname': u['uname'], 'sign': u.get('sign',''), 'face': _fix_url(u.get('face',''))})
            return 200, {'users': users, 'total': data.get('data',{}).get('total',0)}
        except Exception as e:
            return 500, {'error': str(e)}

    # ---- 搜索 ----
    if path == '/api/search_up':
        name = query.get('name', [''])[0]
        if not name:
            return 400, {'error': '缺少 name 参数'}
        try:
            data = _bili_get('/x/web-interface/search/type', {'search_type': 'bili_user', 'keyword': name})
            results = []
            for u in (data.get('data', {}).get('result', []) or []):
                results.append({'mid': u['mid'], 'uname': u['uname'], 'sign': u.get('usign',''), 'fans': u.get('fans',0), 'videos': u.get('videos',0), 'face': _fix_url(u.get('upic',''))})
            return 200, {'results': results}
        except Exception as e:
            return 500, {'error': str(e)}

    # ---- 视频列表 ----
    if path == '/api/all_videos':
        mid_str = query.get('mid', ['0'])[0]
        if mid_str in ('0', 'undefined', '', None):
            return 400, {'error': 'mid 参数无效'}
        try:
            mid = int(mid_str)
        except (ValueError, TypeError):
            return 400, {'error': 'mid 参数无效'}
        page = int(query.get('page', ['1'])[0])
        ps = int(query.get('ps', ['30'])[0])
        order = query.get('order', ['pubdate'])[0]
        # 限制 ps 范围
        ps = max(10, min(50, ps))
        ckey = 'v:%s:%s:%s:%s' % (mid, page, ps, order)
        cached = _cache_get(ckey)
        if cached:
            return 200, cached
        try:
            data = _bili_signed_get('/x/space/wbi/arc/search',
                                    lambda: {'mid': mid, 'ps': ps, 'pn': page, 'order': order})
            vlist = data['data']['list']['vlist']
            count = data['data']['page']['count']
            videos = []
            for v in vlist:
                videos.append({
                    'bvid': v['bvid'], 'title': v['title'],
                    'description': v.get('description',''),
                    'length': v['length'], 'created': v['created'],
                    'play': v.get('play',0), 'comment': v.get('comment',0),
                    'video_review': v.get('video_review',0), 'pic': _fix_url(v.get('pic','')),
                    'tname': v.get('tname',''),
                    'scores': compute_scores({'play':v.get('play',0),'length':v['length']}),
                })
            result = {'videos': videos, 'total': len(videos), 'count': count,
                      'page': page, 'ps': ps, 'has_more': page * ps < count}
            _cache_set(ckey, result)
            return 200, result
        except Exception as e:
            stale = _cache_get(ckey, allow_stale=True)
            if stale:
                s2 = dict(stale)
                s2['stale'] = True
                return 200, s2
            return 500, {'error': str(e)}

    # ---- AI概括 ----
    if path == '/api/summarize':
        bvid = query.get('bvid', [''])[0]
        if not bvid:
            return 400, {'error': '缺少 bvid'}
        ck = 'sum:' + bvid
        cached = _cache_get(ck)
        if cached:
            return 200, cached
        try:
            info = _get_view(bvid)
            vid = info['data']
            cid = vid['cid']
            up_mid = vid.get('owner', {}).get('mid', 0)
            # 1) B站自带AI总结（仅当确实有 summary 才用）
            bili_ai = _get_bilibili_ai(bvid, cid, up_mid)
            if bili_ai and bili_ai['has_summary']:
                res = {
                    'source': 'bilibili_ai',
                    'summary': bili_ai['summary'],
                    'outline': bili_ai['outline'],
                    'category': vid.get('tname', ''),
                }
                _cache_set(ck, res)
                return 200, res

            # 2) 收集可用文本（AI字幕 / CC字幕），交给 LLM 概括
            sub_text = ''
            if bili_ai and bili_ai.get('has_subtitle'):
                sub_text = bili_ai['subtitle_text']
            if not sub_text:
                try:
                    cc = get_subtitle(bvid, cid)
                    if cc.get('subtitles') and cc.get('text'):
                        sub_text = cc['text']
                except Exception:
                    pass

            vid_data = {
                'title': vid.get('title', ''),
                'desc': vid.get('desc', ''),
                'description': vid.get('desc', ''),
                'length': vid.get('duration', ''),
                'tname': vid.get('tname', ''),
                'subtitle': sub_text,
            }
            summary = summarize_video(vid_data)
            if summary:
                summary['source'] = 'llm'
                _cache_set(ck, summary)
                return 200, summary

            # 3) LLM 不可用/失败 → 用视频简介兜底，至少不说“暂无”（不缓存，便于恢复后重试）
            desc = (vid.get('desc', '') or '').strip()
            res = {
                'source': 'desc',
                'summary': (desc[:200] if desc else '该视频暂无 AI 概括（未获取到 B站总结，AI 服务暂不可用）'),
                'category': vid.get('tname', ''),
                'recommendation': '可选',
            }
            return 200, res
        except Exception as e:
            return 500, {'error': str(e)}

    # ---- 字幕 ----
    if path == '/api/subtitle':
        bvid = query.get('bvid', [''])[0]
        if not bvid:
            return 400, {'error': '缺少 bvid'}
        ck = 'sub:' + bvid
        cached = _cache_get(ck)
        if cached:
            return 200, cached
        try:
            info = _get_view(bvid)
            vid = info['data']
            cid = vid['cid']
            up_mid = vid.get('owner', {}).get('mid', 0)
            # 1) B站AI字幕 / 2) CC字幕（风控可能瞬时抖，外层最多试 2 轮）
            for attempt in range(2):
                bili_ai = _get_bilibili_ai(bvid, cid, up_mid)
                if bili_ai and bili_ai['has_subtitle']:
                    res = {
                        'source': 'bilibili_ai',
                        'text': bili_ai['subtitle_text'],
                        'insufficient': False,
                        'subtitles': [{'lan': 'zh', 'lan_doc': 'AI字幕'}],
                    }
                    _cache_set(ck, res)
                    return 200, res
                result = get_subtitle(bvid, cid)
                if result.get('subtitles') and result.get('text'):
                    _cache_set(ck, result)
                    return 200, result
                if attempt == 0:
                    time.sleep(0.5)
            # 3) 没有官方字幕 → 如实提示（绝不用 LLM 编造「文字版」冒充字幕）
            if not _login_info:
                hint = '当前未登录，字幕需要登录后才能获取（B站 AI 字幕 / CC 字幕都需要登录态）。请点下方按钮去扫码登录，然后重新打开这个视频。'
                return 200, {'source': 'none', 'text': '', 'insufficient': True, 'subtitles': [], 'login': False, 'hint': hint}
            return 200, {
                'source': 'none', 'text': '', 'insufficient': True, 'subtitles': [], 'login': True,
                'hint': '该视频没有官方字幕：B站未生成 AI 字幕，UP 主也未上传 CC 字幕。',
            }
        except Exception as e:
            return 200, {'text': '', 'insufficient': True, 'subtitles': [], 'error': str(e)}

    return 404, {'error': '未知 API'}


# ── 前端 HTML ────────────────────────────────────────
HTML = r'''<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#fb7299">
<meta name="referrer" content="no-referrer">
<title>B站UP主视频速览</title>
<style>
*{margin:0;padding:0;box-sizing:border-box;-webkit-tap-highlight-color:transparent}
:root{
--pink:#fb7299;--pink-d:#e0567c;--pink-l:#fff2f6;
--blue:#00aeec;--blue-l:#e6f8fe;
--green-l:#eaf8ec;
--bg:#f1f2f3;--card:#fff;
--t1:#18191c;--t2:#61666d;--t3:#9499a0;
--line:#ebedef;
--sh:0 1px 2px rgba(0,0,0,.03),0 2px 10px rgba(0,0,0,.05);
--r:14px
}
html{-webkit-text-size-adjust:100%}
body{font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Hiragino Sans GB","Segoe UI",Roboto,sans-serif;background:var(--bg);color:var(--t1);line-height:1.5;min-height:100vh;-webkit-font-smoothing:antialiased}

.header{background:linear-gradient(135deg,#fb7299,#ff8f6b);color:#fff;padding:calc(12px + env(safe-area-inset-top)) 14px 12px;position:sticky;top:0;z-index:100;display:flex;align-items:center;gap:10px;box-shadow:0 2px 14px rgba(251,114,153,.22)}
.header .h-title{font-size:17px;font-weight:600;flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.h-btn{flex:0 0 auto;width:34px;height:34px;border-radius:50%;background:rgba(255,255,255,.2);color:#fff;border:none;display:flex;align-items:center;justify-content:center;font-size:17px;cursor:pointer;text-decoration:none;transition:background .15s}
.h-btn:active{background:rgba(255,255,255,.35)}
.h-user{display:flex;align-items:center;gap:6px;flex:0 0 auto;background:rgba(255,255,255,.2);padding:3px 10px 3px 3px;border-radius:20px;font-size:12px;max-width:150px}
.h-user img{width:26px;height:26px;border-radius:50%;object-fit:cover;flex:0 0 auto;background:rgba(255,255,255,.25)}
.h-user span{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.h-user b{font-weight:400;opacity:.7;margin-left:2px}
.h-login{flex:0 0 auto;background:rgba(255,255,255,.95);color:var(--pink-d);border:none;padding:7px 15px;border-radius:20px;font-size:13px;font-weight:500;cursor:pointer}
.h-login:active{background:#fff}

.search-wrap{padding:12px}
.search-box{display:flex;gap:8px;align-items:center}
.sb-in{flex:1;display:flex;align-items:center;gap:8px;background:var(--card);border-radius:24px;padding:0 16px;height:44px;box-shadow:var(--sh);min-width:0}
.sb-in .ico{font-size:14px;opacity:.45;flex:0 0 auto}
.search-box input{flex:1;border:none;outline:none;font-size:15px;background:transparent;color:var(--t1);min-width:0}
.search-box input::placeholder{color:var(--t3)}
.sb-go{flex:0 0 auto;background:var(--pink);color:#fff;border:none;height:44px;padding:0 22px;border-radius:22px;font-size:14px;font-weight:500;cursor:pointer;box-shadow:0 2px 10px rgba(251,114,153,.32)}
.sb-go:active{background:var(--pink-d)}

.sec{padding:0 12px}
.sec-head{display:flex;align-items:center;justify-content:space-between;padding:4px 2px 10px}
.sec-head h3{font-size:14px;font-weight:600;display:flex;align-items:center;gap:6px}
.sec-head .more{font-size:12px;color:var(--t3);cursor:pointer;background:none;border:none;padding:4px 6px}
.follow-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(96px,1fr));gap:8px}
.follow-card{background:var(--card);border-radius:var(--r);padding:12px 8px;text-align:center;cursor:pointer;box-shadow:var(--sh);transition:transform .12s}
.follow-card:active{transform:scale(.96)}
.follow-card img{width:44px;height:44px;border-radius:50%;object-fit:cover;margin-bottom:6px;background:var(--bg)}
.follow-card .uname{font-size:12px;font-weight:500;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.follow-card .sign{font-size:10px;color:var(--t3);overflow:hidden;text-overflow:ellipsis;white-space:nowrap;margin-top:2px}

.empty{padding:64px 24px;text-align:center;color:var(--t3)}
.empty .ico{font-size:42px;margin-bottom:12px;opacity:.45}
.empty .t{font-size:14px;color:var(--t2);margin-bottom:4px}
.empty .s{font-size:12px}

.up-info{background:var(--card);padding:14px;display:flex;align-items:center;gap:12px;margin:0 12px 10px;border-radius:var(--r);box-shadow:var(--sh)}
.up-info img{width:52px;height:52px;border-radius:50%;object-fit:cover;flex:0 0 auto;background:var(--bg)}
.up-info .name{font-size:16px;font-weight:600;margin-bottom:3px}
.up-info .sign{font-size:12px;color:var(--t2);line-height:1.45;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.up-info .stat{font-size:11px;color:var(--t3);margin-top:4px}

.up-tools{position:sticky;top:calc(58px + env(safe-area-inset-top));z-index:60;background:var(--bg);padding:8px 12px 6px;display:flex;flex-direction:column;gap:6px}
.toolbar{display:flex;align-items:center;gap:8px}
.viewbar{display:flex;align-items:center;gap:7px}
.vlabel{font-size:11px;color:var(--t3);flex:0 0 auto}
.vseg{display:flex;gap:4px;overflow-x:auto;scrollbar-width:none;-ms-overflow-style:none;min-width:0}
.vseg::-webkit-scrollbar{display:none}
.vbtn{flex:0 0 auto;background:var(--card);border:1px solid var(--line);color:var(--t2);padding:4px 11px;border-radius:8px;font-size:11.5px;cursor:pointer;transition:all .15s;white-space:nowrap}
.vbtn:active{transform:scale(.96)}
.vbtn.on{background:var(--pink-l);border-color:var(--pink);color:var(--pink-d);font-weight:600}
.pills{display:flex;gap:6px;overflow-x:auto;scrollbar-width:none;-ms-overflow-style:none;min-width:0}
.pills::-webkit-scrollbar{display:none}
.pill{flex:0 0 auto;background:var(--card);border:1px solid var(--line);color:var(--t2);padding:6px 14px;border-radius:16px;font-size:12px;cursor:pointer;transition:all .15s}
.pill.on{background:var(--pink);border-color:var(--pink);color:#fff;font-weight:500;box-shadow:0 2px 8px rgba(251,114,153,.28)}
.count{margin-left:auto;font-size:12px;color:var(--t3);flex:0 0 auto}

/* 紧凑排列 */
.crow{background:var(--card);border-radius:11px;padding:8px 11px;margin-bottom:6px;box-shadow:var(--sh);cursor:pointer;transition:transform .12s}
.crow:active{transform:scale(.99)}
.crow-t{font-size:13px;font-weight:600;line-height:1.35;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;margin-bottom:3px}
.crow-m{font-size:10.5px;color:var(--t3);display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.crow-m .sc{font-size:9.5px;padding:1px 5px;border-radius:4px;background:#f4f5f6;color:var(--t2);white-space:nowrap;font-variant-numeric:tabular-nums}
.crow-m .sc.hi{background:var(--green-l);color:#1e8e35;font-weight:500}
.crow-m .sc.ov{background:var(--pink-l);color:var(--pink-d);font-weight:600}

/* 网格排列 */
.vgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:10px}
.gcard{background:var(--card);border-radius:12px;overflow:hidden;box-shadow:var(--sh);cursor:pointer;transition:transform .12s;display:flex;flex-direction:column}
.gcard:active{transform:scale(.98)}
.gthumb{position:relative;width:100%;aspect-ratio:16/10;background:var(--bg);overflow:hidden}
.gthumb img{width:100%;height:100%;object-fit:cover;display:block}
.gthumb .dur{position:absolute;right:4px;bottom:4px;background:rgba(0,0,0,.7);color:#fff;font-size:10px;padding:1px 5px;border-radius:4px;font-variant-numeric:tabular-nums}
.gbody{padding:8px 9px 9px;display:flex;flex-direction:column;flex:1}
.gtitle{font-size:12.5px;font-weight:600;line-height:1.35;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;margin-bottom:5px}
.gmeta{font-size:10.5px;color:var(--t3);display:flex;gap:8px;flex-wrap:wrap;margin-bottom:6px}
.gscores{display:flex;gap:4px;margin-top:auto}
.gscores .sc{font-size:9.5px;padding:1px 6px;border-radius:5px;background:#f4f5f6;color:var(--t2);white-space:nowrap;font-variant-numeric:tabular-nums}
.gscores .sc.hi{background:var(--green-l);color:#1e8e35;font-weight:500}

/* 按月分组 */
.mgroup{margin-bottom:4px}
.mhead{display:flex;align-items:center;gap:8px;font-size:12px;font-weight:600;color:var(--t2);padding:10px 2px 7px}
.mhead span{font-size:10.5px;color:var(--t3);font-weight:400}

.content{padding:0 12px calc(24px + env(safe-area-inset-bottom))}
.card{background:var(--card);border-radius:var(--r);margin-bottom:10px;overflow:hidden;box-shadow:var(--sh);cursor:pointer;transition:transform .12s}
.card:active{transform:scale(.985)}
.card-inner{display:flex}
.card .thumb{width:136px;min-width:136px;height:86px;background:var(--bg);position:relative;overflow:hidden;flex:0 0 auto}
.card .thumb img{width:100%;height:100%;object-fit:cover;display:block}
.card .dur{position:absolute;right:4px;bottom:4px;background:rgba(0,0,0,.7);color:#fff;font-size:10px;padding:1px 5px;border-radius:4px;font-variant-numeric:tabular-nums}
.card .info{flex:1;padding:9px 11px;min-width:0;display:flex;flex-direction:column}
.card .title{font-size:13.5px;font-weight:600;line-height:1.35;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;margin-bottom:5px}
.card .meta{font-size:11px;color:var(--t3);display:flex;gap:10px;flex-wrap:wrap;margin-bottom:6px}
.card .meta span{white-space:nowrap}
.scores{display:flex;gap:4px;flex-wrap:wrap;margin-top:auto}
.scores .sc{font-size:10px;padding:1px 6px;border-radius:5px;background:#f4f5f6;color:var(--t2);white-space:nowrap;font-variant-numeric:tabular-nums}
.scores .sc.hi{background:var(--green-l);color:#1e8e35;font-weight:500}
.scores .sc.ov{background:var(--pink-l);color:var(--pink-d);font-weight:600}

.loading{padding:56px 20px;text-align:center;color:var(--t3);font-size:13px}
.spinner{width:28px;height:28px;border:2.5px solid var(--line);border-top-color:var(--pink);border-radius:50%;animation:spin .75s linear infinite;margin:0 auto 12px}
@keyframes spin{to{transform:rotate(360deg)}}
.error{padding:44px 24px;text-align:center;color:#e74c3c;font-size:13.5px;line-height:1.6}
.error small{display:block;color:var(--t3);font-size:11.5px;margin-top:6px;word-break:break-all}

.pagination{display:flex;justify-content:center;align-items:center;gap:5px;padding:14px 0 4px;flex-wrap:wrap}
.pagination button{min-width:34px;height:34px;padding:0 8px;border:1px solid var(--line);border-radius:9px;background:var(--card);color:var(--t2);font-size:13px;cursor:pointer;transition:all .15s;font-variant-numeric:tabular-nums}
.pagination button:active{background:#f7f8f9}
.pagination button.active{background:var(--pink);color:#fff;border-color:var(--pink);font-weight:600;box-shadow:0 2px 8px rgba(251,114,153,.28)}
.pagination button:disabled{opacity:.3}

.tabs{display:flex;background:var(--card);margin:12px 12px 0;border-radius:var(--r) var(--r) 0 0;box-shadow:var(--sh);overflow:hidden}
.tab{flex:1;padding:13px 8px;text-align:center;font-size:14px;color:var(--t2);cursor:pointer;border-bottom:2.5px solid transparent;transition:all .18s;font-weight:500}
.tab.on{color:var(--pink);border-bottom-color:var(--pink);background:var(--pink-l)}
.panel{background:var(--card);margin:0 12px;padding:16px;border-radius:0 0 var(--r) var(--r);box-shadow:var(--sh);min-height:220px}

.sum-cat{display:inline-block;font-size:11px;padding:2px 9px;border-radius:10px;background:var(--pink-l);color:var(--pink-d);margin-bottom:10px;font-weight:500}
.src-tag{display:inline-block;font-size:11px;padding:2px 9px;border-radius:10px;margin-bottom:10px;font-weight:500;background:var(--blue-l);color:#0a7ea8}
.src-tag.warn{background:#fff4e5;color:#b26a00}
.sum-tags{display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-bottom:10px}
.sum-tags>*{margin-bottom:0}
.src-note{font-size:11.5px;color:var(--t3);background:#fffaf2;border:1px solid #ffe6c7;border-radius:8px;padding:7px 10px;margin-bottom:10px;line-height:1.5}
.sum-text{font-size:14px;line-height:1.8;margin-bottom:14px}
.outline-item{margin-bottom:12px;padding-left:12px;border-left:2.5px solid var(--blue-l)}
.outline-title{font-weight:600;color:var(--blue);font-size:13px;margin-bottom:4px;display:flex;gap:6px;align-items:baseline}
.outline-title .ts{font-size:11px;color:var(--t3);font-weight:400;font-variant-numeric:tabular-nums;flex:0 0 auto}
.outline-points{margin:0;padding-left:16px;font-size:12.5px;color:var(--t2);line-height:1.65}
.outline-points li{margin-bottom:3px}

.sub-tools{display:flex;align-items:center;gap:6px;margin-bottom:12px;flex-wrap:wrap}
.tool-btn{display:inline-flex;align-items:center;gap:4px;padding:6px 11px;border-radius:8px;border:1px solid var(--line);background:var(--card);color:var(--t2);font-size:12px;cursor:pointer;transition:all .15s;white-space:nowrap}
.tool-btn:active{background:#f7f8f9}
.tool-btn.primary{background:var(--pink);border-color:var(--pink);color:#fff;box-shadow:0 2px 8px rgba(251,114,153,.25)}
.tool-btn.blue{background:var(--blue);border-color:var(--blue);color:#fff;box-shadow:0 2px 8px rgba(0,174,236,.25)}
.sub-body{color:#2c2e33;line-height:1.85;word-break:break-word;overflow-wrap:anywhere}
.sub-plain{white-space:pre-wrap}
.sub-line{display:flex;gap:8px;margin-bottom:3px}
.sub-line .ts{flex:0 0 auto;color:var(--pink);font-size:.8em;font-weight:600;font-variant-numeric:tabular-nums;padding-top:.22em;min-width:36px}
.sub-line .no{flex:0 0 auto;color:var(--t3);font-size:.78em;min-width:24px;text-align:right;font-variant-numeric:tabular-nums;padding-top:.28em}
.sub-line .tx{flex:1;min-width:0}

.bottom-bar{position:fixed;left:0;right:0;bottom:0;padding:10px 14px calc(10px + env(safe-area-inset-bottom));background:rgba(255,255,255,.96);backdrop-filter:blur(10px);border-top:1px solid var(--line);z-index:90}
.play-btn{display:flex;align-items:center;justify-content:center;gap:7px;width:100%;height:46px;background:linear-gradient(135deg,#fb7299,#ff8f6b);color:#fff;border:none;border-radius:23px;font-size:15px;font-weight:600;cursor:pointer;box-shadow:0 4px 16px rgba(251,114,153,.35)}
.play-btn:active{transform:scale(.985)}

.modal{display:none;position:fixed;inset:0;background:rgba(0,0,0,.55);z-index:300;align-items:center;justify-content:center;padding:20px;backdrop-filter:blur(3px)}
.modal.show{display:flex}
.modal-box{background:var(--card);border-radius:18px;padding:24px 20px;width:100%;max-width:310px;text-align:center;box-shadow:0 16px 48px rgba(0,0,0,.2);animation:pop .22s ease-out}
@keyframes pop{from{transform:scale(.92);opacity:0}to{transform:scale(1);opacity:1}}
.modal-box h3{font-size:17px;margin-bottom:6px}
.modal-box .tip{font-size:12.5px;color:var(--t3)}
.modal-box .qr{width:190px;height:190px;margin:14px auto 10px;display:block;border-radius:10px;background:var(--bg)}
.modal-box .close-btn{margin-top:16px;padding:9px 30px;border:1px solid var(--line);border-radius:20px;background:var(--card);color:var(--t2);font-size:13.5px;cursor:pointer}

.toast{position:fixed;left:50%;bottom:calc(90px + env(safe-area-inset-bottom));transform:translate(-50%,10px);background:rgba(24,25,28,.92);color:#fff;padding:9px 18px;border-radius:20px;font-size:13px;z-index:400;opacity:0;pointer-events:none;transition:all .22s;white-space:nowrap}
.toast.show{opacity:1;transform:translate(-50%,0)}

/* 搜索结果列表 */
.sr-head{font-size:12px;color:var(--t3);padding:2px 2px 8px}
.sr-item{display:flex;gap:11px;align-items:center;background:var(--card);border-radius:var(--r);padding:11px;margin-bottom:8px;box-shadow:var(--sh);cursor:pointer;transition:transform .12s}
.sr-item:active{transform:scale(.985)}
.sr-item img{width:44px;height:44px;border-radius:50%;object-fit:cover;flex:0 0 auto;background:var(--bg)}
.sr-info{flex:1;min-width:0}
.sr-name{font-size:14px;font-weight:600;margin-bottom:2px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.sr-sign{font-size:11.5px;color:var(--t2);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.sr-meta{font-size:11px;color:var(--t3);margin-top:3px}

/* 关注筛选 */
.ffilter{display:flex;align-items:center;gap:7px;background:var(--card);border-radius:20px;padding:0 14px;height:36px;box-shadow:var(--sh);margin-bottom:10px}
.ffilter input{flex:1;border:none;outline:none;font-size:13px;background:transparent;min-width:0;color:var(--t1)}
.ffilter input::placeholder{color:var(--t3)}
.ffilter .fi{font-size:12px;opacity:.45}

/* 可点击时间戳 */
a.ts{color:var(--pink);text-decoration:none;border-bottom:1px dotted rgba(251,114,153,.5);cursor:pointer}
a.ts:active{opacity:.55}
.outline-ts{color:var(--pink);text-decoration:none;border-bottom:1px dotted rgba(251,114,153,.5)}
.outline-ts:active{opacity:.55}

/* 概括工具条 */
.sum-tools{display:flex;gap:6px;margin-bottom:12px;flex-wrap:wrap}
</style>
</head>
<body>
<script>
var _mid,_page=1,_total,_all=[],PS=30,_sort='newest',_view='card',_up=null;
var POLL=null,LOGINED=false,LUID=null;
var _subText='',_subTitle='',_subSource='';
var _curVid='',_tab='sum',_sumHtml='',_subHtml='',_sumData=null,_loaded={};
var _subFs=14;
try{var _sf=parseInt(localStorage.getItem('subfs'),10);if(_sf>=12&&_sf<=22)_subFs=_sf}catch(e){}
try{var _vw=localStorage.getItem('upview');if(_vw==='card'||_vw==='compact'||_vw==='grid'||_vw==='month')_view=_vw}catch(e){}
try{var _us=localStorage.getItem('upsort');if(_us==='newest'||_us==='hot'||_us==='comment')_sort=_us}catch(e){}

(function(){
var _origFetch=window.fetch;
window.fetch=function(url,opts){
if(typeof url==='string'&&url.includes('=undefined')){return Promise.resolve(new Response(JSON.stringify({error:'参数无效'}),{status:400,headers:{'Content-Type':'application/json'}}))}
return _origFetch.call(this,url,opts);
};
var p=new URLSearchParams(location.search);
var b=p.get('bvid');
if(b){renderPage('video',{bvid:b,title:p.get('title')||''});return}
var u=p.get('up');
if(u){renderPage('up',{mid:u});return}
renderPage('home');
})();

function fmt(n){if(n>=1e4)return(n/1e4).toFixed(1)+'万';return n.toLocaleString()}
function ts(d){return new Date(d*1000).toLocaleDateString('zh-CN')}
function he(s){return String(s==null?'':s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;')}
function noFace(){var s='<svg xmlns="http://www.w3.org/2000/svg" width="96" height="96"><rect width="96" height="96" fill="#e9eaec"/><text x="48" y="62" font-size="46" text-anchor="middle" fill="#c0c4cc">🙂</text></svg>';return 'data:image/svg+xml;charset=utf-8,'+encodeURIComponent(s)}
function noCover(){var s='<svg xmlns="http://www.w3.org/2000/svg" width="272" height="172"><rect width="272" height="172" fill="#e9eaec"/><text x="136" y="92" font-size="30" text-anchor="middle" fill="#c0c4cc">🎬</text></svg>';return 'data:image/svg+xml;charset=utf-8,'+encodeURIComponent(s)}
function fmtTs(s){if(!s||s<0)return'';var m=Math.floor(s/60);var sec=Math.floor(s%60);return m+':'+String(sec).padStart(2,'0')}
function encT(t){return encodeURIComponent(t||'').replace(/'/g,'%27')}
function toast(msg){var t=document.getElementById('toast');if(!t){t=document.createElement('div');t.id='toast';t.className='toast';document.body.appendChild(t)}t.textContent=msg;t.classList.add('show');clearTimeout(t._h);t._h=setTimeout(function(){t.classList.remove('show')},1800)}

async function checkLogin(){
try{var r=await fetch('/api/login/info');var d=await r.json();
if(d.logged_in){LOGINED=true;LUID=d.user.uid;
var lb=document.getElementById('loginBar');
if(lb)lb.innerHTML='<div class="h-user"><img src="'+he(d.user.face)+'" referrerpolicy="no-referrer" onerror="this.onerror=null;this.src=noFace()"><span>'+he(d.user.uname)+'</span><b onclick="logout()">✕</b></div>';
loadFollowings()}
}catch(e){}}
async function showLogin(){
document.getElementById('loginModal').classList.add('show');
document.getElementById('qrStatus').textContent='正在生成…';
try{var r=await fetch('/api/login/generate');var d=await r.json();
if(d.error){toast(d.error);closeLogin();return}
document.getElementById('qrImage').src=d.qr_image;
document.getElementById('qrStatus').textContent='请用 B站 APP 扫码';
POLL=setInterval(function(){pollLogin(d.qrcode_key)},2000)}catch(e){
document.getElementById('qrStatus').textContent='生成失败：'+e.message}}
async function pollLogin(key){
try{var r=await fetch('/api/login/poll?key='+key);var d=await r.json();
if(d.code===0&&d.user){clearInterval(POLL);closeLogin();toast('登录成功');checkLogin()}
else if(d.code===86038){document.getElementById('qrStatus').textContent='二维码已过期';clearInterval(POLL)}
else if(d.code===86090){document.getElementById('qrStatus').textContent='已扫码，请确认'}
else if(d.code===86101){document.getElementById('qrStatus').textContent='等待扫码…'}
}catch(e){}}
function closeLogin(){var m=document.getElementById('loginModal');if(m)m.classList.remove('show');if(POLL){clearInterval(POLL);POLL=null}}
async function logout(){await fetch('/api/login/logout');LOGINED=false;LUID=null;location.reload()}
async function loadFollowings(){
try{var r=await fetch('/api/followings?page=1');var d=await r.json();
if(d.error||!d.users)return;
_follows=d.users;
var fs=document.getElementById('followSection');if(fs)fs.style.display='block';
filterFollow('');
}catch(e){}}
function navUP(mid){location.href=location.pathname+'?up='+mid}
function goBack(){
if(window.opener){try{window.close();return}catch(e){}}
if(history.length>1){history.back();return}
location.href=location.pathname;
}

function renderPage(page,data){
data=data||{};
if(page==='home')renderHome();
else if(page==='up')renderUPPage(data.mid);
else if(page==='video')renderVideoPage(data.bvid,data.title);
}

function renderHome(){
document.body.innerHTML=
'<div class="header"><span class="h-title" style="font-size:18px">📺 视频速览</span><div id="loginBar"><button class="h-login" onclick="showLogin()">扫码登录</button></div></div>'+
'<div class="search-wrap"><div class="search-box"><div class="sb-in"><span class="ico">🔍</span><input type="text" id="searchInput" placeholder="搜索 UP 主名字" autocomplete="off" onkeydown="if(event.key===\'Enter\')doSearch()"></div><button class="sb-go" onclick="doSearch()">搜索</button></div></div>'+
'<div class="sec" id="followSection" style="display:none"><div class="sec-head"><h3>⭐ 我关注的 UP 主</h3></div><div class="ffilter"><span class="fi">🔎</span><input type="text" id="followFilter" placeholder="筛选关注的 UP 主…" oninput="filterFollow(this.value)"></div><div class="follow-grid" id="followList"></div></div>'+
'<div class="content" id="list" style="padding-top:8px"><div class="empty"><div class="ico">📺</div><div class="t">登录后可查看关注的 UP 主</div><div class="s">或直接搜索任意 UP 主名字</div></div></div>'+
'<div class="modal" id="loginModal"><div class="modal-box"><h3>扫码登录 B站</h3><p class="tip">请用 B站 APP 扫描</p><img class="qr" id="qrImage" src="" alt="QR"><p class="tip" id="qrStatus">等待扫码…</p><button class="close-btn" onclick="closeLogin()">取消</button></div></div>';
window.doSearch=function(){
var name=document.getElementById('searchInput').value.trim();if(!name)return;
var lst=document.getElementById('list');lst.innerHTML='<div class="loading"><div class="spinner"></div>搜索中…</div>';
fetch('/api/search_up?name='+encodeURIComponent(name)).then(function(r){return r.json()}).then(function(d){
if(!d.results||!d.results.length){lst.innerHTML='<div class="empty"><div class="ico">🔍</div><div class="t">没有找到「'+he(name)+'」</div><div class="s">换个名字试试</div></div>';return}
if(d.results.length===1){navUP(d.results[0].mid);return}
var rs=d.results.slice(0,20);
var h='<div class="sr-head">找到 '+d.results.length+' 位 UP 主，点击查看视频</div>';
rs.forEach(function(u){
h+='<div class="sr-item" onclick="navUP('+u.mid+')">'+
'<img src="'+he(u.face)+'" loading="lazy" referrerpolicy="no-referrer" onerror="this.onerror=null;this.src=noFace()">'+
'<div class="sr-info"><div class="sr-name">'+he(u.uname)+'</div>'+
'<div class="sr-sign">'+he(u.sign||'这个人很神秘')+'</div>'+
'<div class="sr-meta">'+fmt(u.fans)+' 粉丝 · '+fmt(u.videos)+' 个视频</div></div></div>';
});
lst.innerHTML=h;
}).catch(function(){lst.innerHTML='<div class="error">搜索失败<small>网络异常，请重试</small></div>'});
};
checkLogin();
}
var _follows=[];
function filterFollow(kw){
kw=(kw||'').trim().toLowerCase();
var fl=document.getElementById('followList');if(!fl)return;
var list=_follows;
if(kw)list=_follows.filter(function(u){return (u.uname||'').toLowerCase().indexOf(kw)>=0});
if(!list.length){fl.innerHTML='<div class="empty" style="grid-column:1/-1;padding:30px 0"><div class="t">没有匹配的 UP 主</div></div>';return}
var h='';
list.forEach(function(u){
h+='<div class="follow-card" onclick="navUP('+u.mid+')"><img src="'+he(u.face)+'" loading="lazy" referrerpolicy="no-referrer" onerror="this.onerror=null;this.src=noFace()"><div class="uname">'+he(u.uname)+'</div><div class="sign">'+he((u.sign||'').slice(0,18))+'</div></div>';
});
fl.innerHTML=h;
}

function renderUPPage(mid){
if(!mid||mid==='undefined'){document.body.innerHTML='<div class="header"><a class="h-btn" href="'+location.pathname+'">←</a><span class="h-title">出错了</span></div><div class="error">无效的 UP 主 ID</div>';return}
_mid=mid;_page=1;_all=[];_up=null;
var vv=_view||'card';var ss=_sort||'newest';
function vbtn(k,label){return '<button class="vbtn'+(vv===k?' on':'')+'" data-v="'+k+'" onclick="setView(\''+k+'\')">'+label+'</button>'}
function sbtn(k,label){return '<button class="pill'+(ss===k?' on':'')+'" data-k="'+k+'" onclick="sortV(\''+k+'\',this)">'+label+'</button>'}
document.body.innerHTML='<div class="header"><a class="h-btn" href="'+location.pathname+'">←</a><span class="h-title">加载中…</span></div>'+
'<div id="upHead"></div>'+
'<div class="up-tools">'+
'<div class="toolbar"><div class="pills" id="sortPills">'+
sbtn('newest','最新发布')+sbtn('hot','最多播放')+sbtn('comment','最多评论')+
'</div><span class="count" id="vcount"></span></div>'+
'<div class="viewbar"><span class="vlabel">排列</span><div class="vseg" id="viewSeg">'+
vbtn('card','卡片')+vbtn('compact','紧凑')+vbtn('grid','网格')+vbtn('month','按月')+
'</div></div></div>'+
'<div class="content" id="uplist"><div class="loading"><div class="spinner"></div>加载视频…</div></div>';
loadUPInfo(mid);
loadUPVideos(mid,1);
}
async function loadUPInfo(mid){
if(!mid)return;
try{
var sr=await fetch('/api/search_up?name='+mid).then(function(r){return r.json()});
var head=document.getElementById('upHead');if(!head)return;
if(sr.results&&sr.results.length){
var u=sr.results[0];_up=u;var ht=document.querySelector('.h-title');if(ht)ht.textContent=u.uname;
head.innerHTML='<div class="up-info"><img src="'+he(u.face)+'" referrerpolicy="no-referrer" onerror="this.onerror=null;this.src=noFace()"><div style="min-width:0;flex:1"><div class="name">'+he(u.uname)+'</div><div class="sign">'+he((u.sign||'').slice(0,60)||'这个人很神秘，什么都没写')+'</div><div class="stat" id="upStat">'+fmt(u.fans)+' 粉丝 · '+fmt((_total!=null?_total:(u.videos||0)))+' 个视频</div></div></div>';
updateUpStat();
}else{var ht2=document.querySelector('.h-title');if(ht2)ht2.textContent='UP 主 (MID:'+mid+')'}
}catch(e){var ht3=document.querySelector('.h-title');if(ht3)ht3.textContent='UP 主 (MID:'+mid+')'}
}
function updateUpStat(){var s=document.getElementById('upStat');if(!s||!_up)return;s.textContent=fmt(_up.fans)+' 粉丝 · '+fmt(_total!=null?_total:(_up.videos||0))+' 个视频'}
async function loadUPVideos(mid,page){
if(!mid||mid==='undefined'){var el=document.getElementById('uplist');if(el)el.innerHTML='<div class="error">无效的 UP 主 ID</div>';return}
var ord=_sort==='hot'?'click':'pubdate';
var lst0=document.getElementById('uplist');
if(lst0&&lst0.querySelector('#vlist'))lst0.innerHTML='<div class="loading"><div class="spinner"></div>加载视频…</div>';
try{
var d=await fetch('/api/all_videos?mid='+mid+'&page='+page+'&ps='+PS+'&order='+ord).then(function(r){return r.json()});
if(!d.videos){throw new Error(d.error||'返回数据为空')}
_page=page;_total=d.count||0;_all=d.videos;
if(_sort==='comment')_all.sort(bySort('comment'));
var vcEl=document.getElementById('vcount');if(vcEl)vcEl.textContent='共 '+_total+' 个';
updateUpStat();
var lst=document.getElementById('uplist');if(!lst)return;
lst.innerHTML='<div id="vlist"></div>';
renderCards(_all);
renderPager();
}catch(e){var el=document.getElementById('uplist');if(el)el.innerHTML='<div class="error">加载失败<small>'+he(e.message)+'</small></div>'}
}
function vOpen(v){return "window.open(location.pathname+'?bvid="+v.bvid+"&title="+encT(v.title)+"','_blank')"}
function scoreBadges(sc){return '<div class="scores">'+
'<span class="sc'+(sc.learning>=7?' hi':'')+'">学 '+((sc.learning||0).toFixed(1))+'</span>'+
'<span class="sc'+(sc.knowledge>=7?' hi':'')+'">知 '+((sc.knowledge||0).toFixed(1))+'</span>'+
'<span class="sc'+(sc.horizon>=7?' hi':'')+'">视 '+((sc.horizon||0).toFixed(1))+'</span>'+
'<span class="sc ov">综合 '+((sc.overall||0).toFixed(1))+'</span></div>'}
function bySort(o){if(o==='hot')return function(a,b){return(b.play||0)-(a.play||0)};if(o==='comment')return function(a,b){return(b.comment||0)-(a.comment||0)};return function(a,b){return(b.created||0)-(a.created||0)}}
function cardRows(vids){
var c='';
vids.forEach(function(v){
c+='<div class="card" onclick="'+vOpen(v)+'">'+
'<div class="card-inner"><div class="thumb"><img src="'+he(v.pic)+'" loading="lazy" referrerpolicy="no-referrer" onerror="this.onerror=null;this.src=noCover()"><span class="dur">'+he(v.length)+'</span></div>'+
'<div class="info"><div class="title">'+he(v.title)+'</div>'+
'<div class="meta"><span>📅 '+ts(v.created)+'</span><span>👁 '+fmt(v.play)+'</span><span>💬 '+fmt(v.comment)+'</span></div>'+scoreBadges(v.scores||{})+'</div></div></div>';
});
return c;
}
function compactRows(vids){
var c='';
vids.forEach(function(v){
var sc=v.scores||{};
c+='<div class="crow" onclick="'+vOpen(v)+'">'+
'<div class="crow-t">'+he(v.title)+'</div>'+
'<div class="crow-m"><span>📅 '+ts(v.created)+'</span><span>👁 '+fmt(v.play)+'</span><span>💬 '+fmt(v.comment)+'</span>'+
'<span class="sc'+(sc.learning>=7?' hi':'')+'">学 '+((sc.learning||0).toFixed(1))+'</span>'+
'<span class="sc'+(sc.knowledge>=7?' hi':'')+'">知 '+((sc.knowledge||0).toFixed(1))+'</span>'+
'<span class="sc'+(sc.horizon>=7?' hi':'')+'">视 '+((sc.horizon||0).toFixed(1))+'</span>'+
'<span class="sc ov">综合 '+((sc.overall||0).toFixed(1))+'</span>'+
'</div></div>';
});
return c;
}
function gridCards(vids){
var c='';
vids.forEach(function(v){
var sc=v.scores||{};
c+='<div class="gcard" onclick="'+vOpen(v)+'">'+
'<div class="gthumb"><img src="'+he(v.pic)+'" loading="lazy" referrerpolicy="no-referrer" onerror="this.onerror=null;this.src=noCover()"><span class="dur">'+he(v.length)+'</span></div>'+
'<div class="gbody"><div class="gtitle">'+he(v.title)+'</div>'+
'<div class="gmeta"><span>👁 '+fmt(v.play)+'</span><span>💬 '+fmt(v.comment)+'</span></div>'+
'<div class="gscores"><span class="sc'+(sc.overall>=7?' hi':'')+'">综合 '+((sc.overall||0).toFixed(1))+'</span></div>'+
'</div></div>';
});
return c;
}
function monthGroups(vids){
var map={},order=[];
vids.forEach(function(v){
var d=new Date((v.created||0)*1000);var k=d.getFullYear()*100+(d.getMonth()+1);
if(!map[k]){map[k]=[];order.push(k)}
map[k].push(v);
});
order.sort(function(a,b){return b-a});
var h='';
order.forEach(function(k){
var arr=map[k];arr.sort(bySort(_sort));
h+='<div class="mgroup"><div class="mhead">'+Math.floor(k/100)+'年'+(k%100)+'月<span>'+arr.length+' 个</span></div>'+compactRows(arr)+'</div>';
});
return h;
}
function renderCards(vids){
var vl=document.getElementById('vlist');if(!vl)return;
if(!vids||!vids.length){vl.className='';vl.innerHTML='<div class="empty"><div class="ico">📭</div><div class="t">暂无视频</div></div>';return}
var m=_view||'card';
if(m==='compact'){vl.className='';vl.innerHTML=compactRows(vids)}
else if(m==='grid'){vl.className='vgrid';vl.innerHTML=gridCards(vids)}
else if(m==='month'){vl.className='';vl.innerHTML=monthGroups(vids)}
else{vl.className='';vl.innerHTML=cardRows(vids)}
}
function setView(v){
_view=v;try{localStorage.setItem('upview',v)}catch(e){}
var bs=document.querySelectorAll('#viewSeg .vbtn');
for(var i=0;i<bs.length;i++)bs[i].classList.toggle('on',bs[i].getAttribute('data-v')===v);
renderCards(_all);
}
function renderPager(){
var t=Math.ceil(_total/PS);if(t<=1)return;
var lst=document.getElementById('uplist');if(!lst)return;
var p=document.createElement('div');p.className='pagination';
var h='<button onclick="goPage(1)"'+(_page===1?' disabled':'')+'>&laquo;</button>';
h+='<button onclick="goPage('+(_page-1)+')"'+(_page===1?' disabled':'')+'>&lsaquo;</button>';
var s=Math.max(1,_page-2),e=Math.min(t,_page+2);
for(var i=s;i<=e;i++)h+='<button onclick="goPage('+i+')"'+(_page===i?' class="active"':'')+'>'+i+'</button>';
h+='<button onclick="goPage('+(_page+1)+')"'+(_page===t?' disabled':'')+'>&rsaquo;</button>';
h+='<button onclick="goPage('+t+')"'+(_page===t?' disabled':'')+'>&raquo;</button>';
p.innerHTML=h;lst.appendChild(p);
}
function goPage(p){
if(!_mid)return;
loadUPVideos(_mid,p);
window.scrollTo({top:0,behavior:'smooth'});
}
function sortV(order,btn){
_sort=order;try{localStorage.setItem('upsort',order)}catch(e){}
if(btn){var ps=document.querySelectorAll('#sortPills .pill');for(var i=0;i<ps.length;i++)ps[i].classList.remove('on');btn.classList.add('on')}
if(order==='comment'){var v=[].concat(_all);v.sort(bySort('comment'));_all=v;renderCards(_all);return}
loadUPVideos(_mid,1);
window.scrollTo({top:0,behavior:'smooth'});
}

function renderVideoPage(bvid,title){
_subText='';_subTitle=title||'';_subSource='';_curVid=bvid;_tab='sum';_sumHtml='';_subHtml='';_sumData=null;_loaded={};
document.body.innerHTML='<div class="header"><button class="h-btn" onclick="goBack()">←</button><span class="h-title">'+he(title||'视频详情')+'</span></div>'+
'<div class="tabs"><div class="tab on" id="tabSum" onclick="switchTab(\'sum\')">🤖 AI 概括</div><div class="tab" id="tabSub" onclick="switchTab(\'sub\')">📜 字幕文字版</div></div>'+
'<div class="panel" id="panel"><div class="loading"><div class="spinner"></div>加载中…</div></div>'+
'<div style="height:86px"></div>'+
'<div class="bottom-bar"><button class="play-btn" onclick="window.open(\'https://www.bilibili.com/video/'+he(bvid)+'\',\'_blank\')">▶️ 在 B站 播放</button></div>';
loadSummary(bvid);
}
function switchTab(t){
_tab=t;
var a=document.getElementById('tabSum'),b=document.getElementById('tabSub');
if(a)a.classList.toggle('on',t==='sum');
if(b)b.classList.toggle('on',t==='sub');
if(t==='sub'&&!_loaded.sub){loadSub(_curVid)}
if(t==='sum'&&!_loaded.sum&&!_sumHtml){loadSummary(_curVid)}
renderPanel();
}
function renderPanel(){
var p=document.getElementById('panel');if(!p)return;
if(_tab==='sum'){
p.innerHTML=_sumHtml||'<div class="loading"><div class="spinner"></div>AI 分析中…</div>';
}else{
p.innerHTML=_subHtml||'<div class="loading"><div class="spinner"></div>获取字幕中…</div>';
var b=document.getElementById('subBody');if(b)b.style.fontSize=_subFs+'px';
}
}
function tsSec(ts){var p=String(ts||'').split(':');if(p.length<2)return 0;return (parseInt(p[0],10)||0)*60+(parseInt(p[1],10)||0)}
function vUrl(sec){return 'https://www.bilibili.com/video/'+_curVid+'?t='+sec}
async function loadSummary(bvid){
_loaded.sum=true;
try{
var r=await fetch('/api/summarize?bvid='+bvid);var d=await r.json();
_sumData=d;
var h='<div class="sum-tools"><button class="tool-btn" onclick="copySummary()">📋 复制</button><button class="tool-btn primary" onclick="exportSummaryMd()" style="margin-left:auto">⬇️ MD</button></div>';
if(d.category||d.source||d.recommendation){
h+='<div class="sum-tags">';
if(d.category)h+='<span class="sum-cat">'+he(d.category)+'</span>';
if(d.recommendation)h+='<span class="src-tag warn">'+he(d.recommendation)+'</span>';
if(d.source==='bilibili_ai')h+='<span class="src-tag">B站 AI 总结</span>';
else if(d.source==='llm')h+='<span class="src-tag">AI 概括</span>';
else if(d.source==='desc')h+='<span class="src-tag warn">仅视频简介</span>';
h+='</div>';
}
if(d.source==='desc')h+='<div class="src-note">没有 B站 AI 总结，也暂时无法调用 AI 概括，以下为视频简介原文。</div>';
if(d.summary)h+='<div class="sum-text">'+he(d.summary)+'</div>';
if(d.outline&&d.outline.length){
h+='<div>';
d.outline.forEach(function(o){
h+='<div class="outline-item"><div class="outline-title"><a class="outline-ts" href="'+vUrl(o.timestamp||0)+'" target="_blank" rel="noopener">'+fmtTs(o.timestamp||0)+'</a><span>'+he(o.title||'')+'</span></div>';
if(o.points&&o.points.length){h+='<ul class="outline-points">';o.points.forEach(function(pt){h+='<li>'+he(pt.text)+'</li>'});h+='</ul>'}
h+='</div>';
});
h+='</div>';
}
_sumHtml=h;
if(_tab==='sum')renderPanel();
}catch(e){
_sumHtml='<div class="error">AI 概括获取失败<small>'+he(e.message)+'</small></div>';
if(_tab==='sum')renderPanel();
}
}
async function loadSub(bvid){
_loaded.sub=true;
try{
var r=await fetch('/api/subtitle?bvid='+bvid);var d=await r.json();
if(d.text&&d.text.length>20){
_subText=d.text;_subSource=d.source||'';
_subHtml=buildSub(d.text,d.source);
}else{
var hint=d.hint||d.text||'该视频没有可用的文字版';
var btn=(d.login===false)?'<div style="margin-top:14px"><button class="tool-btn primary" onclick="location.href=\''+location.pathname+'\'">去首页扫码登录</button></div>':'';
_subHtml='<div class="empty"><div class="ico">📜</div><div class="t">暂无字幕</div><div class="s" style="max-width:280px;margin:0 auto;line-height:1.6">'+he(hint)+'</div>'+btn+'</div>';
}
if(_tab==='sub')renderPanel();
}catch(e){
_subHtml='<div class="error">字幕获取失败<small>'+he(e.message)+'</small></div>';
if(_tab==='sub')renderPanel();
}
}
function buildSub(text,source){
var h='<div class="sub-tools">'+
'<button class="tool-btn" onclick="copySub()">📋 复制</button>'+
'<button class="tool-btn" onclick="subFont(-1)">A−</button>'+
'<button class="tool-btn" onclick="subFont(1)">A+</button>'+
'<button class="tool-btn primary" onclick="exportSub()" style="margin-left:auto">⬇️ TXT</button>'+
'<button class="tool-btn blue" onclick="exportMd()">⬇️ MD</button>'+
'</div>';
var lines=text.split('\n');
var body='';
if(source==='bilibili_ai'){
lines.forEach(function(l){
var m=l.match(/^\[(\d{1,2}:\d{2})\]\s*(.*)$/);
if(m){body+='<div class="sub-line"><a class="ts" href="'+vUrl(tsSec(m[1]))+'" target="_blank" rel="noopener">'+m[1]+'</a><span class="tx">'+he(m[2])+'</span></div>';}
else if(l.trim()){body+='<div class="sub-line"><span class="tx">'+he(l)+'</span></div>';}
});
}else{
var hit=0;
lines.forEach(function(l){
var m=l.match(/^(\d+)\.\s*(.*)$/);
if(m){hit++;body+='<div class="sub-line"><span class="no">'+m[1]+'</span><span class="tx">'+he(m[2])+'</span></div>';}
else if(l.trim()){body+='<div class="sub-line"><span class="tx">'+he(l)+'</span></div>';}
});
if(hit<lines.length*0.5){body='<div class="sub-plain">'+he(text)+'</div>'}
}
h+='<div class="sub-body" id="subBody" style="font-size:'+_subFs+'px">'+body+'</div>';
return h;
}
function subFont(dir){
_subFs=Math.min(22,Math.max(12,_subFs+dir));
try{localStorage.setItem('subfs',_subFs)}catch(e){}
var b=document.getElementById('subBody');
if(b)b.style.fontSize=_subFs+'px';
toast('字号 '+_subFs+'px');
}
function copySub(){
if(!_subText){toast('暂无字幕');return}
copyText(_subText,'已复制 '+_subText.length+' 字');
}
function dlFile(content,name,mime){
var blob=new Blob(['\ufeff'+content],{type:mime+';charset=utf-8'});
var a=document.createElement('a');
a.href=URL.createObjectURL(blob);
a.download=name;
document.body.appendChild(a);a.click();a.remove();
setTimeout(function(){URL.revokeObjectURL(a.href)},1500);
}
function safeName(){
return ((_subTitle||'bilibili_subtitle').replace(/[\\/:*?"<>|]/g,'_').slice(0,80))||'bilibili_subtitle';
}
function exportSub(){
if(!_subText){toast('暂无字幕');return}
dlFile(_subText,safeName()+'.txt','text/plain');
toast('已导出 TXT');
}
function exportMd(){
if(!_subText){toast('暂无字幕');return}
var lines=_subText.split('\n');
var md='# '+(_subTitle||'字幕')+'\n\n';
if(_subSource==='bilibili_ai'){
md+='> 来源：B站 AI 字幕\n\n';
lines.forEach(function(l){
var m=l.match(/^\[(\d{1,2}:\d{2})\]\s*(.*)$/);
if(m){md+='- **'+m[1]+'** '+m[2]+'\n';}
else if(l.trim()){md+='- '+l.trim()+'\n';}
});
}else{
if(_subSource==='llm')md+='> 来源：AI 生成文字版（无官方字幕，根据标题简介生成）\n\n';
else if(_subSource==='desc')md+='> 来源：视频简介（无官方字幕）\n\n';
else md+='> 来源：CC 字幕\n\n';
lines.forEach(function(l){
if(l.trim())md+=l+'\n';
});
}
dlFile(md,safeName()+'.md','text/markdown');
toast('已导出 Markdown');
}
function copyText(text,okMsg){
if(!text){toast('暂无可复制内容');return}
var ok=function(){toast(okMsg||'已复制')};
var fb=function(){
var ta=document.createElement('textarea');ta.value=text;
ta.style.cssText='position:fixed;left:-9999px;top:0';
document.body.appendChild(ta);ta.select();
try{document.execCommand('copy');ok()}catch(e){toast('复制失败')}
ta.remove();
};
if(navigator.clipboard&&navigator.clipboard.writeText){
navigator.clipboard.writeText(text).then(ok).catch(fb);
}else{fb()}
}
function sumToText(){
if(!_sumData)return '';
var d=_sumData;var out='';
if(d.category)out+='【'+d.category+'】\n';
if(d.summary)out+=d.summary+'\n\n';
if(d.outline&&d.outline.length){
d.outline.forEach(function(o){
out+='['+fmtTs(o.timestamp||0)+'] '+(o.title||'')+'\n';
if(o.points&&o.points.length)o.points.forEach(function(pt){out+='  · '+(pt.text||'')+'\n'});
});
}
return out.trim();
}
function copySummary(){
if(!_sumData){toast('暂无概括');return}
copyText(sumToText(),'已复制概括');
}
function exportSummaryMd(){
if(!_sumData){toast('暂无概括');return}
var d=_sumData;
var md='# '+(_subTitle||'视频')+'\n\n';
if(d.category)md+='> 分类：'+d.category+'\n\n';
if(d.summary)md+=d.summary+'\n\n';
if(d.outline&&d.outline.length){
md+='## 内容提纲\n\n';
d.outline.forEach(function(o){
md+='### ['+fmtTs(o.timestamp||0)+'] '+(o.title||'')+'\n\n';
if(o.points&&o.points.length){
o.points.forEach(function(pt){md+='- '+(pt.text||'')+'\n'});
md+='\n';
}
});
}
dlFile(md,safeName()+'_概括.md','text/markdown');
toast('已导出概括 MD');
}
</script>
</body>
</html>'''


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)

        if path.startswith('/api/'):
            try:
                status, body = handle_api(path, query)
                self.send_response(status)
                self.send_header('Content-Type','application/json; charset=utf-8')
                self.send_header('Access-Control-Allow-Origin','*')
                self.end_headers()
                self.wfile.write(json.dumps(body,ensure_ascii=False).encode())
            except Exception as e:
                self.send_response(500)
                self.send_header('Content-Type','application/json')
                self.send_header('Access-Control-Allow-Origin','*')
                self.end_headers()
                self.wfile.write(json.dumps({'error':str(e)},ensure_ascii=False).encode())
            return

        self.send_response(200)
        self.send_header('Content-Type','text/html; charset=utf-8')
        self.send_header('Referrer-Policy','no-referrer')
        self.end_headers()
        self.wfile.write(HTML.encode())

    def log_message(self,*a): pass

if __name__=='__main__':
    print(f'[INFO] 启动B站UP主视频速览 端口:{PORT}')
    print(f'[INFO] LLM: {"已配置" if LLM_API_KEY else "未配置"}')
    if _load_login_state():
        print(f'[INFO] 登录已恢复: {_login_info["uname"]}')
    HTTPServer(('0.0.0.0',PORT),Handler).serve_forever()
