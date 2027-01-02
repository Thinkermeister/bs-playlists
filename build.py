#!/usr/bin/env python3
"""
Beat Saber プレイリスト配布リポジトリのビルドスクリプト。

毎回やること:
  1. sources.txt のプレイリスト（ScoreSaber / BeatLeader）を取得
  2. JBSL の leagues ページから開催中の大会プレイリストを自動発見して取得
  3. すべてに共通変換: hash小文字化・levelid付与・同一曲の難易度統合・
     customData.syncURL をこのリポジトリの raw URL に書き換え
  4. 検証してから playlists/ に保存（失敗時は既存ファイルを維持）
  5. 開催が終わった JBSL リストを archive/ へ移動
  6. practice.txt の設定に従い、ScoreSaber の自分の記録と突き合わせて
     「基準精度に届いていない譜面だけ」の練習リストを生成（未プレイも対象に含める）
     その前に、8割クリアしたリストの基準精度を1%上げる（AUTO_RAISE=1 のときだけ）
  7. challenge.txt の設定に従い、近い順位のライバルが自分より稼いでいる譜面を集めた
     チャレンジリスト（負けている譜面 / 未プレイ譜面）を生成
  8. discover.txt の設定に従い、BeatSaver の人気譜面リスト（週/月/年）を生成
  9. Quest のブラウザから使う一覧ページ docs/index.html を生成

ローカル実行:  python build.py   （GITHUB_REPOSITORY 未設定時は DEFAULT_REPO を使う）
"""
import html as html_mod
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

DEFAULT_REPO = "Thinkermeister/bs-playlists"
BRANCH = "main"
ROOT = Path(__file__).resolve().parent
OUT_DIR = ROOT / "playlists"
# 分析で選んだ「重点練習」の候補リスト置き場。playlists/ は自動掃除の対象なので分けてある。
# practice.txt の対象リスト名に、ここにあるファイル名（拡張子なし）を書ける。
FOCUS_DIR = ROOT / "focus"
ARCHIVE_DIR = ROOT / "archive"
DOCS_DIR = ROOT / "docs"
SOURCES = ROOT / "sources.txt"
JBSL_LEAGUES_URL = "https://jbsl-web.herokuapp.com/leagues/"
# 固定枠: 出力名 -> 開催中リーグのタイトルにこの正規表現がマッチしたら、その中身を入れる。
# ファイル名と同期URLが変わらないので、Quest側は一度入れれば以後は同期ボタンだけで
# 最新の大会内容に入れ替わる（旅行先で新しい大会が始まっても追加作業が不要）。
JBSL_SLOTS = {
    "jbsl_current_div4": r"Div\.\s*4",
}
JBSL_DL_URL = "https://jbsl-web.herokuapp.com/download_playlist/{}"
PRACTICE_FILE = ROOT / "practice.txt"
# 基準精度の自動引き上げ（practice.txt の6列目に +1 と書いた行だけが対象）。
RAISE_LOG = ROOT / "practice_raises.md"        # 上げた記録。このファイルの更新がスマホへの通知のきっかけになる
RAISE_STATE = ROOT / "practice_state.json"     # 前回の譜面数と、最後に上げた日時
RAISE_CLEAR = 0.80                             # 元の譜面のこの割合が基準を超えたら上げる
RAISE_STEP = 1.0                               # 1回に上げる幅（%）
RAISE_MAX = 99.0                               # これより上には上げない
RAISE_MIN_CHARTS = 20                          # 元の譜面がこれより少ないリストは割合が荒れるので上げない
RAISE_BAD_MAX = 5                              # 100%を超える記録がこれより多い回は、判定そのものを見送る
RAISE_TOTAL_DRIFT = 0.05                       # 元の譜面数が前回からこれ以上変わったら、その回は見送る
RAISE_INTERVAL = timedelta(hours=20)           # 同じリストを続けて上げない間隔
SS_SCORES_URL = "https://scoresaber.com/api/player/{pid}/scores?limit=100&sort=recent&page={page}"
SS_DIFF_NAMES = {1: "Easy", 3: "Normal", 5: "Hard", 7: "Expert", 9: "ExpertPlus"}
CHALLENGE_FILE = ROOT / "challenge.txt"
# チャレンジリストの最小生成間隔。1日4回の実行のうち必ず1回は拾えて、
# かつ1日に2回は走らない長さにしてある。
CHALLENGE_MIN_INTERVAL = timedelta(hours=20)
# 設定に無い生成物を一度に削除してよい上限。これを超えたら設定ミスを疑って中止する。
SWEEP_MAX = 20
SS_BASIC_URL = "https://scoresaber.com/api/player/{pid}/basic"
# チャレンジ用は pp の高い順で取る。sort=recent だと「直近nページ分のプレイ」しか
# 見えず、既プレイ譜面の大半が未プレイ扱いになってしまう。
SS_TOP_SCORES_URL = "https://scoresaber.com/api/player/{pid}/scores?limit=100&sort=top&page={page}"
SS_PLAYERS_URL = "https://scoresaber.com/api/players?page={page}"
BL_PLAYER_URL = "https://api.beatleader.com/player/{pid}"
BL_PLAYERS_URL = "https://api.beatleader.com/players?page={page}&count=50&sortBy=pp"
BL_SCORES_URL = ("https://api.beatleader.com/player/{pid}/scores"
                 "?page={page}&count=100&sortBy=pp&order=desc&type=ranked")
PAGE_SIZE = 50
DISCOVER_FILE = ROOT / "discover.txt"
BS_SEARCH_URL = "https://api.beatsaver.com/search/text/{page}"
TIMEOUT = 60
UA = "bs-playlists-proxy/1.0 (+https://github.com/%s)"
JST = timezone(timedelta(hours=9))


def repo_name() -> str:
    return os.environ.get("GITHUB_REPOSITORY", DEFAULT_REPO)


def raw_url(name: str) -> str:
    return f"https://raw.githubusercontent.com/{repo_name()}/{BRANCH}/playlists/{name}.bplist"


def fetch(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA % repo_name()})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return r.read()


# ---------- 共通変換 ----------

def normalize(data: dict, name: str) -> dict:
    merged: dict[str, dict] = {}
    order: list[str] = []
    for song in data.get("songs", []):
        h = song.get("hash")
        if not isinstance(h, str) or not h.strip():
            continue  # hash のないエントリは Quest で扱えないので捨てる
        h = h.strip().lower()
        song["hash"] = h
        song["levelid"] = f"custom_level_{h}"
        diffs = song.get("difficulties") or []
        if h in merged:
            base = merged[h]
            existing = {(d.get("characteristic"), d.get("name")) for d in base.get("difficulties", [])}
            for d in diffs:
                key = (d.get("characteristic"), d.get("name"))
                if key not in existing:
                    base.setdefault("difficulties", []).append(d)
                    existing.add(key)
        else:
            seen = set()
            uniq = []
            for d in diffs:
                key = (d.get("characteristic"), d.get("name"))
                if key not in seen:
                    seen.add(key)
                    uniq.append(d)
            song["difficulties"] = uniq
            merged[h] = song
            order.append(h)
    data["songs"] = [merged[h] for h in order]
    cd = data.get("customData")
    if not isinstance(cd, dict):
        cd = {}
    cd["syncURL"] = raw_url(name)
    data["customData"] = cd
    return data


def save(name: str, data: dict, before: int, label: str) -> bool:
    dst = OUT_DIR / f"{name}.bplist"
    try:
        text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        check = json.loads(text)
        if not check.get("songs"):
            raise ValueError("songs が空")
        if dst.exists() and dst.read_text(encoding="utf-8") == text:
            print(f"変更なし: {name} ({len(check['songs'])}曲)")
        else:
            dst.write_text(text, encoding="utf-8")
            print(f"更新: {name} [{label}] 元{before}曲 → {len(check['songs'])}曲")
        return True
    except Exception as e:
        kept = "（既存ファイルを維持）" if dst.exists() else "（ファイルなし）"
        print(f"失敗: {name} {kept} {e}", file=sys.stderr)
        return False


# ---------- sources.txt ----------

def read_sources() -> list[tuple[str, str]]:
    items = []
    for line in SOURCES.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            print(f"  無視（書式不正）: {line}")
            continue
        items.append((parts[0], parts[1].strip()))
    return items


# ---------- JBSL 自動発見 ----------

def slugify(title: str) -> str:
    s = title.lower()
    s = re.sub(r"[^0-9a-z]+", "_", s)
    return re.sub(r"_+", "_", s).strip("_")


def discover_jbsl() -> tuple[list[tuple[str, dict, int]], bool]:
    """開催中リーグのプレイリストを取得して (name, data, 元曲数) を返す。
    2番目の戻り値は leagues ページ取得に成功したか（アーカイブ判断に使う）。"""
    try:
        page = fetch(JBSL_LEAGUES_URL).decode("utf-8", errors="replace")
    except Exception as e:
        print(f"JBSL leaguesページ取得失敗（今回は発見もアーカイブもスキップ）: {e}", file=sys.stderr)
        return [], False
    live = page.split("End Leagues")[0]
    ids = list(dict.fromkeys(re.findall(r"download_playlist/(\d+)", live)))
    print(f"JBSL 開催中プレイリスト: {len(ids)}件 {ids}")
    results = []
    used_names: set[str] = set()
    for pid in ids:
        try:
            data = json.loads(fetch(JBSL_DL_URL.format(pid)).decode("utf-8-sig"))
            before = len(data.get("songs", []))
            slug = slugify(str(data.get("playlistTitle") or pid))
            if len(slug) < 4:          # 日本語のみのタイトル等で識別子が残らない場合はIDを使う
                slug = pid
            name = "jbsl_" + slug
            if name in used_names:
                name = f"{name}_{pid}"
            used_names.add(name)
            results.append((name, normalize(data, name), before))
        except Exception as e:
            print(f"JBSL id={pid} 取得失敗: {e}", file=sys.stderr)
    return results, True


def fill_slots(jbsl: list[tuple[str, dict, int]]) -> list[tuple[str, dict, int]]:
    """開催中リーグの中から、固定枠のパターンに合うものを枠名でも書き出す。"""
    out = []
    for slot, pattern in JBSL_SLOTS.items():
        hit = None
        for _, data, before in jbsl:
            title = str(data.get("playlistTitle") or "")
            if re.search(pattern, title):
                hit = (data, before, title)
                break
        if hit is None:
            print(f"固定枠 {slot}: 該当する開催中リーグなし（既存ファイルを維持）")
            continue
        data, before, title = hit
        copy = json.loads(json.dumps(data))       # 元データを壊さないよう複製
        copy["playlistTitle"] = f"{title} [current]"
        copy["customData"] = dict(copy.get("customData") or {})
        copy["customData"]["syncURL"] = raw_url(slot)
        out.append((slot, copy, before))
        print(f"固定枠 {slot}: 「{title}」を割り当て")
    return out


def archive_ended(live_names: set[str]) -> None:
    ARCHIVE_DIR.mkdir(exist_ok=True)
    for f in sorted(OUT_DIR.glob("jbsl_*.bplist")):
        if f.stem in JBSL_SLOTS:
            continue                              # 固定枠は常に残す
        if f.stem not in live_names:
            dst = ARCHIVE_DIR / f.name
            if dst.exists():
                dst.unlink()
            f.rename(dst)
            print(f"アーカイブ: {f.name}（開催終了）")


def sweep_orphans(expected: set[str]) -> int:
    """設定ファイルのどこにも書かれていない生成物を削除する。

    出力名を変えたり統合したりすると、古い名前のファイルが playlists/ に残り続け、
    同期URLも生きたまま中身だけ凍結する。HMD 側では「同期しているのに更新されない
    リスト」になって気づきにくいので、毎回掃除する。
    消したファイルは git の履歴に残るので、必要なら復元できる。
    jbsl_* は archive_ended() が別途面倒を見るのでここでは触らない。
    """
    if not expected:                                  # 設定が全部読めなかった場合の保険
        print("掃除スキップ: 期待するリスト名が空", file=sys.stderr)
        return 0
    targets = [f for f in sorted(OUT_DIR.glob("*.bplist"))
               if not f.stem.startswith("jbsl_") and f.stem not in expected]
    if len(targets) > SWEEP_MAX:
        # 設定ファイルの書き間違いなどで大量削除が起きるのを防ぐ
        print(f"掃除中止: 削除対象が{len(targets)}件と多すぎます（上限{SWEEP_MAX}件）。"
              f"設定ファイルを確認してください: {[f.stem for f in targets[:10]]}", file=sys.stderr)
        return 0
    for f in targets:
        f.unlink()
        print(f"削除: {f.name}（設定に無いため）")
    return len(targets)


# ---------- 練習リスト ----------

def read_practice() -> list[tuple[str, list[str], float | None, str, str]]:
    """practice.txt を読む。
    列: 出力名 / 対象リスト(カンマ区切り) / 基準精度 / 中央ラベル / 判定元(scoresaber|beatleader)
    判定元を省略した場合は scoresaber とみなす。
    基準精度に「=出力名」と書いた行は、その出力名の行と同じ基準になる（重点リスト用）。"""
    if not PRACTICE_FILE.exists():
        return []
    rows = []
    for line in PRACTICE_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) < 4:
            print(f"  無視（書式不正）: {line}")
            continue
        rows.append(parts)
    base = {p[0]: p[2] for p in rows}
    items = []
    for parts in rows:
        if parts[2].startswith("="):
            ref = base.get(parts[2][1:], "")
            if not re.fullmatch(r"\d+(\.\d+)?", ref):
                print(f"  無視（基準の参照先が不正）: {' '.join(parts)}", file=sys.stderr)
                continue
            parts[2] = ref
        site = parts[4].lower() if len(parts) >= 5 else "scoresaber"
        # "auto" は譜面ごとの基準（元リストの difficulties[]._thr）を使う
        thr = None if parts[2].lower() == "auto" else float(parts[2])
        items.append((parts[0], parts[1].split(","), thr, parts[3], site))
    return items


def fetch_my_scores(pid: str) -> dict[tuple[str, str, str], float]:
    """ScoreSaber から自分の全スコアを取得。(hash, characteristic, 難易度名) -> 精度%"""
    acc: dict[tuple[str, str, str], float] = {}
    page = 1
    while page <= 100:                                    # 暴走防止
        data = json.loads(fetch(SS_SCORES_URL.format(pid=pid, page=page)).decode("utf-8"))
        items = data.get("playerScores") or []
        if not items:
            break
        for it in items:
            lb, sc = it.get("leaderboard") or {}, it.get("score") or {}
            h = (lb.get("songHash") or "").strip().lower()
            diff = lb.get("difficulty") or {}
            dname = SS_DIFF_NAMES.get(diff.get("difficulty"))
            mode = diff.get("gameMode") or "SoloStandard"
            chara = mode[4:] if mode.startswith("Solo") else mode
            maxscore, base = lb.get("maxScore") or 0, sc.get("baseScore") or 0
            if not (h and dname and maxscore):
                continue
            a = base / maxscore * 100
            key = (h, chara, dname)
            if a > acc.get(key, -1.0):
                acc[key] = a
        if len(items) < 100:
            break
        page += 1
        time.sleep(0.3)
    print(f"ScoreSaber の自己記録: {len(acc)}譜面 ({page}ページ)")
    return acc


def fetch_my_scores_bl(pid: str) -> dict[tuple[str, str, str], float]:
    """BeatLeader から自分の全スコアを取得。(hash, characteristic, 難易度名) -> 精度%"""
    acc: dict[tuple[str, str, str], float] = {}
    page = 1
    while page <= 100:
        url = (f"https://api.beatleader.com/player/{pid}/scores"
               f"?page={page}&count=100&sortBy=date&order=desc")
        data = json.loads(fetch(url).decode("utf-8"))
        items = data.get("data") or []
        if not items:
            break
        for it in items:
            lb = it.get("leaderboard") or {}
            song = lb.get("song") or {}
            diff = lb.get("difficulty") or {}
            h = (song.get("hash") or "").strip().lower()
            dname = str(diff.get("difficultyName") or "")
            chara = str(diff.get("modeName") or "Standard")
            a = it.get("accuracy")
            if a is None or not (h and dname):
                continue
            a = float(a) * 100 if float(a) <= 1.5 else float(a)   # 0-1 表記にも対応
            k = (h, chara, dname)
            if a > acc.get(k, -1.0):
                acc[k] = a
        if len(items) < 100:
            break
        page += 1
        time.sleep(0.3)
    print(f"BeatLeader の自己記録: {len(acc)}譜面 ({page}ページ)")
    return acc


def make_practice_cover(src_name: str, label: str, thr: float,
                        tint: tuple[int, int, int] = (26, 222, 255)) -> str | None:
    """元リストのカバーを流用し、色を変えて基準精度を書き込む。失敗したら None。"""
    try:
        from PIL import Image, ImageDraw, ImageFont
        import base64, io
        src = source_path(src_name)
        d = json.loads(src.read_text(encoding="utf-8"))
        raw = d.get("imageString") or d.get("image") or ""
        if raw.startswith("data:"):
            raw = raw.split(",", 1)[1]
        cover_thr = d.get("coverThr")                     # 専用アイコンに描いてある基準精度
        if src.parent == FOCUS_DIR and raw and (cover_thr is None or thr is None or cover_thr == thr):
            return raw                                    # 重点練習は専用アイコンをそのまま使う
        im = Image.open(io.BytesIO(base64.b64decode(raw))).convert("RGB")

        def font(sz):
            for p in ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
                      "/usr/share/fonts/opentype/noto/NotoSansCJK-Black.ttc"):
                try:
                    return ImageFont.truetype(p, sz)
                except Exception:
                    pass
            return ImageFont.load_default()

        if src.parent == FOCUS_DIR:                       # 専用アイコンの下段の数字だけを書き直す
            W, H = im.size
            dr = ImageDraw.Draw(im)
            for y in range(int(H * 0.80), int(H * 0.97)):  # 背景は縦方向の濃淡なので左端の色で消す
                dr.line([(W * 0.08, y), (W * 0.92, y)], fill=im.getpixel((int(W * 0.04), y)))
            t = f"{d.get('coverText', '')} {thr:g}%".strip()
            dr.text((W / 2, H * 0.88), t, font=font(int(H * 0.095)), fill=(255, 240, 224), anchor="mm")
            buf = io.BytesIO()
            im.save(buf, format="PNG", optimize=True)
            return base64.b64encode(buf.getvalue()).decode("ascii")

        im = im.resize((256, 256), Image.NEAREST)
        r, g, b = im.split()
        if tint[2] >= tint[0]:
            im = Image.merge("RGB", (b, g, r))            # 黄 → シアン（ScoreSaber 判定）
        else:
            im = Image.merge("RGB", (r, b, g))            # 黄 → マゼンタ寄り（BeatLeader 判定）
        dr = ImageDraw.Draw(im)
        W, H = im.size
        if "-" in label:                                   # 範囲指定なら元の数字を隠して書き直す
            dr.rectangle([W * 0.14, H * 0.20, W * 0.86, H * 0.72], fill=tint)
            f = font(int(W * 0.30))
            bb = dr.textbbox((0, 0), label, font=f)
            dr.text(((W - (bb[2] - bb[0])) / 2 - bb[0], H * 0.46 - (bb[3] - bb[1]) / 2 - bb[1]),
                    label, font=f, fill=(0, 0, 0))
        bh = int(H * 0.24)
        dr.rectangle([0, H - bh, W, H], fill=(20, 20, 20))
        f2 = font(int(bh * 0.62))
        t2 = f"\u2264{thr:g}%"
        bb = dr.textbbox((0, 0), t2, font=f2)
        dr.text(((W - (bb[2] - bb[0])) / 2 - bb[0], H - bh + (bh - (bb[3] - bb[1])) / 2 - bb[1]),
                t2, font=f2, fill=tint)
        buf = io.BytesIO()
        im.save(buf, format="PNG", optimize=True)
        return base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception as e:
        print(f"  カバー生成スキップ ({src_name}): {e}", file=sys.stderr)
        return None


def source_path(name: str) -> Path:
    """練習リストの元リストの場所。playlists/ に無ければ focus/ を見る。"""
    f = OUT_DIR / f"{name}.bplist"
    if not f.exists() and (FOCUS_DIR / f"{name}.bplist").exists():
        return FOCUS_DIR / f"{name}.bplist"
    return f


def _now_jst() -> str:
    """JST の現在時刻を 'YYYY-MM-DDTHH:MM' で返す（_until との文字列比較用）。"""
    import datetime as _dt
    return (_dt.datetime.utcnow() + _dt.timedelta(hours=9)).strftime("%Y-%m-%dT%H:%M")


def select_songs(name: str, srcs: list[str], thr: float | None, site: str,
                 scores_by_site: dict[str, dict[tuple[str, str, str], float]],
                 floors: dict[tuple[str, str, str], float] | None = None,
                 ) -> tuple[list[dict], int, bool]:
    """元リストから基準精度に届いていない譜面を選ぶ。
    戻り値は (残った曲, 元の譜面数, 元リストが全部そろっていたか)。
    floors は譜面ごとの基準（_thr）の下限。★別リストの基準が上がったら auto のリストも追いつく。"""
    merged: dict[str, dict] = {}
    order: list[str] = []
    total = 0
    complete = True
    for src in srcs:
        f = source_path(src)
        if not f.exists():
            print(f"  {name}: 元リスト {src} が無いのでスキップ", file=sys.stderr)
            complete = False
            continue
        for song in json.loads(f.read_text(encoding="utf-8")).get("songs", []):
            h = song["hash"]
            total += len(song.get("difficulties", []))
            keep = []
            for d in song.get("difficulties", []):
                key = (h, d.get("characteristic"), d.get("name"))
                t = d.get("_thr", thr)                # 譜面ごとの基準があればそちらを優先
                if t is None:
                    continue
                if floors and "_site" not in d:
                    t = max(float(t), floors.get(key, 0.0))
                until = d.get("_until")               # 期限つき（例：JBSLの大会終了日時 JST）
                if until and _now_jst() > until:
                    continue
                sc = scores_by_site.get(d.get("_site", site)) or {}   # 判定元を譜面ごとに変えられる
                if sc.get(key, -1.0) <= float(t):
                    keep.append({k: v for k, v in d.items() if not k.startswith("_")})
            if not keep:
                continue                              # 全難易度が基準を超えていれば曲ごと除外
            if h in merged:
                ex = {(d.get("characteristic"), d.get("name")) for d in merged[h]["difficulties"]}
                for d in keep:
                    if (d.get("characteristic"), d.get("name")) not in ex:
                        merged[h]["difficulties"].append(d)
            else:
                s2 = dict(song)
                s2["difficulties"] = keep
                merged[h] = s2
                order.append(h)
    return [merged[h] for h in order], total, complete


def raise_rows() -> dict[str, float]:
    """practice.txt の6列目に +1 と書いた行（自動引き上げの対象）。出力名 -> 今の基準精度"""
    out = {}
    for line in PRACTICE_FILE.read_text(encoding="utf-8").splitlines():
        p = line.split()
        if len(p) >= 6 and not p[0].startswith("#") and p[5] == "+1":
            out[p[0]] = float(p[2])
    return out


def auto_raise(scores_by_site: dict[str, dict[tuple[str, str, str], float]]) -> list[str]:
    """8割クリアしたリストの基準精度を1%上げ、practice.txt と記録を書き換える。
    記録が取れない・元リストが欠けた・譜面数が急に変わった回は上げない。
    戻り値は「BL★4を95%に」のような文の一覧。"""
    targets = raise_rows()
    try:
        state = json.loads(RAISE_STATE.read_text(encoding="utf-8")) if RAISE_STATE.exists() else {}
    except ValueError:
        state = {}                                    # 壊れていたら初回扱い（前回と比べられないので上げない）
    now = datetime.now(JST)
    raised, log = [], []
    for name, srcs, thr, label, site in read_practice():
        if name not in targets or thr is None:
            continue
        scores = scores_by_site.get(site) or {}
        if not scores:
            continue
        bad = {k: a for k, a in scores.items() if a > 100.5}      # 配信元の満点の値などがおかしい記録
        if len(bad) > RAISE_BAD_MAX:                  # 多いときは計算全体を疑う（APIの仕様変更など）
            print(f"  {name}: 100%を超える記録が{len(bad)}件あるため、基準の判定を見送り", file=sys.stderr)
            continue
        for k, a in bad.items():
            print(f"  {name}: 100%を超える記録を未クリア扱いで判定: {k} {a:.1f}%", file=sys.stderr)
        usable = {**scores_by_site, site: {k: a for k, a in scores.items() if k not in bad}}
        songs, total, complete = select_songs(name, srcs, thr, site, usable)
        if not complete:
            continue
        st = state.setdefault(name, {})
        prev = st.get("total")
        st["total"] = total
        if prev is None or abs(total - prev) > prev * RAISE_TOTAL_DRIFT:
            print(f"  {name}: 元の譜面数が {prev} → {total} に変わったため、基準の判定は次回")
            continue
        if total < RAISE_MIN_CHARTS or thr + RAISE_STEP > RAISE_MAX:
            continue
        cleared = total - sum(len(s["difficulties"]) for s in songs)
        if cleared < total * RAISE_CLEAR:
            continue
        last = st.get("raised_at")
        if last and now - datetime.fromisoformat(last) < RAISE_INTERVAL:
            print(f"  {name}: 前回の引き上げから間もないため見送り")
            continue
        new = thr + RAISE_STEP
        text = PRACTICE_FILE.read_text(encoding="utf-8")
        text, n = re.subn(rf"(?m)^({re.escape(name)}\s+\S+\s+)\S+", rf"\g<1>{new:g}", text)
        if n != 1:
            print(f"  {name}: practice.txt の行を特定できず見送り", file=sys.stderr)
            continue
        PRACTICE_FILE.write_text(text, encoding="utf-8")
        st["raised_at"] = now.isoformat(timespec="seconds")
        tag = "SS" if site == "scoresaber" else "BL"
        raised.append(f"{tag}★{label}を{new:g}%に")
        log.append(f"- {now:%Y-%m-%d %H:%M} JST {tag}★{label}: {thr:g}% → {new:g}%"
                   f"（{thr:g}%を {cleared}/{total}譜面 = {cleared / total:.1%} クリア）\n")
        print(f"  基準を引き上げ: {raised[-1]}")
    text = json.dumps(state, ensure_ascii=False, indent=1, sort_keys=True) + "\n"
    if not RAISE_STATE.exists() or RAISE_STATE.read_text(encoding="utf-8") != text:
        RAISE_STATE.write_text(text, encoding="utf-8")
    if log:
        with RAISE_LOG.open("a", encoding="utf-8") as f:
            f.writelines(log)
        tmp = os.environ.get("RUNNER_TEMP")
        if tmp:                                       # ワークフローがコミットの題名（＝通知の文面）に使う
            (Path(tmp) / "raise_message.txt").write_text(
                f"練習リスト: {'、'.join(raised)}上げました\n", encoding="utf-8")
    return raised


def star_floors(site: str) -> dict[tuple[str, str, str], float]:
    """自動引き上げの対象リストに入っている譜面 -> そのリストの基準精度"""
    targets = raise_rows()
    out: dict[tuple[str, str, str], float] = {}
    for name, srcs, thr, _, s in read_practice():
        if name not in targets or s != site or thr is None:
            continue
        for src in srcs:
            f = source_path(src)
            if not f.exists():
                continue
            for song in json.loads(f.read_text(encoding="utf-8")).get("songs", []):
                for d in song.get("difficulties", []):
                    out[(song["hash"], d.get("characteristic"), d.get("name"))] = thr
    return out


def build_practice(scores_by_site: dict[str, dict[tuple[str, str, str], float]]) -> int:
    """基準精度に届いていない譜面だけを集めた練習リストを作る。未プレイは対象に含める。"""
    ok = 0
    for name, srcs, thr, label, site in read_practice():
        scores = scores_by_site.get(site) or {}
        if not scores:
            print(f"  {name}: {site} の記録が無いのでスキップ", file=sys.stderr)
            continue
        floors = star_floors(site) if thr is None else None
        songs, total, _ = select_songs(name, srcs, thr, site, scores_by_site, floors)
        if not songs:
            print(f"  {name}: 残る譜面なし（全部達成済み）")
            continue
        tag = "SS" if site == "scoresaber" else "BL"
        data = {
            "playlistTitle": (f"\u7df4\u7fd2 {tag} \u2605{label} {thr:g}%\u4ee5\u4e0b" if thr is not None
                              else f"\u7df4\u7fd2 {tag} {label} \u57fa\u6e96\u4ee5\u4e0b"),
            "playlistAuthor": "bs-playlists",
            "songs": songs,
            "customData": {"syncURL": raw_url(name)},
        }
        tint = (26, 222, 255) if site == "scoresaber" else (255, 110, 220)
        cover = make_practice_cover(srcs[0], label, thr, tint)
        if cover:
            data["imageString"] = cover
        kept = sum(len(s["difficulties"]) for s in data["songs"])
        if save(name, data, len(data["songs"]), "practice"):
            ok += 1
            print(f"    {name}: {kept}/{total}譜面が基準以下")
    return ok


# ---------- チャレンジリスト ----------

def read_challenge() -> list[tuple[str, str, str, int, float, int, int]]:
    """challenge.txt を読む。
    列: 出力名 / 対象(scoresaber|beatleader) / 範囲(global|country) / 順位幅 /
        PP差の下限 / 自分のページ数 / ライバルのページ数
    ライバルのスコアは日単位でしか動かないので、生成は1日1回（朝の実行）だけ行う。"""
    if not CHALLENGE_FILE.exists():
        return []
    items = []
    for line in CHALLENGE_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        p = line.split()
        if len(p) < 7:
            print(f"  無視（書式不正）: {line}")
            continue
        items.append((p[0], p[1].lower(), p[2].lower(), int(p[3]), float(p[4]), int(p[5]), int(p[6])))
    return items


def _ss_rank_and_country(pid: str, scope: str) -> tuple[int, str]:
    d = json.loads(fetch(SS_BASIC_URL.format(pid=pid)).decode("utf-8"))
    country = str(d.get("country") or "")
    return int(d["rank"] if scope == "global" else d["countryRank"]), country


def _ss_players(page: int, scope: str, country: str) -> list[tuple[int, str]]:
    url = SS_PLAYERS_URL.format(page=page)
    if scope != "global":
        url += f"&countries={country}"
    d = json.loads(fetch(url).decode("utf-8"))
    key = "rank" if scope == "global" else "countryRank"
    return [(int(p[key]), str(p["id"])) for p in d.get("players", [])]


def _ss_scores(pid: str, pages: int,
               names: dict[str, tuple[str, str]] | None = None) -> dict[tuple[str, str, str], float]:
    out: dict[tuple[str, str, str], float] = {}
    for i in range(1, pages + 1):
        d = json.loads(fetch(SS_TOP_SCORES_URL.format(pid=pid, page=i)).decode("utf-8"))
        items = d.get("playerScores") or []
        for it in items:
            lb, sc = it.get("leaderboard") or {}, it.get("score") or {}
            h = (lb.get("songHash") or "").strip().lower()
            diff = lb.get("difficulty") or {}
            dname = SS_DIFF_NAMES.get(diff.get("difficulty"))
            mode = diff.get("gameMode") or "SoloStandard"
            chara = mode[4:] if mode.startswith("Solo") else mode
            pp = float(sc.get("pp") or 0)
            if not (h and dname) or pp <= 0:
                continue
            if names is not None and h not in names:
                names[h] = (str(lb.get("songName") or ""), str(lb.get("levelAuthorName") or ""))
            k = (h, chara, dname)
            if pp > out.get(k, -1.0):
                out[k] = pp
        if len(items) < 100:
            break
        time.sleep(0.2)
    return out


def _bl_rank_and_country(pid: str, scope: str) -> tuple[int, str]:
    d = json.loads(fetch(BL_PLAYER_URL.format(pid=pid)).decode("utf-8"))
    country = str(d.get("country") or "")
    return int(d["rank"] if scope == "global" else d["countryRank"]), country


def _bl_players(page: int, scope: str, country: str) -> list[tuple[int, str]]:
    url = BL_PLAYERS_URL.format(page=page)
    if scope != "global":
        url += f"&countries={country}"
    d = json.loads(fetch(url).decode("utf-8"))
    key = "rank" if scope == "global" else "countryRank"
    return [(int(p[key]), str(p["id"])) for p in d.get("data", [])]


def _bl_scores(pid: str, pages: int,
               names: dict[str, tuple[str, str]] | None = None) -> dict[tuple[str, str, str], float]:
    out: dict[tuple[str, str, str], float] = {}
    for i in range(1, pages + 1):
        d = json.loads(fetch(BL_SCORES_URL.format(pid=pid, page=i)).decode("utf-8"))
        items = d.get("data") or []
        for it in items:
            lb = it.get("leaderboard") or {}
            song = lb.get("song") or {}
            diff = lb.get("difficulty") or {}
            h = (song.get("hash") or "").strip().lower()
            dname = str(diff.get("difficultyName") or "")
            chara = str(diff.get("modeName") or "Standard")
            pp = float(it.get("pp") or 0)
            if not (h and dname) or pp <= 0:
                continue
            if names is not None and h not in names:
                names[h] = (str(song.get("name") or ""), str(song.get("mapper") or ""))
            k = (h, chara, dname)
            if pp > out.get(k, -1.0):
                out[k] = pp
        if len(items) < 100:
            break
        time.sleep(0.2)
    return out


def make_challenge_cover(main: str, sub: str, base: tuple[int, int, int]) -> str | None:
    try:
        from PIL import Image, ImageDraw, ImageFont
        import base64, io

        def font(sz):
            for p in ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",):
                try:
                    return ImageFont.truetype(p, sz)
                except Exception:
                    pass
            return ImageFont.load_default()

        W = H = 256
        im = Image.new("RGB", (W, H), (0, 0, 0))
        dr = ImageDraw.Draw(im)
        m = int(W * 0.055)
        dr.rectangle([m, m, W - m, H - m], fill=base)
        b = int(W * 0.10)
        dr.rectangle([b, 0, W - b, int(m * 1.9)], fill=(0, 0, 0))
        dr.rectangle([b, H - int(m * 1.9), W - b, H], fill=(0, 0, 0))
        f = font(int(W * 0.34))
        bb = dr.textbbox((0, 0), main, font=f)
        dr.text(((W - (bb[2] - bb[0])) / 2 - bb[0], H * 0.40 - (bb[3] - bb[1]) / 2 - bb[1]),
                main, font=f, fill=(0, 0, 0))
        bh = int(H * 0.24)
        dr.rectangle([0, H - bh, W, H], fill=(20, 20, 20))
        f2 = font(int(bh * 0.58))
        bb = dr.textbbox((0, 0), sub, font=f2)
        dr.text(((W - (bb[2] - bb[0])) / 2 - bb[0], H - bh + (bh - (bb[3] - bb[1])) / 2 - bb[1]),
                sub, font=f2, fill=base)
        buf = io.BytesIO()
        im.save(buf, format="PNG", optimize=True)
        return base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception as e:
        print(f"  カバー生成スキップ ({main}/{sub}): {e}", file=sys.stderr)
        return None


def _challenge_built_at(name: str) -> datetime | None:
    """生成済みチャレンジリストに書いてある builtAt を読む。無ければ None。"""
    f = OUT_DIR / f"{name}.bplist"
    if not f.exists():
        return None
    try:
        cd = json.loads(f.read_text(encoding="utf-8")).get("customData") or {}
        v = cd.get("builtAt")
        return datetime.fromisoformat(v) if v else None
    except Exception:
        return None


def build_challenge() -> int:
    """近い順位のライバルが自分より稼いでいる譜面を集める。
    負けている譜面（pp差降順）と、未プレイ譜面（曲名順）を別リストにする。"""
    cfgs = read_challenge()
    if not cfgs:
        return 0
    # ライバルの記録は日単位でしか変わらないので、1日1回だけ作り直す。
    # 「JSTの何時か」で判定してはいけない: GitHub Actions のスケジュール実行は
    # 混雑時に数時間ずれるため、狭い時間帯の条件は成立しないことがある。
    # 代わりに、生成物自身に書いた builtAt からの経過時間で判定する。
    now = datetime.now(JST)
    stamps = [t for t in (_challenge_built_at(c[0]) for c in cfgs) if t]
    newest = max(stamps) if stamps else None
    if os.environ.get("FORCE_CHALLENGE") == "1":
        print("チャレンジリスト: FORCE_CHALLENGE=1 のため強制生成")
    elif newest is not None and (now - newest) < CHALLENGE_MIN_INTERVAL:
        age = (now - newest).total_seconds() / 3600
        print(f"チャレンジリストは前回生成から{age:.1f}時間なので据え置き")
        return 0
    ss_id = os.environ.get("SCORESABER_ID", "").strip()
    bl_id = os.environ.get("BEATLEADER_ID", "").strip() or ss_id
    ok = 0
    for name, site, scope, span, ppmin, mypages, others in cfgs:
        try:
            if site == "scoresaber":
                pid, rank_fn, players_fn, scores_fn = ss_id, _ss_rank_and_country, _ss_players, _ss_scores
                main = "SS"
            else:
                pid, rank_fn, players_fn, scores_fn = bl_id, _bl_rank_and_country, _bl_players, _bl_scores
                main = "BL"
            if not pid:
                print(f"  {name}: ID未設定のためスキップ", file=sys.stderr)
                continue
            myrank, country = rank_fn(pid, scope)
            low, high = max(1, myrank - span), myrank + span
            pages = sorted({1 + (r - 1) // PAGE_SIZE for r in (low, high)})
            rivals = []
            for pg in pages:
                for r, rid in players_fn(pg, scope, country):
                    if low <= r <= high and rid != pid:
                        rivals.append((r, rid))
                time.sleep(0.2)
            print(f"{name}: 自分{myrank}位 / ライバル{len(rivals)}人 ({low}-{high}位)")
            song_names: dict[str, tuple[str, str]] = {}
            mine = scores_fn(pid, mypages, song_names)
            beaten: dict[tuple[str, str, str], float] = {}
            untouched: set[tuple[str, str, str]] = set()
            for _, rid in rivals:
                for k, pp in scores_fn(rid, others, song_names).items():
                    if k in mine:
                        d = pp - mine[k]
                        if d >= ppmin and d > beaten.get(k, -1.0):
                            beaten[k] = d
                    else:
                        untouched.add(k)
                time.sleep(0.2)
            untouched -= set(beaten)
            sub = "WORLD" if scope == "global" else (country or "JP")
            base = (255, 90, 40) if site == "scoresaber" else (255, 170, 20)
            for suffix, keys, title in (
                ("", sorted(beaten, key=lambda k: -beaten[k]), f"{main} Challenge ({sub})"),
                ("_new", sorted(untouched), f"{main} Untouched ({sub})"),
            ):
                songs: dict[str, dict] = {}
                order: list[str] = []
                for h, chara, dname in keys:
                    if h not in songs:
                        sn, la = song_names.get(h, ("", ""))
                        songs[h] = {"songName": sn, "levelAuthorName": la,
                                    "hash": h, "levelid": f"custom_level_{h}",
                                    "difficulties": []}
                        order.append(h)
                    songs[h]["difficulties"].append({"characteristic": chara, "name": dname})
                if not order:
                    print(f"  {name}{suffix}: 該当なし")
                    continue
                data = {
                    "playlistTitle": title if not suffix else title,
                    "playlistAuthor": "bs-playlists",
                    "songs": [songs[h] for h in order],
                    "customData": {"syncURL": raw_url(name + suffix),
                                   "builtAt": now.isoformat(timespec="seconds")},
                }
                cover = make_challenge_cover(main, sub if not suffix else sub + " NEW", base)
                if cover:
                    data["imageString"] = cover
                if save(name + suffix, data, len(order), "challenge"):
                    ok += 1
        except Exception as e:
            print(f"  {name}: 生成をスキップ（既存ファイルを維持）: {e}", file=sys.stderr)
    return ok


# ---------- BeatSaver 人気譜面 ----------

def read_discover() -> list[tuple[str, int, str, int, str, dict]]:
    """discover.txt を読む。
    列: 出力名 / 期間(日) / 更新タイミング / 件数 / 表示ラベル / 追加条件(空白区切り)
    追加条件は -name で除外(false)、+name で必須(true)、name=値 でそのまま指定。"""
    if not DISCOVER_FILE.exists():
        return []
    items = []
    for line in DISCOVER_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        p = line.split()
        if len(p) < 5:
            print(f"  無視（書式不正）: {line}")
            continue
        params: dict[str, str] = {}
        for token in p[5:]:
            if token.startswith("-"):
                params[token[1:]] = "false"
            elif token.startswith("+"):
                params[token[1:]] = "true"
            elif "=" in token:
                k, v = token.split("=", 1)
                params[k] = v
        items.append((p[0], int(p[1]), p[2].lower(), int(p[3]), p[4], params))
    return items


def should_refresh(timing: str, exists: bool) -> bool:
    """更新タイミングに当たる日か。ファイルが無ければ初回として必ず作る。"""
    if not exists:
        return True
    now = datetime.now(JST)
    if timing == "monday":
        return now.weekday() == 0
    if timing in ("first", "first_day"):
        return now.day == 1
    if timing in ("jan1", "yearly"):
        return now.month == 1 and now.day == 1
    if timing == "always":
        return True
    return False


def make_discover_cover(label: str, sub: str) -> str | None:
    return make_challenge_cover(label, sub, (120, 220, 90))


def build_discover() -> int:
    ok = 0
    for name, days, timing, count, label, params in read_discover():
        dst = OUT_DIR / f"{name}.bplist"
        if not should_refresh(timing, dst.exists()):
            print(f"  {name}: 更新日ではないので据え置き")
            continue
        try:
            since = (datetime.now(JST) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
            songs: list[dict] = []
            seen: set[str] = set()
            page = 0
            while len(songs) < count and page < 10:
                q = {"sortOrder": "Rating", "from": since, **params}
                url = BS_SEARCH_URL.format(page=page) + "?" + urllib.parse.urlencode(q)
                data = json.loads(fetch(url).decode("utf-8"))
                docs = data.get("docs") or []
                if not docs:
                    break
                for d in docs:
                    vers = d.get("versions") or []
                    if not vers:
                        continue
                    h = (vers[0].get("hash") or "").strip().lower()
                    if not h or h in seen:
                        continue
                    seen.add(h)
                    songs.append({
                        "hash": h,
                        "levelid": f"custom_level_{h}",
                        "songName": str(d.get("name") or ""),
                        "levelAuthorName": str((d.get("uploader") or {}).get("name") or ""),
                    })
                    if len(songs) >= count:
                        break
                page += 1
                time.sleep(0.3)
            if not songs:
                raise ValueError("該当する譜面が無かった")
            data = {
                "playlistTitle": f"BeatSaver Top {label}",
                "playlistAuthor": "bs-playlists",
                "songs": songs,
                "customData": {"syncURL": raw_url(name)},
            }
            cover = make_discover_cover("TOP", label.upper())
            if cover:
                data["imageString"] = cover
            if save(name, data, len(songs), "discover"):
                ok += 1
        except Exception as e:
            kept = "（既存ファイルを維持）" if dst.exists() else "（ファイルなし）"
            print(f"  {name}: 生成をスキップ {kept} {e}", file=sys.stderr)
    return ok


# ---------- 一覧ページ ----------

def build_index() -> None:
    DOCS_DIR.mkdir(exist_ok=True)
    groups: dict[str, list[Path]] = {"練習リスト": [], "チャレンジ": [], "BeatSaver人気": [],
                                     "JBSL（開催中）": [], "ScoreSaber": [], "BeatLeader": [],
                                     "その他": []}
    for f in sorted(OUT_DIR.glob("*.bplist")):
        if f.stem.startswith("top_"):
            groups["BeatSaver人気"].append(f)
        elif f.stem.startswith("challenge_"):
            groups["チャレンジ"].append(f)
        elif f.stem.startswith("practice_"):
            groups["練習リスト"].append(f)
        elif f.stem.startswith("jbsl_"):
            groups["JBSL（開催中）"].append(f)
        elif f.stem.startswith("bl_"):
            groups["BeatLeader"].append(f)
        elif f.stem.startswith("ranked_"):
            groups["ScoreSaber"].append(f)
        else:
            groups["その他"].append(f)
    now = datetime.now(JST).strftime("%Y-%m-%d %H:%M JST")
    parts = [
        "<!doctype html><html lang='ja'><head><meta charset='utf-8'>",
        "<meta name='viewport' content='width=device-width,initial-scale=1'>",
        "<title>bs-playlists</title>",
        "<style>body{font-family:sans-serif;background:#14141f;color:#eee;margin:1em;}",
        "h2{border-bottom:1px solid #555;padding-bottom:4px;}",
        "li{margin:6px 0;} a{color:#8cf;} .dl{margin-left:0.8em;font-size:0.9em;}",
        "p.note{color:#aaa;font-size:0.9em;}</style></head><body>",
        f"<h1>bs-playlists</h1><p class='note'>最終生成: {now}。",
        "「インストール」はワンクリック対応環境用、効かない場合は「DL」で保存してください。</p>",
    ]
    for group, files in groups.items():
        if not files:
            continue
        parts.append(f"<h2>{html_mod.escape(group)}</h2><ul>")
        for f in files:
            try:
                title = json.loads(f.read_text(encoding="utf-8")).get("playlistTitle") or f.stem
            except Exception:
                title = f.stem
            url = raw_url(f.stem)
            parts.append(
                f"<li><a href='bsplaylist://playlist/{url}'>{html_mod.escape(str(title))}</a>"
                f"<a class='dl' href='{url}' download>[DL]</a></li>"
            )
        parts.append("</ul>")
    parts.append("</body></html>")
    (DOCS_DIR / "index.html").write_text("\n".join(parts), encoding="utf-8")
    print("一覧ページ生成: docs/index.html")


# ---------- main ----------

def run_practice() -> int:
    """練習リスト（ScoreSaber / BeatLeader の自己記録と突き合わせ）だけを作り直す。"""
    cfgs = read_practice()
    if cfgs:
        need = {site for _, _, _, _, site in cfgs}
        ss_id = os.environ.get("SCORESABER_ID", "").strip()
        bl_id = os.environ.get("BEATLEADER_ID", "").strip() or ss_id
        scores_by_site: dict[str, dict] = {}
        for site, pid, fn in (("scoresaber", ss_id, fetch_my_scores),
                              ("beatleader", bl_id, fetch_my_scores_bl)):
            if site not in need:
                continue
            if not pid:
                print(f"{site} のID未設定のため該当の練習リストはスキップ", file=sys.stderr)
                continue
            try:
                scores_by_site[site] = fn(pid)
            except Exception as e:
                print(f"{site} の記録取得に失敗（該当リストは既存を維持）: {e}", file=sys.stderr)
        if scores_by_site:
            if os.environ.get("AUTO_RAISE") == "1" and auto_raise(scores_by_site):
                ok = build_practice(scores_by_site)
                build_index()                         # 一覧ページのリスト名も新しい基準に合わせる
                return ok
            return build_practice(scores_by_site)
    return 0


def main() -> int:
    OUT_DIR.mkdir(exist_ok=True)
    # 毎時の実行は練習リストだけ。他のリストは元の頻度（1日4回）で十分なので触らない。
    if os.environ.get("PRACTICE_ONLY") == "1":
        print("PRACTICE_ONLY=1: 練習リストだけを更新")
        ok = run_practice()
        print(f"完了: 成功 {ok}")
        return 0 if ok else 1
    ok = fail = 0
    # 定常ソース
    for name, url in read_sources():
        try:
            data = json.loads(fetch(url).decode("utf-8-sig"))
            before = len(data.get("songs", []))
            if save(name, normalize(data, name), before, "sources"):
                ok += 1
            else:
                fail += 1
        except Exception as e:
            fail += 1
            dst = OUT_DIR / f"{name}.bplist"
            kept = "（既存ファイルを維持）" if dst.exists() else "（ファイルなし）"
            print(f"失敗: {name} {kept} {e}", file=sys.stderr)
    # JBSL
    jbsl, discovered = discover_jbsl()
    for name, data, before in jbsl:
        if save(name, data, before, "jbsl"):
            ok += 1
        else:
            fail += 1
    for name, data, before in fill_slots(jbsl):
        if save(name, data, before, "jbsl-slot"):
            ok += 1
        else:
            fail += 1
    if discovered:
        archive_ended({name for name, _, _ in jbsl})
    ok += run_practice()
    ok += build_challenge()
    ok += build_discover()
    # 設定に無くなった古い出力を退避してから一覧を作る（index に幽霊が残らないように）
    expected = {n for n, _ in read_sources()}
    expected |= {c[0] for c in read_practice()}
    for c in read_challenge():
        expected |= {c[0], c[0] + "_new"}
    expected |= {d[0] for d in read_discover()}
    expected |= set(JBSL_SLOTS)
    sweep_orphans(expected)
    build_index()
    print(f"完了: 成功 {ok} / 失敗 {fail}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
