#!/usr/bin/env python3
"""Dopa DJ：讓 Dopa Man 網頁能叫這台 Mac 的「音樂」App 換歌。

只聽本機（127.0.0.1），只接受遊戲網頁的要求，只做六件事：
看歌單、看現在播什麼、播歌單裡的某一首、暫停、記住每首歌的 BPM、找歌詞。不改歌單。
只有找歌詞會連外：把歌名、表演者、長度傳給 lrclib.net，每首找到後就不再問。
BPM 和歌詞存在這台 Mac 的 ~/Library/Application Support/Dopa DJ/（bpm.json、lyrics.json）。
同一個資料夾的 scenes.json 可以指定每首歌的場景，沒有這個檔也能玩。
用法：python3 dopa-dj.py [--playlist 歌單名稱] [--open]
"""
import argparse, json, os, re, subprocess, sys, threading, time, unicodedata
import urllib.error, urllib.parse, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = 8798
GAME = 'https://weiduck.github.io/dopa-man/'
ORIGINS = {'https://weiduck.github.io'}
FAVORITES = ['喜好歌曲', '最愛歌曲', 'Favorite Songs', 'Favourite Songs']

BOOK = os.path.expanduser('~/Library/Application Support/Dopa DJ/bpm.json')
LYRICS = os.path.join(os.path.dirname(BOOK), 'lyrics.json')
SCENES = os.path.join(os.path.dirname(BOOK), 'scenes.json')
LRCLIB = 'https://lrclib.net/api/'
RETRY = 7 * 86400          # 找不到歌詞的歌，七天後再問一次

# 參數都用 argv 傳進去，不拼進程式碼
SCRIPT = '''
on fade(a, b, secs)
  tell application "Music"
    repeat with i from 1 to 12
      set sound volume to (a + (b - a) * i / 12) as integer
      delay secs / 12
    end repeat
  end tell
end fade

on run argv
  set cmd to item 1 of argv
  set tb to character id 31
  tell application "Music"
    if cmd is "playlists" then
      set out to ""
      repeat with p in user playlists
        set out to out & (name of p) & linefeed
      end repeat
      return out
    else if cmd is "list" then
      set out to ""
      repeat with t in tracks of user playlist (item 2 of argv)
        set cs to ""
        try
          set cs to cloud status of t as text
        end try
        set out to out & (persistent ID of t) & tb & (name of t) & tb & (artist of t) & tb & ((duration of t) as text) & tb & cs & linefeed
      end repeat
      return out
    else if cmd is "now" then
      set s to player state as text
      try
        set t to current track
        return s & tb & (persistent ID of t) & tb & (name of t) & tb & (artist of t) & tb & ((duration of t) as text) & tb & ((player position) as text)
      on error
        return s
      end try
    else if cmd is "volume" then
      if (count of argv) > 1 then set sound volume to (item 2 of argv) as integer
      return sound volume as text
    else if cmd is "play" then
      set v to (item 4 of argv) as integer
      set secs to (item 5 of argv) as integer
      set t to (first track of user playlist (item 2 of argv) whose persistent ID is (item 3 of argv))
      if player state is playing then my fade(v, 0, secs / 1000)
      set sound volume to 0
      play t
      my fade(0, v, 0.6)
      set sound volume to v
    else if cmd is "pause" then
      set v to (item 2 of argv) as integer
      if player state is playing then
        my fade(v, 0, 1.5)
        pause
      end if
      set sound volume to v
    end if
  end tell
end run
'''

lock = threading.Lock()
lyric_lock = threading.Lock()      # 找歌詞要連外，不能卡住換歌

# 簡體和正體互轉，用 macOS 內建的
HAN = """function run(a){ObjC.import('Foundation');
return a.slice(1).map(s=>$(s).stringByApplyingTransformReverse(a[0],false).js).join(String.fromCharCode(31))}"""


def han(way, *texts):
    r = subprocess.run(['osascript', '-l', 'JavaScript', '-', way, *texts], input=HAN, capture_output=True, text=True, timeout=20)
    out = r.stdout.rstrip('\n').split('\x1f')
    return out if not r.returncode and len(out) == len(texts) else list(texts)


def traditional(lines):
    """簡體歌詞轉成正體；日文和本來就是正體的不動"""
    text = '\n'.join(lines)
    if not re.search('[\u4e00-\u9fff]', text) or re.search('[\u3040-\u30ff]', text):
        return lines
    hans, hant = han('Hant-Hans', text)[0], han('Hans-Hant', text)[0]
    changed = lambda other: sum(a != b for a, b in zip(text, other))
    out = hant.split('\n')
    return out if changed(hant) > changed(hans) and len(out) == len(lines) else lines


CREDIT = re.compile(r'^(作?[词詞曲]|[编編]曲|作[词詞曲者].{0,4}|制作.{0,4}|[製制]作.{0,4}|[监監][制製]|混音.{0,4}|[录錄]音.{0,4}|母[带帶].{0,4}|和[声聲]|吉他|[贝貝]斯|鼓|原唱|演唱|歌手|[发發]行.{0,4}|出品.{0,4}|OP|SP|Lyrics by|Composed by|Produced by)\s*[:：]', re.I)


def parse(lrc):
    """LRC 變成 [[秒, 句子], ...]；空句子是間奏，留著好讓上一句消失"""
    rows, tag = [], re.compile(r'\[(\d+):(\d+(?:[.:]\d+)?)\]')
    for raw in lrc.splitlines():
        at = tag.findall(raw)
        text = re.sub(r'<\d+:\d+(?:\.\d+)?>', '', tag.sub('', raw)).strip()[:200]
        if not CREDIT.match(text):
            rows += [[round(int(m) * 60 + float(s.replace(':', '.')), 2), text] for m, s in at]
    rows.sort(key=lambda r: r[0])
    return rows[:500]


def scene_of(sid):
    """這首歌指定的場景：{scene, skip, words}。每次重讀，改了檔案不用重開；檔案壞了就當沒有"""
    kinds = {'bolt', 'rain', 'fire', 'sea', 'flower', 'star', 'heart'}
    try:
        with open(SCENES) as f:
            s = json.load(f)[sid]
        return dict(scene=str(s['scene'])[:20], skip=[k for k in s.get('skip', []) if k in kinds],
                    words={str(w)[:40]: k for w, k in s.get('words', {}).items() if w and k in kinds})
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def plain(s):
    """比對用：只留字母、數字和漢字"""
    return ''.join(c for c in unicodedata.normalize('NFKC', s).casefold() if c.isalnum())


def ask(path, **q):
    req = urllib.request.Request(LRCLIB + path + '?' + urllib.parse.urlencode(q), headers={'User-Agent': 'DopaDJ/1.0'})
    try:
        with urllib.request.urlopen(req, timeout=12) as r:
            return json.loads(r.read(3_000_000))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


def choose(song, hits):
    """表演者要對、長度差 2.5 秒以內才用，免得拿到別的版本、時間全錯。song 和 hits 都先轉成簡體"""
    name, short, artist = plain(song['name']), plain(bare(song['name'])), plain(song['artist'])
    good = []
    for h in hits:
        n, a, gap = plain(h['name']), plain(h['artist']), abs(h['duration'] - song['duration'])
        if gap <= 2.5 and short and short in n and a and artist and (a in artist or artist in a):
            good.append((n != name, gap, h['lrc']))
    return min(good, key=lambda g: g[:2])[2] if good else ''


def bare(name):
    return re.sub(r'[(（\[【].*?[)）\]】]', '', name).strip() or name


def find_lyrics(song):
    hit = ask('get', track_name=song['name'], artist_name=song['artist'], duration=round(song['duration']))
    if hit and hit.get('syncedLyrics'):
        return hit['syncedLyrics']
    name, artist = han('Hant-Hans', song['name'], song['artist'])
    s = dict(song, name=name, artist=artist)
    for q in (f'{bare(name)} {artist.strip("_ ")}', bare(name)):
        hits = [dict(name=h.get('trackName') or '', artist=h.get('artistName') or '', duration=h.get('duration') or 0, lrc=h['syncedLyrics'])
                for h in ask('search', q=q) or [] if h.get('syncedLyrics')]
        if hits:
            flat = han('Hant-Hans', *[h[k] for h in hits for k in ('name', 'artist')])
            for i, h in enumerate(hits):
                h['name'], h['artist'] = flat[2 * i:2 * i + 2]
        lrc = choose(s, hits)
        if lrc:
            return lrc
    return ''


def music(*args, timeout=20):
    r = subprocess.run(['osascript', '-', *map(str, args)], input=SCRIPT, capture_output=True, text=True, timeout=timeout)
    if r.returncode:
        raise RuntimeError(r.stderr.strip())
    return r.stdout.rstrip('\n')


def num(s):
    try:
        return float(s.replace(',', '.'))
    except ValueError:
        return 0.0


class DJ:
    def __init__(self, name):
        self.name, self.songs = name, []
        try:
            with open(BOOK) as f:
                self.book = {k: float(v) for k, v in json.load(f).items()}
        except (OSError, ValueError, AttributeError, TypeError):
            self.book = {}
        try:
            with open(LYRICS) as f:
                self.words = {k: v for k, v in json.load(f).items() if isinstance(v['lines'], list)}
        except (OSError, ValueError, AttributeError, TypeError, KeyError):
            self.words = {}

    def lyrics(self, sid, shift=None):
        """歌詞和這首的時間微調（秒，正的＝歌詞晚一點出來）"""
        song = next((s for s in self.songs if s['id'] == sid), None)
        if not song:
            raise ValueError('歌單裡沒有這首')
        w = self.words.get(sid)
        if not w or (not w['lines'] and time.time() - w.get('checked', 0) > RETRY):
            rows = parse(find_lyrics(song))
            texts = traditional([t for _, t in rows])
            w = dict(lines=[[r[0], t] for r, t in zip(rows, texts)], shift=0, checked=int(time.time()))
            self.keep(sid, w)
        if shift is not None:
            w = dict(w, shift=round(max(-15.0, min(15.0, shift)), 1))
            self.keep(sid, w)
        return dict(id=sid, lines=w['lines'], shift=w.get('shift', 0), scene=scene_of(sid))

    def keep(self, sid, w):
        self.words[sid] = w
        os.makedirs(os.path.dirname(LYRICS), exist_ok=True)
        with open(LYRICS + '.tmp', 'w') as f:
            json.dump(self.words, f, ensure_ascii=False)
        os.replace(LYRICS + '.tmp', LYRICS)

    def learn(self, sid, bpm):
        if sid not in {s['id'] for s in self.songs}:
            raise ValueError('歌單裡沒有這首')
        if not 50 <= bpm <= 220:
            raise ValueError('BPM 不合理')
        self.book[sid] = round(bpm, 1)
        os.makedirs(os.path.dirname(BOOK), exist_ok=True)
        with open(BOOK + '.tmp', 'w') as f:
            json.dump(self.book, f, indent=1)
        os.replace(BOOK + '.tmp', BOOK)
        return dict(id=sid, bpm=self.book[sid])

    def find(self):
        names = music('playlists').split('\n')
        if self.name:
            return self.name if self.name in names else None
        return next((n for n in FAVORITES if n in names), None)

    def list(self):
        name = self.find()
        if not name:
            raise RuntimeError('找不到歌單')
        rows = [r.split('\x1f') for r in music('list', name).split('\n') if r]
        # 下架的歌播不出來，先拿掉
        self.songs = [dict(id=r[0], name=r[1], artist=r[2], duration=num(r[3]), bpm=self.book.get(r[0], 0)) for r in rows
                      if len(r) == 5 and r[4] not in ('no longer available', 'removed', 'error', 'not uploaded')]
        self.playlist = name
        return dict(playlist=name, songs=self.songs)

    def now(self):
        r = music('now').split('\x1f')
        if len(r) < 6:
            return dict(state=r[0], id='')
        return dict(state=r[0], id=r[1], name=r[2], artist=r[3], duration=num(r[4]), position=num(r[5]))

    def faded(self, *args):
        """淡出淡入途中不管出什麼事，音量都要還原"""
        v = music('volume')
        try:
            music(*[v if a is None else a for a in args])
        finally:
            music('volume', v)

    def play(self, sid, fade):
        if not self.songs:
            self.list()
        if sid not in {s['id'] for s in self.songs}:
            raise ValueError('歌單裡沒有這首')
        self.faded('play', self.playlist, sid, None, int(max(0.0, min(5.0, fade)) * 1000))
        return self.now()

    def pause(self):
        self.faded('pause', None)
        return self.now()


class Handler(BaseHTTPRequestHandler):
    dj = None

    def allowed(self):
        host = (self.headers.get('Host') or '').split(':')[0]
        return self.headers.get('Origin') in ORIGINS and host in ('127.0.0.1', 'localhost')

    def reply(self, code, data=None):
        body = b'' if data is None else json.dumps(data, ensure_ascii=False).encode()
        self.send_response(code)
        if self.allowed():
            self.send_header('Access-Control-Allow-Origin', self.headers['Origin'])
            self.send_header('Access-Control-Allow-Headers', 'content-type')
            self.send_header('Access-Control-Allow-Methods', 'GET, POST')
            self.send_header('Access-Control-Allow-Private-Network', 'true')
        self.send_header('Vary', 'Origin')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def run(self, work, gate=lock):
        if not self.allowed():
            return self.reply(403, dict(error='只接受 Dopa Man 網頁'))
        try:
            with gate:
                data = work()
        except ValueError as e:
            return self.reply(400, dict(error=str(e)))
        except Exception as e:
            print('找不到歌詞：' if gate is lyric_lock else '音樂 App 沒有照做：', e, flush=True)
            denied = '-1743' in str(e)
            return self.reply(500, dict(error='denied' if denied else str(e)[:200]))
        self.reply(200, data)

    def do_OPTIONS(self):
        self.reply(204 if self.allowed() else 403)

    def do_GET(self):
        work = {'/list': self.dj.list, '/now': self.dj.now}.get(self.path)
        self.run(work) if work else self.reply(404)

    def do_POST(self):
        size = int(self.headers.get('Content-Length') or 0)
        if size > 1000:
            return self.reply(413)
        raw = self.rfile.read(size)

        def body():
            b = json.loads(raw or b'{}')
            sid = b.get('id') if isinstance(b, dict) else None
            if not isinstance(sid, str) or not re.fullmatch(r'[0-9A-F]{16}', sid):
                raise ValueError('歌曲代號不對')
            return b, sid

        def learn():
            b, sid = body()
            if type(b.get('bpm')) not in (int, float):
                raise ValueError('BPM 不合理')
            return self.dj.learn(sid, b['bpm'])

        def lyrics():
            b, sid = body()
            shift = b.get('shift')
            if shift is not None and (type(shift) not in (int, float) or not abs(shift) < 1000):
                raise ValueError('時間不合理')
            return self.dj.lyrics(sid, shift)

        def play():
            b, sid = body()
            s = self.dj.play(sid, float(b.get('fade', 2)))
            print('▶', s.get('name', ''), flush=True)
            return s

        if self.path == '/lyrics':
            return self.run(lyrics, lyric_lock)
        work = {'/play': play, '/bpm': learn, '/pause': self.dj.pause}.get(self.path)
        self.run(work) if work else self.reply(404)

    def log_message(self, *a):
        pass


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('--playlist', help='歌單名稱，預設「喜好歌曲」')
    ap.add_argument('--open', action='store_true', help='順便打開遊戲')
    ap.add_argument('--port', type=int, default=PORT)
    ap.add_argument('--dev', action='append', default=[], help='開發用：多允許一個來源網址')
    a = ap.parse_args()
    ORIGINS.update(a.dev)
    Handler.dj = DJ(a.playlist)

    def launch():
        if a.open and subprocess.run(['open', '-a', 'Google Chrome', GAME], capture_output=True).returncode:
            subprocess.run(['open', GAME])

    try:
        server = ThreadingHTTPServer(('127.0.0.1', a.port), Handler)
    except OSError:
        print('Dopa DJ 已經開著了，直接玩就好。')
        launch()
        sys.exit(0)
    try:
        s = Handler.dj.list()
        print(f"🎛️ Dopa DJ 開好了：「{s['playlist']}」{len(s['songs'])} 首。")
    except Exception as e:
        print('讀不到「音樂」App 的歌單：', e)
        print('如果跳出「想要控制音樂」，請按「好」；按錯可到 系統設定 → 隱私權與安全性 → 自動化 打開。')
    print('玩的時候這個視窗不要關。要結束就按 Control + C 或直接關掉。', flush=True)
    launch()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print('\n收工。')
