"""
水門 推奨通知・承認システム(プロトタイプ)

流れ:
  センサー計測 → ルールで判断 → LINEに推奨通知(承認/見送りボタン)
  → 承認されたらサーボで水門を開ける → 一定時間後に自動で閉じる
  → すべての推奨と農家の応答をSQLiteに記録(将来のAI学習データ)
"""
import glob
import json
import logging
import os
import random
import re
import sqlite3
import threading
import time
from datetime import datetime, timedelta
from urllib.parse import parse_qs

from dotenv import load_dotenv
from flask import Flask, abort, jsonify, request
from linebot.v3 import WebhookHandler
from linebot.v3.exceptions import InvalidSignatureError
from linebot.v3.messaging import (
    ApiClient, ButtonsTemplate, Configuration, MessagingApi, PostbackAction,
    PushMessageRequest, ReplyMessageRequest, TemplateMessage, TextMessage,
)
from linebot.v3.webhooks import (
    FollowEvent, MessageEvent, PostbackEvent, TextMessageContent,
)

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("gate")

# ---------- 設定(.env で変更可能) ----------
CHANNEL_SECRET = os.environ["LINE_CHANNEL_SECRET"]
ACCESS_TOKEN = os.environ["LINE_CHANNEL_ACCESS_TOKEN"]
ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "")
if not ADMIN_TOKEN or ADMIN_TOKEN == "change-me":
    # 管理用URL(/status, /test-notify)を推測されやすい値で公開しないため、未設定なら起動しない
    raise SystemExit("ADMIN_TOKEN が設定されていません。env.sh に ADMIN_TOKEN=<長いランダムな文字列> を書いてください")

CHECK_INTERVAL_SEC = int(os.getenv("CHECK_INTERVAL_SEC", "60"))       # 計測間隔
WATER_LEVEL_LOW_CM = float(os.getenv("WATER_LEVEL_LOW_CM", "3.0"))    # 給水を推奨する水位
RECOMMEND_COOLDOWN_MIN = int(os.getenv("RECOMMEND_COOLDOWN_MIN", "30"))  # 通知の最短間隔
PENDING_EXPIRE_MIN = int(os.getenv("PENDING_EXPIRE_MIN", "30"))       # 応答がない推奨の有効期限
GATE_OPEN_SEC = int(os.getenv("GATE_OPEN_SEC", "10"))                 # 承認後に開けておく秒数
SERVO_PIN = int(os.getenv("SERVO_PIN", "18"))
DB_PATH = os.getenv("DB_PATH", "gate.db")
USER_FILE = os.getenv("USER_FILE", "line_user.json")

configuration = Configuration(access_token=ACCESS_TOKEN)
handler = WebhookHandler(CHANNEL_SECRET)
app = Flask(__name__)
db_lock = threading.Lock()


# ---------- 水門(サーボ) ----------
class Gate:
    """フェイルセーフ: 起動時と異常時は必ず「閉」に戻す"""

    def __init__(self, pin):
        self.lock = threading.Lock()
        self.is_open = False
        self.servo = None
        try:
            from gpiozero import AngularServo
            self.servo = AngularServo(pin, min_angle=0, max_angle=90,
                                      min_pulse_width=0.0005, max_pulse_width=0.0025)
        except Exception as e:  # PCでの動作確認用
            log.warning("サーボを初期化できないためシミュレーションで動作します: %s", e)
        self.close()

    def _move(self, angle):
        if self.servo:
            self.servo.angle = angle
            time.sleep(0.6)
            self.servo.detach()  # 停止中の振動(ジッター)を防ぐ
        log.info("水門 -> %s", "開" if angle > 0 else "閉")

    def open_for(self, seconds):
        with self.lock:
            self._move(90)
            self.is_open = True
        threading.Timer(seconds, self.close).start()

    def close(self):
        with self.lock:
            try:
                self._move(0)
            finally:
                self.is_open = False


# ---------- センサー ----------
def read_water_temp():
    """DS18B20(1-Wire)から水温を読む。未接続なら None"""
    paths = glob.glob("/sys/bus/w1/devices/28-*/w1_slave")
    if not paths:
        return None
    try:
        with open(paths[0]) as f:
            lines = f.read().splitlines()
        if not lines[0].strip().endswith("YES"):
            return None
        m = re.search(r"t=(-?\d+)", lines[1])
        return round(int(m.group(1)) / 1000, 1) if m else None
    except Exception:
        log.exception("水温の読み取りに失敗")
        return None


_sim_level = 5.0


SENSOR_EMPTY_CM = float(os.getenv("SENSOR_EMPTY_CM", "38.0"))  # 空のトレーの底までの距離
USE_WATER_SENSOR = os.getenv("WATER_SENSOR", "1") == "1"         # 0にするとシミュレーション
_dist_sensor = None


def read_water_level():
    """水位センサー(AJ-SR04M)で水位を測る。5回測った真ん中の値を使う。
    読めないときは None を返す(誤って給水の推奨を出さないため)。"""
    global _sim_level, _dist_sensor
    if not USE_WATER_SENSOR:
        _sim_level = max(0.0, _sim_level - random.uniform(0.0, 0.6))
        return round(_sim_level, 1)
    import time as _t
    try:
        if _dist_sensor is None:
            from gpiozero import DistanceSensor
            _dist_sensor = DistanceSensor(echo=24, trigger=23, max_distance=2.0)
        vals = []
        for _ in range(5):
            d = _dist_sensor.distance * 100
            if d < 199:
                vals.append(d)
            _t.sleep(0.1)
        if len(vals) < 3:
            log.warning("水位センサーの値が読めませんでした")
            return None
        vals.sort()
        dist = vals[len(vals) // 2]
        return round(max(0.0, SENSOR_EMPTY_CM - dist), 1)
    except Exception:
        log.exception("水位センサーの読み取りに失敗")
        return None


def refill_sim():
    global _sim_level
    _sim_level = 6.0


# ---------- 判断ルール(ヒアリング結果で差し替える部分) ----------
def decide(level, temp):
    if level is not None and level < WATER_LEVEL_LOW_CM:
        return "open", f"水位{level}cmが基準{WATER_LEVEL_LOW_CM}cmを下回った"
    # TODO: 水温による判断(冷水・猛暑時の深水など)をここに追加
    return None, None


# ---------- データベース ----------
def db():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db_lock, db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS sensor_log(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT, water_level_cm REAL, water_temp_c REAL);
        CREATE TABLE IF NOT EXISTS recommendations(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT, water_level_cm REAL, water_temp_c REAL,
            action TEXT, reason TEXT,
            status TEXT,              -- pending / approved / rejected / expired
            responded_at TEXT, response_sec REAL);
        """)


def now():
    return datetime.now().isoformat(timespec="seconds")


def expire_old():
    limit = (datetime.now() - timedelta(minutes=PENDING_EXPIRE_MIN)).isoformat(timespec="seconds")
    with db_lock, db() as c:
        c.execute("UPDATE recommendations SET status='expired' "
                  "WHERE status='pending' AND created_at < ?", (limit,))


def has_pending():
    with db_lock, db() as c:
        return c.execute("SELECT 1 FROM recommendations WHERE status='pending'").fetchone() is not None


def in_cooldown():
    limit = (datetime.now() - timedelta(minutes=RECOMMEND_COOLDOWN_MIN)).isoformat(timespec="seconds")
    with db_lock, db() as c:
        return c.execute("SELECT 1 FROM recommendations WHERE created_at > ?", (limit,)).fetchone() is not None


# ---------- LINE ----------
def save_user(user_id):
    with open(USER_FILE, "w") as f:
        json.dump({"user_id": user_id}, f)
    log.info("通知先ユーザーを登録しました")


def load_user():
    try:
        with open(USER_FILE) as f:
            return json.load(f)["user_id"]
    except Exception:
        return None


def reply_text(token, text):
    with ApiClient(configuration) as client:
        MessagingApi(client).reply_message(
            ReplyMessageRequest(reply_token=token, messages=[TextMessage(text=text)]))


def send_recommendation(rec_id, level, temp):
    user_id = load_user()
    if not user_id:
        log.warning("通知先が未登録です。LINEで公式アカウントを友だち追加してください")
        return False
    temp_txt = f"{temp}℃" if temp is not None else "未計測"
    text = f"水位{level}cm(基準{WATER_LEVEL_LOW_CM}cm)\n水温{temp_txt}\n水門を開けますか?"
    msg = TemplateMessage(
        alt_text="給水の推奨が届きました",
        template=ButtonsTemplate(
            title="給水の推奨",
            text=text[:60],  # タイトル付きボタンテンプレートの本文は60文字まで
            actions=[
                PostbackAction(label="承認(開ける)", data=f"rec={rec_id}&ans=approve", display_text="承認"),
                PostbackAction(label="見送る", data=f"rec={rec_id}&ans=reject", display_text="見送り"),
            ],
        ),
    )
    with ApiClient(configuration) as client:
        MessagingApi(client).push_message(PushMessageRequest(to=user_id, messages=[msg]))
    log.info("推奨 #%s を送信", rec_id)
    return True


# ---------- 監視ループ ----------
def check_once(force=False):
    expire_old()
    level, temp = read_water_level(), read_water_temp()
    with db_lock, db() as c:
        c.execute("INSERT INTO sensor_log(ts, water_level_cm, water_temp_c) VALUES(?,?,?)",
                  (now(), level, temp))
    check_drop(level)
    action, reason = decide(level, temp)
    if force and not action:
        action, reason = "open", "テスト通知"
    if not action or has_pending() or (not force and in_cooldown()):
        return None
    with db_lock, db() as c:
        cur = c.execute(
            "INSERT INTO recommendations(created_at, water_level_cm, water_temp_c, action, reason, status) "
            "VALUES(?,?,?,?,?, 'pending')", (now(), level, temp, action, reason))
        rec_id = cur.lastrowid
    try:
        sent = send_recommendation(rec_id, level, temp)
    except Exception:
        log.exception("LINE送信に失敗")
        sent = False
    if not sent:  # 送れなかった推奨が「応答待ち」のまま残らないようにする
        with db_lock, db() as c:
            c.execute("UPDATE recommendations SET status='unsent' WHERE id=?", (rec_id,))
    return rec_id


def monitor_loop():
    while True:
        try:
            check_once()
        except Exception:
            log.exception("監視ループでエラー(継続します)")
        time.sleep(CHECK_INTERVAL_SEC)


# ---------- 開門後の確認・水位低下の知らせ ----------
AFTER_CHECK_SEC = int(os.getenv("AFTER_CHECK_SEC", "20"))   # 閉じてから測り直すまでの秒数
RISE_MIN_CM = float(os.getenv("RISE_MIN_CM", "0.5"))        # これ未満なら「上がっていない」
DROP_ALERT_CM = float(os.getenv("DROP_ALERT_CM", "2.0"))    # この幅で下がったら知らせる
DROP_WINDOW_MIN = int(os.getenv("DROP_WINDOW_MIN", "30"))   # 何分間の変化を見るか
_level_hist = []
_last_drop_alert = [0.0]


def push_text(text):
    import json, urllib.request
    uid = load_user()
    if not uid:
        log.warning("通知先が未登録のため送れません: %s", text)
        return
    body = json.dumps({"to": uid, "messages": [{"type": "text", "text": text}]}).encode()
    req = urllib.request.Request(
        "https://api.line.me/v2/bot/message/push", data=body,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {ACCESS_TOKEN}"})
    try:
        urllib.request.urlopen(req, timeout=10).read()
    except Exception:
        log.exception("LINEへの通知に失敗")


def start_after_check(before):
    def run():
        after = read_water_level()
        if before is None or after is None:
            push_text("水門を閉じました。水位センサーの値が読めなかったため、結果を確かめられませんでした。")
            return
        rise = round(after - before, 1)
        log.info("開門後の確認: %s -> %s (%+.1fcm)", before, after, rise)
        if rise >= RISE_MIN_CM:
            push_text(f"水門を閉じました。\n水位が {before}cm → {after}cm になりました（+{rise}cm）。")
        else:
            push_text(f"⚠ 水門を開けましたが、水位がほとんど上がっていません（{before}cm → {after}cm）。\n"
                      "水路が詰まっているか、水が来ていない可能性があります。水路を確認してください。")
    threading.Timer(GATE_OPEN_SEC + AFTER_CHECK_SEC, run).start()


def check_drop(level):
    import time as _t
    if level is None:
        return
    t = _t.time()
    _level_hist.append((t, level))
    while _level_hist and t - _level_hist[0][0] > DROP_WINDOW_MIN * 60:
        _level_hist.pop(0)
    top = max(l for _, l in _level_hist)
    if top - level >= DROP_ALERT_CM and t - _last_drop_alert[0] > DROP_WINDOW_MIN * 60 and not gate.is_open:
        _last_drop_alert[0] = t
        push_text(f"⚠ 水位が下がっています（直近{DROP_WINDOW_MIN}分で {top}cm → {level}cm）。\n"
                  "畦の穴や水漏れがないか確認してください。")


# ---------- Webhook ----------
@app.route("/callback", methods=["POST"])
def callback():
    signature = request.headers.get("X-Line-Signature", "")
    try:
        handler.handle(request.get_data(as_text=True), signature)
    except InvalidSignatureError:
        abort(400)
    return "OK"


@handler.add(FollowEvent)
def on_follow(event):
    save_user(event.source.user_id)
    reply_text(event.reply_token, "登録しました。水位が下がると給水の推奨をお送りします。\n「状態」と送ると現在の値を返します。")


@handler.add(MessageEvent, message=TextMessageContent)
def on_message(event):
    import time as _t; log.info("LINEからの受信遅れ %.1f秒 (%s)", _t.time() - event.timestamp / 1000, type(event).__name__)
    if not load_user():
        save_user(event.source.user_id)
    msg = event.message.text.strip()
    if msg == "状態":
        with db_lock, db() as c:
            row = c.execute("SELECT * FROM sensor_log ORDER BY id DESC LIMIT 1").fetchone()
        if row:
            temp = row['water_temp_c']
            temp_text = "未計測" if temp is None else f"{temp}℃"
            text = (f"最終計測 {row['ts']}\n水位 {row['water_level_cm']}cm\n"
                    f"水温 {temp_text}\n水門 {'開' if gate.is_open else '閉'}")
        else:
            text = "まだ計測データがありません"
        reply_text(event.reply_token, text)
    elif msg == "テスト":
        rec_id = check_once(force=True)
        if rec_id is None:
            reply_text(event.reply_token, "返事待ちの推奨があるため、新しい推奨は出せません。前の通知のボタンを押してください。")
    elif msg in ("シャットダウン", "シャットダウン実行"):
        import time as _t, threading, subprocess
        if event.source.user_id not in str(load_user()):
            return
        if _t.time() - event.timestamp / 1000 > 60:
            log.warning("古いシャットダウン命令を無視しました")
            return
        st = globals().setdefault("_SHUTDOWN_STATE", {"t": 0.0})
        if msg == "シャットダウン":
            st["t"] = _t.time()
            reply_text(event.reply_token, "本当にPiの電源を切りますか？\n60秒以内に「シャットダウン実行」と送ると、シャットダウンします。")
        elif _t.time() - st["t"] <= 60:
            st["t"] = 0.0
            reply_text(event.reply_token, "シャットダウンします。1分ほど待って、緑のランプが消えたら電源ケーブルを抜いてください。")
            log.warning("LINEからシャットダウンの指示")
            try:
                gate.close()
            except Exception:
                log.exception("水門を閉じられませんでした")
            threading.Timer(5, lambda: subprocess.run(["sudo", "-n", "/usr/sbin/shutdown", "-h", "now"])).start()
        else:
            reply_text(event.reply_token, "先に「シャットダウン」と送ってください。")


STATUS_LABEL = {"approved": "承認済み", "rejected": "見送り済み", "expired": "期限切れ"}


@handler.add(PostbackEvent)
def on_postback(event):
    import time as _t; log.info("LINEからの受信遅れ %.1f秒 (%s)", _t.time() - event.timestamp / 1000, type(event).__name__)
    q = parse_qs(event.postback.data)
    try:
        rec_id, ans = int(q["rec"][0]), q["ans"][0]
    except (KeyError, ValueError):
        return
    with db_lock, db() as c:
        row = c.execute("SELECT status, created_at FROM recommendations WHERE id=?", (rec_id,)).fetchone()
        if row is None:
            reply_text(event.reply_token, "該当する推奨が見つかりません")
            return
        if row["status"] != "pending":
            reply_text(event.reply_token, f"この推奨はすでに{STATUS_LABEL.get(row['status'], row['status'])}です")
            return
        status = "approved" if ans == "approve" else "rejected"
        response_sec = (datetime.now() - datetime.fromisoformat(row["created_at"])).total_seconds()
        c.execute("UPDATE recommendations SET status=?, responded_at=?, response_sec=? WHERE id=?",
                  (status, now(), response_sec, rec_id))
    if status == "approved":
        before = read_water_level()
        gate.open_for(GATE_OPEN_SEC)
        refill_sim()
        reply_text(event.reply_token, f"水門を開けました。{GATE_OPEN_SEC}秒後に自動で閉じます。\n閉じたあとに水位を確かめて、結果をお知らせします。")
        start_after_check(before)
    else:
        reply_text(event.reply_token, "見送りました。判断を記録しました。")


# ---------- 管理用(デモ・確認用) ----------
def require_admin():
    if request.args.get("token") != ADMIN_TOKEN:
        abort(403)


@app.route("/test-notify", methods=["POST"])
def test_notify():
    require_admin()
    return jsonify({"recommendation_id": check_once(force=True)})


@app.route("/status")
def status():
    require_admin()
    with db_lock, db() as c:
        sensor = c.execute("SELECT * FROM sensor_log ORDER BY id DESC LIMIT 1").fetchone()
        recs = c.execute("SELECT * FROM recommendations ORDER BY id DESC LIMIT 20").fetchall()
    return jsonify({
        "gate_open": gate.is_open,
        "latest_sensor": dict(sensor) if sensor else None,
        "recommendations": [dict(r) for r in recs],
    })


gate = Gate(SERVO_PIN)

if __name__ == "__main__":
    init_db()
    threading.Thread(target=monitor_loop, daemon=True).start()
    app.run(host="127.0.0.1", port=int(os.getenv("PORT", "5000")), threaded=True)
