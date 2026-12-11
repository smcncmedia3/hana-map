"""유튜브 인기 영상 수집 → 사이트(data/yt_trending.json)·구글애즈 스크립트용 목록(data/yt_targets.json)

YouTube Data API v3(공식)만 사용. 키는 저장소 Secret YT_API_KEY (없으면 아무것도 하지 않음)
 매시 20·50분: 후보 풀(data/yt_pool.json)의 조회수를 다시 읽음. 매일 0시 직후 첫 조회수를 그날의 기준값(day)으로 저장
 3시간마다: 새 후보 찾기(장르별 최근 48시간 업로드 중 4분 이상 영상 조회수 상위 + 인기 차트)
 하루 1번(0시 직후 첫 실행): '어제 하루(0~24시) 동안 늘어난 조회수' 순으로 게재위치 대상 30개 교체
   어제 늘어난 조회수 = 오늘 0시 기준값 − 어제 0시 기준값 (어제 올라온 영상은 오늘 0시 조회수 전체)
   기준값이 없는 영상(처음 며칠·도중에 발견)은 최근 증가 속도 × 24시간으로 추정하고 표시(est)
 대상 규칙: 안전 필터 통과 · 채널당 2개 (필터에 걸리면 다음 교체를 기다리지 않고 즉시 제외)
 할당량(기본 하루 10,000): search 100 × (7장르 × 8회 + 추가 4장르 × 4회 + 긴 영상 4장르 × 4회) = 8,800 + 조회수 읽기·차트 ≈ 500 → 약 9,300
"""
import json, os, re, sys, time, urllib.parse, urllib.request, urllib.error
from datetime import datetime, timezone, timedelta

API = 'https://www.googleapis.com/youtube/v3/'
POOL, SITE, TARGETS = 'data/yt_pool.json', 'data/yt_trending.json', 'data/yt_targets.json'
CATS = [1, 17, 20, 22, 23, 24, 27]                      # 4~20분 영상을 찾는 장르. 뉴스(25)·음악(10)은 찾지 않음
CATS_LONG = [17, 20, 22, 24]                            # 20분 넘는 영상도 찾는 장르(6시간마다)
CATS_EXTRA = [2, 19, 26, 28]                            # 자동차·교통, 여행·이벤트, 노하우·스타일, 과학기술 (4~20분, 6시간마다 — 하루 한도 때문)
PERMANENT = {'news', 'bg', 'live', 'kids', 'short', 'lang', 'adult', 'block'}   # 바뀌지 않는 제외 사유 → 조회수를 다시 읽지 않음
SLOTS = [1, 4, 7, 10, 13, 16, 19, 22]                   # 게재위치 교체 시각(KST)
N_TARGET, PER_CHANNEL, MIN_HOLD_H, MAX_AGE_H, FRESH_H = 100, 2, 12, 168, 48
BAD = re.compile('사고|사망|숨진|숨져|살인|살해|폭행|성범죄|성폭|마약|자살|극단적|전쟁|폭격|테러|참사|화재|도박|카지노|19금|탄핵|대통령|국회|여당|야당|민주당|국민의힘'
                 '|선거|검찰|구속|재판|피의자|논란|폭로|저격|혐오|코인|비트코인|리딩방|대출|불륜|바람난|외도|충격|경악|사별|불나|불탄|체포')
HANGUL = re.compile('[가-힣]')
# 선정적인 제목 (브랜드 안전) — 연애·성적 상황극, 노출 등
ADULT = re.compile(r'임신|여사친|남사친|자취방|동거|원나잇|키스|스킨십|섹시|노출|비키니|속옷|란제리|수영복|야한|야동|19\s*금|베드신|몸매|글래머|가슴골|엉덩이|첫날\s*밤|모텔'
                   r'|유혹|헌팅|썸\s*(녀|남|타)|후방\s*주의|\bbj\b|벗(고|은|기|겨)', re.I)
BLOCK_FILE = 'ads/yt_block.txt'   # 직접 제외: 한 줄에 영상 ID 하나, 또는 '채널: 채널 이름'
BLOCK = {'ids': set(), 'ch': set()}


def load_block():
    try:
        for ln in open(BLOCK_FILE, encoding='utf-8'):
            ln = ln.split('#')[0].strip()
            if not ln: continue
            if ln.startswith('채널:'): BLOCK['ch'].add(ln[3:].strip())
            else: BLOCK['ids'].add(ln)
    except FileNotFoundError:
        pass
# 틀어만 놓고 화면은 안 보는 영상: 음악 카테고리 전체, 뮤직비디오·음원, 플레이리스트·모음, ASMR·수면·공부용, 라디오·팟캐스트·오디오북
BG = re.compile(r'\bM\s*/?\s*V\b|뮤직\s*비디오|music\s*video|official\s*(video|audio|visualizer)|lyric|가사|[\(\[]\s*audio\s*[\)\]]|음원'
                r'|playlist|플레이리스트|플리\b|노래\s*모음|모음집|연속\s*(듣기|재생)|광고\s*없는|\d+\s*시간\s*(연속|반복|재생|듣기)'
                r'|asmr|백색\s*소음|수면|잠\s*잘\s*때|잠\s*안\s*올\s*때|명상|lo-?fi|\bbgm\b|브금|공부할\s*때|집중할\s*때|일할\s*때'
                r'|라디오|팟캐스트|podcast|오디오북|audiobook|낭독'
                r'|visual\s*artwork|\s[-–—]\s*[‘\'"“][^’\'"”]{1,60}[’\'"”]', re.I)   # 가수 - ‘곡명’ 형식(무대·음원 영상)
KST = timezone(timedelta(hours=9))


def api(path, **params):
    params['key'] = os.environ['YT_API_KEY']
    url = API + path + '?' + urllib.parse.urlencode(params)
    try:
        with urllib.request.urlopen(url, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        body = e.read().decode('utf-8', 'replace')[:300].replace(os.environ['YT_API_KEY'], '***')
        raise RuntimeError(f'{path} {e.code} {body}')


def load(p, d):
    try:
        return json.load(open(p, encoding='utf-8'))
    except Exception:
        return d


def save(p, o):
    json.dump(o, open(p, 'w', encoding='utf-8'), ensure_ascii=False, separators=(',', ':'))


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def parse_ts(s):
    return datetime.fromisoformat(s.replace('Z', '+00:00')).timestamp()


def dur(s):
    m = re.fullmatch(r'P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?', s or '')
    if not m: return 0
    d, h, mi, se = (int(x or 0) for x in m.groups())
    return ((d * 24 + h) * 60 + mi) * 60 + se


def discover(now, log, with_long):
    """쇼츠가 조회수 상위를 다 차지하므로 길이 조건(4~20분, 20분 초과)을 걸어 찾음 → 4분 미만 영상은 인기 차트로만 들어옴"""
    ids = set()
    after = iso(now - FRESH_H * 3600)
    for c in [None, 1, 20]:
        try:
            kw = dict(part='id', chart='mostPopular', regionCode='KR', maxResults=50)
            if c: kw['videoCategoryId'] = c
            ids |= {i['id'] for i in api('videos', **kw).get('items', [])}
        except RuntimeError as e:
            log.setdefault('chart_skipped', []).append(c)      # 차트가 없는 장르
    for d, cats in [('medium', CATS + (CATS_EXTRA if with_long else []))] + ([('long', CATS_LONG)] if with_long else []):
        for c in cats:
            try:
                r = api('search', part='id', type='video', order='viewCount', regionCode='KR', relevanceLanguage='ko',
                        publishedAfter=after, videoCategoryId=c, videoDuration=d, maxResults=50)
                ids |= {i['id']['videoId'] for i in r.get('items', []) if i.get('id', {}).get('videoId')}
            except RuntimeError as e:
                log.setdefault('search_errors', []).append(str(e)[:200])
    return ids


def refresh(pool, ids, now):
    ids = list(ids)
    seen = set()
    for i in range(0, len(ids), 50):
        r = api('videos', part='snippet,contentDetails,statistics,status,liveStreamingDetails', id=','.join(ids[i:i + 50]), maxResults=50)
        for it in r.get('items', []):
            sn, st = it['snippet'], it.get('statistics', {})
            if 'viewCount' not in st: continue
            v = pool.setdefault(it['id'], {'first': now, 'hist': []})
            v.update(t=sn.get('title', ''), ch=sn.get('channelTitle', ''), cid=sn.get('channelId', ''), c=int(sn.get('categoryId') or 0),
                     pub=parse_ts(sn['publishedAt']), len=dur(it.get('contentDetails', {}).get('duration')),
                     live=sn.get('liveBroadcastContent', 'none') != 'none' or 'liveStreamingDetails' in it,
                     kids=bool(it.get('status', {}).get('madeForKids')),
                     lang=(sn.get('defaultAudioLanguage') or sn.get('defaultLanguage') or '')[:2])
            v['hist'] = (v['hist'] + [[now, int(st['viewCount'])]])[-6:]
            dk, t0 = day_key(now)
            if now - t0 < 3 * 3600 and dk not in v.get('day', {}):      # 0시~3시 사이 첫 조회수 = 그날 0시 기준값
                v['day'] = {k: x for k, x in v.get('day', {}).items() if k >= day_key(now - 3 * 86400)[0]}
                v['day'][dk] = [now, int(st['viewCount'])]
            seen.add(it['id'])
    for i in ids:                                               # 삭제·비공개된 영상
        if i not in seen: pool.pop(i, None)


def why(v, now):
    w = []
    if v['c'] == 25: w.append('news')
    if BAD.search(v['t']): w.append('word')
    if ADULT.search(v['t']): w.append('adult')
    if v.get('id') in BLOCK['ids'] or v['ch'] in BLOCK['ch']: w.append('block')
    if v['live']: w.append('live')
    if v['kids']: w.append('kids')
    if v['c'] == 10 or v['ch'].endswith(' - Topic') or BG.search(v['t']): w.append('bg')
    if v['len'] <= 180: w.append('short')                     # 3분 이하 = 쇼츠 가능 길이
    if (now - v['pub']) / 3600 > MAX_AGE_H: w.append('old')
    if v['lang'] != 'ko' and not HANGUL.search(v['t'] + v['ch']): w.append('lang')
    return w


def day_key(ts):
    d = datetime.fromtimestamp(ts, KST)
    t0 = d.replace(hour=0, minute=0, second=0, microsecond=0)
    return t0.strftime('%Y-%m-%d'), t0.timestamp()


def yday(v, now):
    """어제(KST 0~24시) 늘어난 조회수. 반환 (값, 추정여부). 오늘 올라온 영상은 제외(None)"""
    tk, t0 = day_key(now); yk, y0 = day_key(t0 - 3600)
    if v['pub'] >= t0: return None, False
    d = v.get('day', {})
    end = d.get(tk)
    if end:
        if v['pub'] >= y0: return end[1], False                    # 어제 올라온 영상: 오늘 0시까지 조회수 전부
        if yk in d: return max(0, end[1] - d[yk][1]), False
    g, _ = growth(v, now)
    if g is None:
        age = (now - v['pub']) / 3600
        g = v['hist'][-1][1] / max(age, 1)
    return g * 24, True


def tday(v, now):
    """오늘 0시부터 지금까지 늘어난 조회수. 반환 (값, 추정여부)"""
    tk, t0 = day_key(now)
    cur = v['hist'][-1][1]
    if v['pub'] >= t0: return cur, False                          # 오늘 올라온 영상: 지금까지 조회수 전부
    d = v.get('day', {})
    if tk in d: return max(0, cur - d[tk][1]), False
    g, _ = growth(v, now)
    if g is None:
        age = (now - v['pub']) / 3600
        g = cur / max(age, 1)
    return g * max((now - t0) / 3600, 1), True


HOLD_FILE = 'ads/YT_HOLD'        # 이 파일이 있으면 목록 고정(자동 수집·교체 멈춤). 지우면 매일 0시 직후 '어제 하루' 기준으로 교체 재개
FORCE_FILE = 'ads/yt_force.txt'   # 한 번만 '지금 기준'으로 다시 뽑기: 이 파일 첫 줄(토큰)을 새 값으로 바꾸면 다음 실행에서 1회 재선정


def force_token():
    try:
        for ln in open(FORCE_FILE, encoding='utf-8'):
            ln = ln.split('#')[0].strip()
            if ln: return ln
    except FileNotFoundError:
        pass
    return None


def growth(v, now, boot=False):
    """직전 수집(20분~3시간 전 중 1시간 전에 가장 가까운 것) 대비 시간당 조회수 증가. 없으면 게시 6시간 이내만 평균으로 대신"""
    cur = v['hist'][-1][1]
    prev = [h for h in v['hist'][:-1] if 1200 <= now - h[0] <= 3 * 3600 + 600]
    if prev:
        p = min(prev, key=lambda h: abs(now - h[0] - 3600))
        return max(0, (cur - p[1]) / ((now - p[0]) / 3600)), round((now - p[0]) / 60)
    age = (now - v['pub']) / 3600
    if age <= 6 or boot: return cur / max(age, 0.5), 0
    return None, 0


def main():
    hold = os.path.exists(HOLD_FILE)
    if not os.environ.get('YT_API_KEY'):
        print('YT_API_KEY 없음 → 건너뜀'); return
    load_block()
    now = time.time()
    hour = datetime.fromtimestamp(now + 1800, KST).hour       # 매시 50분쯤 실행 → 다가오는 정시 기준
    st = load(POOL, {'videos': {}, 'last_discovery': 0})
    pool, log = st['videos'], {}
    tg = load(TARGETS, {'ids': [], 'entered': {}, 'updated': None})
    since = now - parse_ts(tg['updated']) if tg.get('updated') else 1e9
    today = day_key(now)[0]
    slot = tg.get('day') != today or not tg['ids']                 # 하루 1번: 날짜가 바뀐 뒤 첫 실행에서 교체
    ftok = force_token()
    forced = bool(ftok) and ftok != tg.get('force_token')
    if hold and not forced:
        print(json.dumps({'hold': True, 'skip': 'YT_HOLD 파일이 있어 목록을 고정합니다'}, ensure_ascii=False)); return
    if forced: slot = True
    mode = 'today' if forced or (tg.get('mode') == 'today' and tg.get('day') == today and not slot) else 'yday'
    disc = hour in SLOTS and now - st.get('last_discovery', 0) > 2 * 3600
    redo = st.get('ver') != 3                                  # 찾는 방식이 바뀌면 한 번 새로 찾음
    st['ver'] = 3
    if disc or not pool or redo:
        new = discover(now, log, with_long=hour in SLOTS[::2] or not pool or redo) - set(pool)
        for i in new: pool[i] = {'first': now, 'hist': []}
        st['last_discovery'] = now
        log['discovered'] = len(new)
    refresh(pool, [i for i, v in pool.items() if not v.get('x')], now)
    for i in [i for i, v in pool.items() if 'pub' not in v or (now - v['pub']) / 3600 > MAX_AGE_H]: pool.pop(i)   # 게시 7일이 지나면 후보에서 삭제

    for i, v in pool.items(): v['id'] = i
    ok = {i: v for i, v in pool.items() if not why(v, now)}
    ex, rank, est = {}, [], set()
    for i, v in pool.items():
        w = why(v, now)
        if w:
            for k in w: ex[k] = ex.get(k, 0) + 1
            if PERMANENT & set(w): v['x'] = 1
            continue
        g, e = (tday if mode == 'today' else yday)(v, now)
        if g is None: continue
        if e: est.add(i)
        rank.append((g, i))
    rank.sort(reverse=True)
    gmap = {i: g for g, i in rank}
    passed = len(ok)

    changes = None
    if slot:
        old = [i for i in tg['ids']]
        order = [i for _, i in rank]
        ids, per, capped = [], {}, 0
        for i in order:
            c = pool[i]['cid']
            if per.get(c, 0) >= PER_CHANNEL: capped += 1; continue
            per[c] = per.get(c, 0) + 1; ids.append(i)
            if len(ids) >= N_TARGET: break
        ex['chan'] = capped
        changes = {'add': len(set(ids) - set(old)), 'remove': len(set(old) - set(ids))} if old else None
        tg = {'updated': iso(now), 'day': today, 'ids': ids, 'entered': {i: tg['entered'].get(i, now) if i in old else now for i in ids},
              'urls': ['https://www.youtube.com/watch?v=' + i for i in ids], 'changes': changes, 'ex_chan': capped,
              'est': sum(1 for i in ids if i in est), 'mode': mode, 'force_token': ftok if forced else tg.get('force_token')}
        save(TARGETS, tg)
    else:
        tg['ids'] = [i for i in tg['ids'] if i in gmap]          # 필터에 걸린 영상은 교체 시각을 기다리지 않고 제외
        tg['urls'] = ['https://www.youtube.com/watch?v=' + i for i in tg['ids']]
        tg['entered'] = {i: tg['entered'].get(i, now) for i in tg['ids']}
        changes = tg.get('changes'); ex['chan'] = tg.get('ex_chan', 0)
        save(TARGETS, tg)

    vids = sorted(tg['ids'], key=lambda i: -gmap[i])
    last = parse_ts(tg['updated']) if tg.get('updated') else now
    site = {'collected': iso(now), 'basis': mode, 'hold': hold, 'yday': day_key(day_key(now)[1] - 3600)[0], 'selected': tg.get('updated'),
            'est': tg.get('est', 0), 'max_age_days': MAX_AGE_H // 24,
            'stats': {'candidates': len(pool), 'passed': passed}, 'excluded': sorted(([k, n] for k, n in ex.items() if n), key=lambda x: -x[1]),
            'changes': changes, 'ads': load(SITE, {}).get('ads') or {'status': 'pending'},
            'videos': [{'id': i, 't': pool[i]['t'], 'ch': pool[i]['ch'], 'c': pool[i]['c'], 'v': pool[i]['hist'][-1][1], 'g': round(gmap[i]), 'e': int(i in est),
                        'h': round((now - pool[i]['pub']) / 3600), 'st': 'new' if tg['entered'].get(i, 0) >= last - 60 and changes else 'keep'} for i in vids]}
    save(SITE, site); save(POOL, st)
    print(json.dumps({'pool': len(pool), 'passed': passed, 'ranked': len(rank), 'targets': len(vids), 'slot': slot, 'changes': changes, **log}, ensure_ascii=False))


if __name__ == '__main__':
    main()
