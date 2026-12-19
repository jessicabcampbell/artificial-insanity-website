#!/usr/bin/env python3
"""
Artificial Insanity Podcast - Automatic Transcript Generator

Pulls each episode's captions straight from YouTube through the official
YouTube Data API, signed in as the channel owner, and writes one transcript
page per episode into the folder Netlify publishes.

Needs three GitHub secrets (from the "ARTINS YouTube Captions" Google app):
  YT_CLIENT_ID, YT_CLIENT_SECRET, YT_REFRESH_TOKEN
"""

import os
import re
from datetime import datetime
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

# Configuration
CHANNEL_ID = 'UC1g-EKfoM_OblzPGBF0N6bQ'
# The folder Netlify publishes (served at artificialinsanitypod.com/transcriptions/)
TRANSCRIPTIONS_DIR = os.environ.get(
    'TRANSCRIPTIONS_DIR', 'artificial-insanity-website-with-automation/transcriptions')
# Skip Shorts: only videos longer than this many seconds get a transcript page
MIN_SECONDS = int(os.environ.get('MIN_SECONDS', '180'))
# Each caption download costs ~250 of YouTube's 10,000 daily API units.
# Cap downloads per run so one run never uses up the day's quota;
# older episodes get backfilled over the next few daily runs.
MAX_DOWNLOADS_PER_RUN = int(os.environ.get('MAX_DOWNLOADS_PER_RUN', '30'))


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
    """All public uploads on the channel, newest first, with durations"""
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
            if not v or v['status'].get('privacyStatus') != 'public':
                continue  # skip private / unlisted / scheduled
            thumbs = sn.get('thumbnails', {})
            videos.append({
                'video_id': vid,
                'title': sn['title'],
                'description': sn['description'],
                'published_at': sn['publishedAt'],
                'thumbnail': (thumbs.get('high') or thumbs.get('default') or {}).get('url', ''),
                'seconds': parse_duration(v['contentDetails'].get('duration')),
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


def get_transcript(youtube, video_id):
    """Download the video's English captions as the channel owner.
    Prefers an uploaded caption track over YouTube's automatic one."""
    try:
        tracks = youtube.captions().list(part='snippet', videoId=video_id).execute()['items']
    except HttpError as e:
        print(f"  ✗ Could not list captions: {e}")
        return None
    english = [t for t in tracks if t['snippet'].get('language', '').startswith('en')] or tracks
    if not english:
        print("  ⚠ No caption track yet")
        return None
    english.sort(key=lambda t: t['snippet'].get('trackKind') == 'asr')  # uploaded first
    track = english[0]
    try:
        raw = youtube.captions().download(id=track['id'], tfmt='srt').execute()
    except HttpError as e:
        print(f"  ✗ Could not download captions: {e}")
        return None
    text = raw.decode('utf-8', 'replace') if isinstance(raw, bytes) else raw
    transcript = parse_srt(text)
    print(f"  ✓ {len(transcript)} lines ({track['snippet'].get('trackKind')} track)")
    return transcript or None


def has_transcript(path):
    """True if a page already exists with real transcript text in it"""
    if not os.path.exists(path):
        return False
    with open(path, encoding='utf-8') as f:
        return 'class="transcript-line"' in f.read()

def format_timestamp(seconds):
    """Convert seconds to MM:SS format"""
    mins = int(seconds // 60)
    secs = int(seconds % 60)
    return f"{mins:02d}:{secs:02d}"

def generate_episode_page(video, transcript):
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
            timestamp = format_timestamp(entry['start'])
            text = entry['text'].replace('<', '&lt;').replace('>', '&gt;')
            transcript_html += f'<p class="transcript-line"><span class="timestamp">[{timestamp}]</span> {text}</p>\n'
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

    videos = [v for v in get_channel_videos(youtube) if v['seconds'] > MIN_SECONDS]
    print(f"✓ Found {len(videos)} public episodes longer than {MIN_SECONDS}s")

    downloaded = kept = waiting = 0
    for i, video in enumerate(videos, 1):
        filename = f"episode-{video['video_id']}.html"
        filepath = os.path.join(TRANSCRIPTIONS_DIR, filename)

        if has_transcript(filepath):
            kept += 1
            continue  # already done, no API quota spent

        if downloaded >= MAX_DOWNLOADS_PER_RUN:
            waiting += 1
            if not os.path.exists(filepath):
                with open(filepath, 'w', encoding='utf-8') as f:
                    f.write(generate_episode_page(video, None))
            continue

        print(f"\n📝 {i}/{len(videos)}: {video['title'][:60]}")
        transcript = get_transcript(youtube, video['video_id'])
        downloaded += 1
        if not transcript and os.path.exists(filepath):
            continue  # leave the existing page alone
        with open(filepath, 'w', encoding='utf-8') as f:
            f.write(generate_episode_page(video, transcript))

    with open(os.path.join(TRANSCRIPTIONS_DIR, 'index.html'), 'w', encoding='utf-8') as f:
        f.write(generate_index_page(videos))

    print(f"\n🎉 Done. {kept} already had transcripts, {downloaded} fetched this run, "
          f"{waiting} queued for the next run.")


if __name__ == "__main__":
    main()
