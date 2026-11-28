# -*- coding: utf-8 -*-
"""
젊은 오빠 생활백서 100 — 블로그 대표 이미지 자동 교체 (픽사베이 직접 연결 → fal.ai)

흐름
  1) export : 게시된 글 + 예약된 글을 posts.csv 로 내보냄 (이미지 상태 표시)
  2) (Claude Code) posts.csv 의 prompt 칸을 채움  ← 구독 안에서 처리, API 과금 없음
  3) run    : prompt 가 있는 글마다 fal 로 이미지 생성 → GitHub Pages 저장소에 올림
              → 글 본문의 픽사베이 이미지를 새 주소로 바꾸거나 맨 위에 넣음
  4) restore: 백업해 둔 원래 본문으로 되돌림

왜 GitHub Pages 인가
  Blogger API 에는 이미지 업로드 기능이 없고, fal 이 주는 이미지 주소는 오래 간다는
  보장이 없음. 그래서 이미지를 건님 GitHub Pages(gun-park57.github.io)에 올려
  영구 주소를 만든 뒤 그 주소를 본문에 넣는다.

기본은 '미리보기(dry-run)'. --apply 를 붙여야 실제로 글이 바뀐다.

필요한 것 (D:\\yt_seo 기준)
  pip install google-api-python-client google-auth-oauthlib pillow truststore
  - client_secrets.json : 스튜디오 앱과 같은 구글 클라우드 프로젝트 파일.
                          그 프로젝트에서 'Blogger API v3' 를 사용 설정해야 함.
  - fal_key.txt         : 스튜디오 앱이 저장해 둔 fal 키 (그대로 재사용)
  - GitHub Pages 저장소를 PC에 clone 해 둔 폴더 (--pages-repo)

사용 예
  python blog_image_fix.py export --blog-id 8225354...
  python blog_image_fix.py run --blog-id 8225354... --pages-repo D:\\blog-images --pages-url https://gun-park57.github.io/blog-images --limit 1
  python blog_image_fix.py run ... --limit 1 --apply
  python blog_image_fix.py restore --blog-id 8225354... --post-id 123456789
"""
import argparse
import csv
import io
import json
import os
import re
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
SCOPES = ["https://www.googleapis.com/auth/blogger"]
STYLE = ("warm natural light, photorealistic, soft colors, Korean everyday life, "
         "calm and friendly mood, no text, no logo, no watermark")
PIXABAY_RE = re.compile(r"pixabay\.com", re.I)
IMG_TAG_RE = re.compile(r"<img\b[^>]*>", re.I)
SRC_RE = re.compile(r"""src\s*=\s*["']([^"']+)["']""", re.I)


def ssl_ctx():
    """Windows 인증서 목록을 쓰도록 truststore 를 우선 사용, 없으면 certifi (검증은 그대로 켜 둠)."""
    try:
        import truststore
        truststore.inject_into_ssl()
        return ssl.create_default_context()
    except Exception:
        pass
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


CTX = ssl_ctx()


# ----------------------------------------------------------------------------- Blogger
def blogger_service(secrets_path, token_path):
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build

    creds = None
    if os.path.exists(token_path):
        creds = Credentials.from_authorized_user_file(token_path, SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(secrets_path, SCOPES)
            creds = flow.run_local_server(port=0)
        with open(token_path, "w", encoding="utf-8") as f:
            f.write(creds.to_json())
    return build("blogger", "v3", credentials=creds)


def resolve_blog_id(svc, blog_id, name_hint):
    """블로그 ID 를 모르면 로그인한 계정의 블로그 목록에서 이름으로 찾음."""
    if blog_id:
        return blog_id
    blogs = svc.blogs().listByUser(userId="self").execute().get("items", [])
    for b in blogs:
        print(f"  블로그: {b.get('name')}  id={b['id']}  {b.get('url')}")
    hit = [b for b in blogs if name_hint and name_hint in (b.get("name") or "")]
    if len(hit) == 1:
        return hit[0]["id"]
    if len(blogs) == 1:
        return blogs[0]["id"]
    sys.exit("블로그를 하나로 정하지 못했어요. 위 목록의 id 를 --blog-id 로 넣어 주세요.")


def list_posts(svc, blog_id):
    posts, token = [], None
    while True:
        res = svc.posts().list(blogId=blog_id, status=["LIVE", "SCHEDULED"], view="ADMIN", fetchBodies=True,
                               maxResults=50, pageToken=token).execute()
        posts.extend(res.get("items", []))
        token = res.get("nextPageToken")
        if not token:
            return posts


def image_state(html):
    imgs = IMG_TAG_RE.findall(html or "")
    if not imgs:
        return "none"
    if any(PIXABAY_RE.search(t) for t in imgs):
        return "pixabay"
    return "ok"


def new_content(html, img_url, alt):
    """픽사베이 <img> 는 새 주소로 교체. 이미지가 없으면 맨 위에 하나 넣음."""
    html = html or ""
    changed = False

    def swap(m):
        nonlocal changed
        tag = m.group(0)
        if not PIXABAY_RE.search(tag):
            return tag
        changed = True
        return SRC_RE.sub(f'src="{img_url}"', tag, count=1)

    out = IMG_TAG_RE.sub(swap, html)
    # 픽사베이 이미지를 감싼 링크(<a href="...pixabay...">)도 새 주소로
    out = re.sub(r"""href\s*=\s*["'][^"']*pixabay\.com[^"']*["']""", f'href="{img_url}"', out, flags=re.I)
    if not changed and image_state(html) == "none":
        safe_alt = alt.replace('"', "&quot;")
        top = (f'<div class="separator" style="clear: both; text-align: center;">'
               f'<img src="{img_url}" alt="{safe_alt}" width="640" style="max-width:100%;height:auto;" />'
               f'</div>\n')
        out = top + out
        changed = True
    return out, changed


# ----------------------------------------------------------------------------- fal
def fal_image(prompt, key, final=True):
    from PIL import Image
    endpoint = "https://fal.run/fal-ai/flux/dev" if final else "https://fal.run/fal-ai/flux/schnell"
    payload = {"prompt": f"{prompt}, {STYLE}", "image_size": "landscape_16_9",
               "num_inference_steps": 28 if final else 4, "num_images": 1}
    req = urllib.request.Request(endpoint, data=json.dumps(payload).encode("utf-8"),
                                 headers={"Authorization": f"Key {key}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120, context=CTX) as r:
        res = json.loads(r.read().decode("utf-8"))
    url = (res.get("images") or [{}])[0].get("url")
    if not url:
        raise RuntimeError(f"fal 응답에 이미지가 없음: {str(res)[:300]}")
    with urllib.request.urlopen(url, timeout=60, context=CTX) as r:
        img = Image.open(io.BytesIO(r.read())).convert("RGB")
    if img.width > 1200:
        img = img.resize((1200, round(img.height * 1200 / img.width)))
    return img


# ----------------------------------------------------------------------------- GitHub Pages
def publish_to_pages(repo_dir, files, message):
    subprocess.run(["git", "-C", repo_dir, "add"] + files, check=True)
    subprocess.run(["git", "-C", repo_dir, "commit", "-m", message], check=True)
    subprocess.run(["git", "-C", repo_dir, "push"], check=True)


def wait_until_live(url, timeout=300):
    end = time.time() + timeout
    while time.time() < end:
        try:
            with urllib.request.urlopen(urllib.request.Request(url, method="HEAD"), timeout=15, context=CTX) as r:
                if r.status == 200:
                    return True
        except urllib.error.URLError:
            pass
        time.sleep(10)
    return False


# ----------------------------------------------------------------------------- commands
def cmd_export(a):
    svc = blogger_service(a.secrets, a.token)
    a.blog_id = resolve_blog_id(svc, a.blog_id, a.blog_name)
    posts = list_posts(svc, a.blog_id)
    old = {}
    if os.path.exists(a.csv):  # 이미 적어 둔 prompt 는 지우지 않음
        with open(a.csv, encoding="utf-8-sig") as f:
            old = {r["post_id"]: r.get("prompt", "") for r in csv.DictReader(f)}
    with open(a.csv, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["post_id", "status", "published", "title", "labels", "image_state", "prompt"])
        for p in posts:
            w.writerow([p["id"], p.get("status", ""), p.get("published", ""), p.get("title", ""),
                        "|".join(p.get("labels", [])), image_state(p.get("content")), old.get(p["id"], "")])
    bad = sum(1 for p in posts if image_state(p.get("content")) != "ok")
    print(f"{len(posts)}개 글을 {a.csv} 에 저장. 이미지 교체 필요: {bad}개")


def cmd_run(a):
    key = open(a.fal_key, encoding="utf-8").read().strip()
    with open(a.csv, encoding="utf-8-sig") as f:
        rows = [r for r in csv.DictReader(f) if r["image_state"] != "ok" and r.get("prompt", "").strip()]
    if a.limit:
        rows = rows[: a.limit]
    if not rows:
        print("처리할 글이 없음 (image_state 가 ok 가 아니고 prompt 가 채워진 글만 처리)")
        return
    svc = blogger_service(a.secrets, a.token)
    a.blog_id = resolve_blog_id(svc, a.blog_id, a.blog_name)
    img_dir = os.path.join(a.pages_repo, "img")
    os.makedirs(img_dir, exist_ok=True)
    os.makedirs(a.backup, exist_ok=True)

    plans = []
    for r in rows:
        name = f"{r['post_id']}.jpg"
        path = os.path.join(img_dir, name)
        if not os.path.exists(path):
            print(f"[생성] {r['title'][:40]}")
            fal_image(r["prompt"], key, final=not a.draft).save(path, "JPEG", quality=85)
        url = f"{a.pages_url.rstrip('/')}/img/{name}"
        post = svc.posts().get(blogId=a.blog_id, postId=r["post_id"], view="ADMIN").execute()
        html, changed = new_content(post.get("content", ""), url, r["title"])
        plans.append((r, post, path, url, html, changed))
        print(f"  → 이미지 저장: {path}\n  → 바꿀 주소: {url}\n  → 본문 변경: {'예' if changed else '없음'}")

    if not a.apply:
        print("\n미리보기만 했어요. 이미지 파일을 열어 확인한 뒤 --apply 를 붙여 다시 실행하세요.")
        return

    publish_to_pages(a.pages_repo, [p[2] for p in plans], f"blog images {time.strftime('%Y-%m-%d %H:%M')}")
    for r, post, path, url, html, changed in plans:
        if not changed:
            continue
        if not wait_until_live(url):
            print(f"[건너뜀] GitHub Pages 주소가 아직 안 열림: {url}")
            continue
        with open(os.path.join(a.backup, f"{r['post_id']}.html"), "w", encoding="utf-8") as f:
            f.write(post.get("content", ""))
        svc.posts().patch(blogId=a.blog_id, postId=r["post_id"], body={"content": html}).execute()
        after = svc.posts().get(blogId=a.blog_id, postId=r["post_id"], view="ADMIN").execute()
        print(f"[완료] {r['title'][:40]}  상태: {r['status']} → {after.get('status')}")
        if r["status"].lower() != str(after.get("status", "")).lower():
            print("  !! 글 상태가 바뀌었어요. 블로거 화면에서 예약 시간을 확인하세요. 나머지 작업을 멈춥니다.")
            sys.exit(1)


def cmd_restore(a):
    svc = blogger_service(a.secrets, a.token)
    a.blog_id = resolve_blog_id(svc, a.blog_id, a.blog_name)
    path = os.path.join(a.backup, f"{a.post_id}.html")
    html = open(path, encoding="utf-8").read()
    svc.posts().patch(blogId=a.blog_id, postId=a.post_id, body={"content": html}).execute()
    print(f"{a.post_id} 본문을 백업으로 되돌렸어요.")


def main():
    ap = argparse.ArgumentParser(description="블로그 대표 이미지 자동 교체 (픽사베이 → fal)")
    ap.add_argument("command", choices=["export", "run", "restore"])
    ap.add_argument("--blog-id", help="모르면 비워 두세요. 블로그 이름으로 자동으로 찾습니다")
    ap.add_argument("--blog-name", default="젊은 오빠 생활백서")
    ap.add_argument("--secrets", default=os.path.join(HERE, "client_secrets.json"))
    ap.add_argument("--token", default=os.path.join(HERE, "blogger_token.json"))
    ap.add_argument("--csv", default=os.path.join(HERE, "posts.csv"))
    ap.add_argument("--fal-key", default=os.path.join(HERE, "fal_key.txt"))
    ap.add_argument("--pages-repo", help="GitHub Pages 저장소를 clone 한 폴더")
    ap.add_argument("--pages-url", help="그 저장소의 Pages 주소, 예: https://gun-park57.github.io/blog-images")
    ap.add_argument("--backup", default=os.path.join(HERE, "blog_backup"))
    ap.add_argument("--limit", type=int, default=0, help="처음 N개만 처리 (처음엔 1 권장)")
    ap.add_argument("--draft", action="store_true", help="싼 schnell 모델로 시안만")
    ap.add_argument("--apply", action="store_true", help="실제로 GitHub 에 올리고 글을 수정")
    ap.add_argument("--post-id")
    a = ap.parse_args()
    if a.command == "run" and not (a.pages_repo and a.pages_url):
        ap.error("run 에는 --pages-repo 와 --pages-url 이 필요해요")
    if a.command == "restore" and not a.post_id:
        ap.error("restore 에는 --post-id 가 필요해요")
    {"export": cmd_export, "run": cmd_run, "restore": cmd_restore}[a.command](a)


if __name__ == "__main__":
    main()
