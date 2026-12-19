#!/usr/bin/env python3
"""
Artificial Insanity Podcast - Automatic Transcript Generator

Pulls each episode's captions straight from YouTube through the official
YouTube Data API, signed in as the channel owner, and writes one transcript
page per episode into the folder Netlify publishes.

Needs three GitHub secrets (from the "ARTINS YouTube Captions" Google app):
  YT_CLIENT_ID, YT_CLIENT_SECRET, YT_REFRESH_TOKEN
"""

import difflib
import hashlib
import io
import json
import os
import re
from datetime import datetime
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaIoBaseUpload

# Configuration
CHANNEL_ID = 'UC1g-EKfoM_OblzPGBF0N6bQ'
# The folder Netlify publishes (served at artificialinsanitypod.com/transcriptions/)
TRANSCRIPTIONS_DIR = os.environ.get(
    'TRANSCRIPTIONS_DIR', 'artificial-insanity-website-with-automation/transcriptions')
# Skip Shorts: only videos longer than this many seconds get a transcript page
MIN_SECONDS = int(os.environ.get('MIN_SECONDS', '180'))
# Each caption download costs ~250 of YouTube's 10,000 daily API units, shared with
# the ARTINS local YouTube tools (a caption upload there costs 400).
# Cap downloads per run so one run never uses up the day's quota;
# anything left over waits for the next weekly run.
MAX_DOWNLOADS_PER_RUN = int(os.environ.get('MAX_DOWNLOADS_PER_RUN', '40'))


def youtube_client():
    creds = Credentials(
        token=None,
        refresh_token=os.environ['YT_REFRESH_TOKEN'],
        client_id=os.environ['YT_CLIENT_ID'],
        client_secret=os.environ['YT_CLIENT_SECRET'],
        token_uri='https://oauth2.googleapis.com/token',
        scopes=['https://www.googleapis.com/auth/youtube.force-ssl'],
    )
    return build('youtube', 'v3', credentials=creds, cache_discovery=False)


def parse_duration(iso):
    """ISO 8601 duration (PT1H2M3S) -> seconds"""
    m = re.match(r'P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?', iso or '')
    if not m:
        return 0
    d, h, mi, s = (int(x or 0) for x in m.groups())
    return d * 86400 + h * 3600 + mi * 60 + s


def get_channel_videos(youtube):
    """All uploads on the channel (public, scheduled and private), newest first, with durations"""
    channel = youtube.channels().list(part='contentDetails', id=CHANNEL_ID).execute()
    uploads = channel['items'][0]['contentDetails']['relatedPlaylists']['uploads']

    videos, token = [], None
    while True:
        page = youtube.playlistItems().list(
            part='snippet', playlistId=uploads, maxResults=50, pageToken=token).execute()
        ids = [it['snippet']['resourceId']['videoId'] for it in page['items']]
        details = youtube.videos().list(
            part='contentDetails,status', id=','.join(ids)).execute()
        info = {v['id']: v for v in details['items']}

        for it in page['items']:
            sn = it['snippet']
            vid = sn['resourceId']['videoId']
            v = info.get(vid)
            if not v:
                continue
            thumbs = sn.get('thumbnails', {})
            videos.append({
                'video_id': vid,
                'title': sn['title'],
                'description': sn['description'],
                'published_at': sn['publishedAt'],
                'thumbnail': (thumbs.get('high') or thumbs.get('default') or {}).get('url', ''),
                'seconds': parse_duration(v['contentDetails'].get('duration')),
                'public': v['status'].get('privacyStatus') == 'public',
            })
        token = page.get('nextPageToken')
        if not token:
            break
    return videos


def srt_time(t):
    h, m, rest = t.split(':')
    s, ms = rest.replace('.', ',').split(',')
    return int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000


def parse_srt(text):
    """SRT -> [{'start': seconds, 'text': str}]"""
    lines = []
    for block in re.split(r'\n\s*\n', text.replace('\r', '').strip()):
        rows = block.split('\n')
        for i, row in enumerate(rows):
            if '-->' in row:
                start = srt_time(row.split('-->')[0].strip())
                words = ' '.join(r.strip() for r in rows[i + 1:] if r.strip())
                if words:
                    lines.append({'start': start, 'text': words})
                break
    return lines


class QuotaExceeded(Exception):
    pass


def check_quota(e):
    if 'quotaExceeded' in str(e):
        raise QuotaExceeded() from e


def get_transcript(youtube, video_id, prefer_asr=False):
    """Download the video's English captions as the channel owner.
    Prefers an uploaded caption track over YouTube's automatic one."""
    try:
        tracks = youtube.captions().list(part='snippet', videoId=video_id).execute()['items']
    except HttpError as e:
        check_quota(e)
        print(f"  ✗ Could not list captions: {e}")
        return None
    english = [t for t in tracks if t['snippet'].get('language', '').startswith('en')] or tracks
    if not english:
        print("  ⚠ No caption track yet")
        return None
    english.sort(key=lambda t: (t['snippet'].get('trackKind') == 'asr') != prefer_asr)  # uploaded first unless asked
    track = english[0]
    try:
        raw = youtube.captions().download(id=track['id'], tfmt='srt').execute()
    except HttpError as e:
        check_quota(e)
        print(f"  ✗ Could not download captions: {e}")
        return None
    text = raw.decode('utf-8', 'replace') if isinstance(raw, bytes) else raw
    transcript = parse_srt(text)
    print(f"  ✓ {len(transcript)} lines ({track['snippet'].get('trackKind')} track)")
    return transcript or None


# Name and term fixes (corrections.json), applied to every page and caption file.
def _load_corrections():
    try:
        with open(os.environ.get('CORRECTIONS', 'corrections.json'), encoding='utf-8') as f:
            return [(re.compile(r['find']), r['write']) for r in json.load(f)['rules']]
    except FileNotFoundError:
        return []


CORRECTIONS = _load_corrections()


def correct(text):
    for rx, write in CORRECTIONS:
        text = rx.sub(write, text)
    return text


def correct_existing_pages():
    """Apply corrections.json to pages already on the site (no API calls), so a new
    rule fixes every page on the next run."""
    changed = 0
    for name in os.listdir(TRANSCRIPTIONS_DIR):
        if not (name.startswith('episode-') and name.endswith('.html')):
            continue
        path = os.path.join(TRANSCRIPTIONS_DIR, name)
        with open(path, encoding='utf-8') as f:
            page = f.read()

        def fix(m):
            parts = re.split(r'(<[^>]+>)', m.group(0))
            return ''.join(p if p.startswith('<') else correct(p) for p in parts)

        new = re.sub(r'<p class="transcript-line">.*?</p>', fix, page)
        if new != page:
            with open(path, 'w', encoding='utf-8') as f:
                f.write(new)
            changed += 1
    return changed


def esc(text):
    return text.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')


# Final transcripts from the weekly episode flow (speaker names, corrected wording),
# saved as transcripts/<video id>.txt. The published video is often trimmed after
# that file is written, so its words are matched against the video's own captions:
# timing and what was kept come from the published video, names and spelling
# from the final transcript.
FINAL_DIR = os.environ.get('FINAL_DIR', 'transcripts')
FINAL_LINE = re.compile(r'^(?:(\d+):)?(\d{1,2}):(\d{2})\s+([^:]{1,40}):\s*(.*)$')
MIN_MATCH = 0.6  # share of the video's caption words found in the transcript; below this it is another cut or episode
RAW_DIR = os.path.join(FINAL_DIR, 'raw')  # rough Riverside recording transcripts, used only until matched


def norm(word):
    return re.sub(r"[^a-z0-9'*]", '', word.lower().replace('\u2019', "'"))


def final_tokens(path):
    """[(normalized, original word, speaker, section)] from transcript_final.txt"""
    toks, section = [], ''
    with open(path, encoding='utf-8-sig') as f:
        for raw in f:
            line = raw.strip()
            sec = re.match(r'^==\s*(.+?)\s*==$', line)
            if sec:
                section = sec.group(1).title()
                continue
            m = FINAL_LINE.match(line)
            if not m:
                continue
            speaker, text = m.group(4).strip(), m.group(5)
            for w in text.split():
                n = norm(w)
                if n:
                    toks.append((n, w, speaker, section))
    return toks


def caption_words(entries):
    """Caption lines -> [(normalized word, seconds)], spreading each line's words over its span"""
    out = []
    for i, e in enumerate(entries):
        end = entries[i + 1]['start'] if i + 1 < len(entries) else e['start'] + 3
        text = re.sub(r'\[[^\]]*\]', ' ', e['text'])
        ws = [n for n in (norm(w) for w in text.split()) if n]
        for j, w in enumerate(ws):
            out.append((w, e['start'] + (end - e['start']) * j / len(ws)))
    return out


def merge_final(final_path, captions, max_insert=4):
    """Return (entries, match ratio). Entries carry speaker names and section headings."""
    A = caption_words(captions)
    T = final_tokens(final_path)
    if not A or not T:
        return None, 0.0, []
    sm = difflib.SequenceMatcher(None, [w for w, _ in A], [t[0] for t in T], autojunk=False)
    words = []  # (seconds, word, speaker, section)
    last = lambda: words[-1] if words else (0, '', T[0][2], T[0][3])
    for op, a1, a2, b1, b2 in sm.get_opcodes():
        if op == 'equal':
            for k in range(a2 - a1):
                t = T[b1 + k]
                words.append((A[a1 + k][1], t[1], t[2], t[3]))
        elif op == 'replace' and (b2 - b1) <= max(max_insert, (a2 - a1) * 2):
            n = b2 - b1  # a correction: keep the final transcript's spelling
            for k in range(n):
                t = T[b1 + k]
                words.append((A[a1][1] + (A[a2 - 1][1] - A[a1][1]) * k / n, t[1], t[2], t[3]))
        elif op in ('replace', 'delete') and (a2 - a1) > 2:
            _, _, spk, sec = last()  # said in the video but not in the final transcript
            for k in range(a2 - a1):
                words.append((A[a1 + k][1], A[a1 + k][0], spk, sec))
        elif op == 'insert' and (b2 - b1) <= max_insert and words:
            for k in range(b1, b2):  # a few words the captions missed
                t = T[k]
                words.append((words[-1][0], t[1], t[2], t[3]))
        # longer inserts are parts cut from the published video: dropped
    entries, cur, section = [], None, None
    for sec_t, w, spk, sec in words:
        if sec != section:
            section, cur = sec, None
            if sec and sec.upper() != 'BODY':
                entries.append({'section': sec})
        if (cur is None or spk != cur['speaker'] or len(cur['w']) >= 60 or
                (len(cur['w']) >= 25 and re.search(r'[.?!]["\u201d)]?$', cur['w'][-1]))):
            cur = {'start': sec_t, 'speaker': spk, 'w': []}
            entries.append(cur)
        cur['w'].append(w)
    entries = [e if 'section' in e else {'start': e['start'], 'speaker': e['speaker'], 'text': ' '.join(e['w'])}
               for e in entries]
    covered = sum(size for _, _, size in sm.get_matching_blocks()) / len(A)
    return entries, covered, words


CAPTION_NAME = 'English (corrected)'
CAPTION_STATE = os.path.join(FINAL_DIR, 'captions_uploaded.json')


def srt_stamp(t):
    ms = int(round(t * 1000))
    return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"


def build_srt(words, max_chars=74, max_secs=6.0):
    """Merged words -> SRT. A new speaker starts a new caption with '- '."""
    cues, cur, prev_spk = [], None, None
    for t, w, spk, _ in words:
        if (cur is None or spk != cur['spk'] or t - cur['start'] > max_secs
                or len(cur['text']) + len(w) + 1 > max_chars):
            cur = {'start': t, 'spk': spk, 'text': ''}
            if spk != prev_spk and prev_spk is not None:
                cur['text'] = '- '
            prev_spk = spk
            cues.append(cur)
        cur['text'] += (' ' if cur['text'] and not cur['text'].endswith('- ') else '') + w
    out = []
    for i, c in enumerate(cues):
        end = cues[i + 1]['start'] if i + 1 < len(cues) else c['start'] + 3
        end = max(min(end, c['start'] + max_secs), c['start'] + 0.5)
        text = correct(c['text'])
        if len(text) > 42:  # two lines, split at the space nearest the middle
            mid = len(text) // 2
            cut = min((i for i, ch in enumerate(text) if ch == ' '), key=lambda i: abs(i - mid), default=-1)
            if cut > 0:
                text = text[:cut] + '\n' + text[cut + 1:]
        out.append(f"{i + 1}\n{srt_stamp(c['start'])} --> {srt_stamp(end)}\n{text}\n")
    return '\n'.join(out)


def load_caption_state():
    try:
        with open(CAPTION_STATE, encoding='utf-8') as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return {}


def upload_captions(youtube, video_id, srt_text):
    """Add or replace our corrected English track. Never touches other tracks."""
    tracks = youtube.captions().list(part='snippet', videoId=video_id).execute()['items']
    ours = [t for t in tracks if t['snippet'].get('name') == CAPTION_NAME]
    media = MediaIoBaseUpload(io.BytesIO(srt_text.encode('utf-8')), mimetype='application/octet-stream',
                              resumable=False)
    if ours:
        youtube.captions().update(part='snippet', body={'id': ours[0]['id'], 'snippet': {'isDraft': False}},
                                  media_body=media).execute()
    else:
        youtube.captions().insert(part='snippet', body={'snippet': {
            'videoId': video_id, 'language': 'en', 'name': CAPTION_NAME, 'isDraft': False}},
            media_body=media).execute()


def file_hash(path):
    with open(path, 'rb') as f:
        return hashlib.sha1(f.read()).hexdigest()[:12]


def page_final_hash(path):
    if not os.path.exists(path):
        return None
    with open(path, encoding='utf-8') as f:
        m = re.search(r'<meta name="final-transcript" content="([0-9a-f]+)">', f.read())
    return m.group(1) if m else None


def has_transcript(path):
    """True if a page already exists with real transcript text in it"""
    if not os.path.exists(path):
        return False
    with open(path, encoding='utf-8') as f:
        page = f.read()
    return 'class="transcript-line"' in page and '<meta name="placeholder"' not in page

def format_timestamp(seconds):
    """Convert seconds to MM:SS format"""
    total = int(seconds)
    h, m, sec = total // 3600, (total % 3600) // 60, total % 60
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m:02d}:{sec:02d}"

def generate_episode_page(video, transcript, final_hash=None, placeholder=False):
    """Generate HTML page for individual episode"""
    
    # Format published date
    pub_date = datetime.fromisoformat(video['published_at'].replace('Z', '+00:00'))
    formatted_date = pub_date.strftime('%B %d, %Y')
    
    # Escape special characters in title and description
    title_escaped = video['title'].replace('"', '&quot;').replace("'", '&#39;')
    desc_escaped = video['description'].replace('"', '&quot;').replace("'", '&#39;')
    
    # Generate transcript HTML with timestamps
    transcript_html = ""
    if transcript:
        for entry in transcript:
            if entry.get('section'):
                transcript_html += f'<h3 class="section">{esc(entry["section"])}</h3>\n'
                continue
            timestamp = format_timestamp(entry['start'])
            link = f"https://www.youtube.com/watch?v={video['video_id']}&t={int(entry['start'])}s"
            text = esc(correct(entry['text']))
            speaker = f'<span class="speaker">{esc(entry["speaker"])}:</span> ' if entry.get('speaker') else ''
            stamp = (f'<span class="timestamp">[{timestamp}]</span>' if placeholder
                     else f'<a class="timestamp" href="{link}">[{timestamp}]</a>')
            transcript_html += f'<p class="transcript-line">{stamp} {speaker}{text}</p>\n'
        if placeholder:
            transcript_html = ('<p class="no-transcript">Rough placeholder: this is the transcript of the raw '
                               'recording this episode came from, so it may include parts that were cut, and the '
                               'times are the recording\'s, not the video\'s. It will be replaced by a transcript '
                               'matched to the published video.</p>\n' + transcript_html)
    else:
        transcript_html = '''<p class="no-transcript">Transcript not yet available for this episode. 
        <br><br>This could be because:
        <br>• Captions haven't been generated yet (usually takes 24-48 hours after upload)
        <br>• Captions are disabled for this video
        <br>• The video is too new
        <br><br>Check back later or <a href="https://www.youtube.com/watch?v={}">watch on YouTube</a> to see if captions are available.</p>'''.format(video['video_id'])
    
    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{title_escaped} - Transcript | Artificial Insanity Podcast</title>
    {f'<meta name="final-transcript" content="{final_hash}">' if final_hash else ''}
    {'<meta name="placeholder" content="raw-recording">' if placeholder else ''}
    <meta name="description" content="Full transcript of {title_escaped} from Artificial Insanity podcast">
    
    <style>
        * {{
            margin: 0;
            padding: 0;
            box-sizing: border-box;
        }}
        
        body {{
            font-family: 'MS Sans Serif', Arial, sans-serif;
            background: #000000;
            color: #00ff00;
            padding: 2rem;
            line-height: 1.6;
        }}
        
        .container {{
            max-width: 900px;
            margin: 0 auto;
            background: #1a1a1a;
            padding: 2rem;
            border: 2px solid #00ff00;
        }}
        
        .back-link {{
            color: #00ff00;
            text-decoration: none;
            font-size: 14px;
            display: inline-block;
            margin-bottom: 1rem;
        }}
        
        .back-link:hover {{
            text-decoration: underline;
        }}
        
        h1 {{
            color: #00ff00;
            margin-bottom: 1rem;
            font-size: 2rem;
            border-bottom: 2px solid #00ff00;
            padding-bottom: 0.5rem;
        }}
        
        .meta {{
            color: #808080;
            margin-bottom: 2rem;
            font-size: 14px;
        }}
        
        .description {{
            background: #0a0a0a;
            padding: 1rem;
            margin-bottom: 2rem;
            border-left: 4px solid #00ff00;
            color: #c0c0c0;
            white-space: pre-wrap;
        }}
        
        .watch-link {{
            display: inline-block;
            background: #00ff00;
            color: #000000;
            padding: 0.5rem 1rem;
            text-decoration: none;
            font-weight: bold;
            margin-bottom: 2rem;
        }}
        
        .watch-link:hover {{
            background: #00cc00;
        }}
        
        h2 {{
            color: #00ff00;
            margin: 2rem 0 1rem;
            font-size: 1.5rem;
        }}
        
        .transcript-line {{
            margin-bottom: 0.5rem;
            color: #c0c0c0;
        }}
        
        .timestamp {{
            color: #00ff00;
            font-family: 'Courier New', monospace;
            margin-right: 0.5rem;
        }}
        
        a.timestamp {{
            text-decoration: none;
        }}

        .speaker {{
            color: #ffffff;
            font-weight: bold;
        }}

        .section {{
            color: #808080;
            font-size: 0.9rem;
            letter-spacing: 0.1em;
            margin: 1.5rem 0 0.75rem;
        }}

        .no-transcript {{
            color: #808080;
            font-style: italic;
            line-height: 1.8;
        }}
        
        .no-transcript a {{
            color: #00ff00;
            text-decoration: underline;
        }}
    </style>
</head>
<body>
    <div class="container">
        <a href="index.html" class="back-link">← Back to All Transcripts</a>
        
        <h1>{video['title']}</h1>
        
        <div class="meta">
            Published: {formatted_date}
        </div>
        
        <div class="description">{video['description']}</div>
        
        <a href="https://www.youtube.com/watch?v={video['video_id']}" target="_blank" class="watch-link">
            ▶ WATCH ON YOUTUBE
        </a>
        
        <h2>Full Transcript</h2>
        
        <div class="transcript">
            {transcript_html}
        </div>
    </div>
</body>
</html>"""
    
    return html

def generate_index_page(videos):
    """Generate main index page listing all episodes"""
    
    episodes_html = ""
    for video in videos:
        pub_date = datetime.fromisoformat(video['published_at'].replace('Z', '+00:00'))
        formatted_date = pub_date.strftime('%B %d, %Y')
        safe_filename = f"episode-{video['video_id']}.html"
        
        title_escaped = video['title'].replace('"', '&quot;').replace("'", '&#39;')
        desc_snippet = video['description'][:200].replace('<', '&lt;').replace('>', '&gt;')
        
        episodes_html += f"""
        <div class="episode-card">
            <img src="{video['thumbnail']}" alt="{title_escaped}">
            <div class="episode-info">
                <h2><a href="{safe_filename}">{video['title']}</a></h2>
                <p class="date">{formatted_date}</p>
                <p class="description">{desc_snippet}...</p>
                <a href="{safe_filename}" class="read-transcript">Read Transcript →</a>
            </div>
        </div>
        """
    
    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Podcast Transcripts | Artificial Insanity</title>
    <meta name="description" content="Full transcripts of all Artificial Insanity podcast episodes">
    
    <style>
        * {{
            margin: 0;
            padding: 0;
            box-sizing: border-box;
        }}
        
        body {{
            font-family: 'MS Sans Serif', Arial, sans-serif;
            background: #000000;
            color: #00ff00;
            padding: 2rem;
        }}
        
        .container {{
            max-width: 1200px;
            margin: 0 auto;
        }}
        
        header {{
            text-align: center;
            margin-bottom: 3rem;
            border-bottom: 2px solid #00ff00;
            padding-bottom: 2rem;
        }}
        
        h1 {{
            font-size: 3rem;
            color: #00ff00;
            margin-bottom: 1rem;
        }}
        
        .subtitle {{
            color: #808080;
            font-size: 1.2rem;
        }}
        
        .home-link {{
            display: inline-block;
            background: #00ff00;
            color: #000000;
            padding: 0.5rem 1rem;
            text-decoration: none;
            font-weight: bold;
            margin-top: 1rem;
        }}
        
        .home-link:hover {{
            background: #00cc00;
        }}
        
        .episodes {{
            display: grid;
            gap: 2rem;
        }}
        
        .episode-card {{
            background: #1a1a1a;
            border: 2px solid #00ff00;
            padding: 1.5rem;
            display: grid;
            grid-template-columns: 300px 1fr;
            gap: 1.5rem;
        }}
        
        .episode-card img {{
            width: 100%;
            height: auto;
            border: 1px solid #00ff00;
        }}
        
        .episode-info h2 {{
            margin-bottom: 0.5rem;
        }}
        
        .episode-info h2 a {{
            color: #00ff00;
            text-decoration: none;
        }}
        
        .episode-info h2 a:hover {{
            text-decoration: underline;
        }}
        
        .date {{
            color: #808080;
            font-size: 0.9rem;
            margin-bottom: 1rem;
        }}
        
        .description {{
            color: #c0c0c0;
            margin-bottom: 1rem;
            line-height: 1.6;
        }}
        
        .read-transcript {{
            color: #00ff00;
            text-decoration: none;
            font-weight: bold;
        }}
        
        .read-transcript:hover {{
            text-decoration: underline;
        }}
        
        @media (max-width: 768px) {{
            .episode-card {{
                grid-template-columns: 1fr;
            }}
        }}
    </style>
</head>
<body>
    <div class="container">
        <header>
            <h1>PODCAST TRANSCRIPTS</h1>
            <p class="subtitle">Full searchable transcripts of every Artificial Insanity episode</p>
            <a href="../index.html" class="home-link">← BACK TO HOME</a>
        </header>
        
        <div class="episodes">
            {episodes_html}
        </div>
    </div>
</body>
</html>"""
    
    return html


def main():
    print("🎙️  Fetching Artificial Insanity episodes from YouTube...")
    os.makedirs(TRANSCRIPTIONS_DIR, exist_ok=True)
    youtube = youtube_client()

    try:
        uploads = [v for v in get_channel_videos(youtube) if v['seconds'] > MIN_SECONDS]
    except HttpError as e:
        if 'quotaExceeded' in str(e):
            print("⚠ YouTube's daily API allowance is used up; nothing to do until the next run")
            return
        raise
    videos = [v for v in uploads if v['public']]
    print(f"✓ Found {len(videos)} public episodes longer than {MIN_SECONDS}s")

    caption_state = load_caption_state()
    downloaded = kept = waiting = finals = 0
    quota_hit = False
    for i, video in enumerate(uploads, 1):
        vid = video['video_id']
        filename = f"episode-{vid}.html"
        filepath = os.path.join(TRANSCRIPTIONS_DIR, filename)

        final_path = os.path.join(FINAL_DIR, f"{vid}.txt")
        if os.path.exists(final_path):
            h = file_hash(final_path)
            need_page = video['public'] and page_final_hash(filepath) != h
            need_captions = caption_state.get(vid) != h
            if not (need_page or need_captions):
                finals += 1
                continue  # page and YouTube captions already built from this exact file
            if not quota_hit and downloaded < MAX_DOWNLOADS_PER_RUN:
                print(f"\n🗣️  {video['title'][:60]}: merging the final transcript")
                try:
                    captions = get_transcript(youtube, vid, prefer_asr=True)
                    downloaded += 1
                    merged, ratio, words = merge_final(final_path, captions) if captions else (None, 0, [])
                    if merged and ratio >= MIN_MATCH:
                        print(f"  ✓ matched {ratio:.0%} of the uploaded video")
                        if need_page:
                            with open(filepath, 'w', encoding='utf-8') as f:
                                f.write(generate_episode_page(video, merged, final_hash=h))
                            print("  ✓ website page")
                        if need_captions:
                            upload_captions(youtube, vid, build_srt(words))
                            caption_state[vid] = h
                            print("  ✓ corrected captions on YouTube")
                        finals += 1
                        continue
                except QuotaExceeded:
                    print("  ⚠ YouTube's daily API allowance is used up; the rest waits for the next run")
                    quota_hit = True
                    continue
                except HttpError as e:
                    if 'quotaExceeded' in str(e):
                        print("  ⚠ YouTube's daily API allowance is used up; the rest waits for the next run")
                        quota_hit = True
                    else:
                        print(f"  ✗ caption upload failed: {e}")
                    continue
                if not captions:
                    print("  ⚠ YouTube has no automatic captions for it yet; trying again next run")
                    continue
                print(f"  ⚠ only {ratio:.0%} matched: this final transcript may be for another cut; "
                      "nothing uploaded, keeping the caption version")

        if not video['public']:
            continue  # pages only for public videos

        if has_transcript(filepath):
            kept += 1
            continue  # already done, no API quota spent

        if quota_hit or downloaded >= MAX_DOWNLOADS_PER_RUN:
            waiting += 1
            if not os.path.exists(filepath):
                with open(filepath, 'w', encoding='utf-8') as f:
                    f.write(generate_episode_page(video, None))
            continue

        print(f"\n📝 {i}/{len(videos)}: {video['title'][:60]}")
        try:
            transcript = get_transcript(youtube, video['video_id'])
        except QuotaExceeded:
            print("  ⚠ YouTube's daily API allowance is used up; the rest waits for the next run")
            quota_hit = True
            continue
        downloaded += 1
        raw_path = os.path.join(RAW_DIR, f"{vid}.txt")
        if transcript and os.path.exists(raw_path):
            merged, covered, _ = merge_final(raw_path, transcript)
            if merged and covered >= MIN_MATCH:
                print(f"  ✓ recording transcript matched {covered:.0%} of the video: speaker names kept")
                transcript = merged
            else:
                print(f"  ⚠ recording transcript matched only {covered:.0%}: using the captions alone")
        if not transcript and os.path.exists(filepath):
            continue  # leave the existing page alone
        with open(filepath, 'w', encoding='utf-8') as f:
            f.write(generate_episode_page(video, transcript))

    fixed = correct_existing_pages()
    if fixed:
        print(f"✏️  Name fixes applied to {fixed} existing pages")

    with open(CAPTION_STATE, 'w', encoding='utf-8') as f:
        json.dump(caption_state, f, indent=1, sort_keys=True)

    with open(os.path.join(TRANSCRIPTIONS_DIR, 'index.html'), 'w', encoding='utf-8') as f:
        f.write(generate_index_page(videos))

    print(f"\n🎉 Done. {finals} from final transcripts, {kept} already had captions, {downloaded} fetched this run, "
          f"{waiting} queued for the next run.")


if __name__ == "__main__":
    main()
