import os
import json
import psycopg2
import random
from urllib.parse import quote
from datetime import datetime
from zoneinfo import ZoneInfo
from dotenv import load_dotenv
from collections import defaultdict
from flask import Flask, render_template, redirect, url_for, request, session, flash
from flask_socketio import SocketIO, emit, join_room, leave_room
from werkzeug.security import generate_password_hash, check_password_hash

load_dotenv() # 讀取本機 

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", os.urandom(24).hex())
socketio = SocketIO(app, async_mode='threading', cors_allowed_origins="*")

sid_to_room = {}   # { socket_id: room_name }
sid_to_user = {}   # { socket_id: username }

TAIWAN_TZ = ZoneInfo("Asia/Taipei")
Database_URL = os.environ.get("DATABASE_URL")

def get_db_connection():
    if not Database_URL:
        raise RuntimeError("尚未設定 DATABASE_URL 環境變數，請檢查 .env 或部署平台設定")
    print("連線至 Supabase (PostgreSQL)")
    return psycopg2.connect(Database_URL, sslmode='require')

# 資料庫初始化
def init_db():
    conn = get_db_connection()
    try:
        with conn:
            with conn.cursor() as cursor:
                cursor.execute('''CREATE TABLE IF NOT EXISTS users (
                    id SERIAL PRIMARY KEY,
                    username TEXT UNIQUE,
                    password TEXT)''')
                cursor.execute('''CREATE TABLE IF NOT EXISTS records (
                    id SERIAL PRIMARY KEY,
                    username TEXT,
                    action TEXT,
                    count INTEGER,
                    duration_data TEXT,
                    date TIMESTAMP DEFAULT CURRENT_TIMESTAMP)''')
                cursor.execute('''CREATE INDEX IF NOT EXISTS idx_records_username ON records(username)''')
    finally:
        conn.close()
init_db()

@app.route('/')
def index():
    if 'user' not in session:
        return redirect(url_for('login_page'))
    username = session['user']

    conn = get_db_connection()
    cursor = conn.cursor()
    # 讀取復健紀錄
    cursor.execute(f"""
        SELECT to_char(date, 'MM-DD HH24:MI'), action, count, duration_data
        FROM records
        WHERE username=%s
        ORDER BY date ASC
    """, (username,))    
    rows = cursor.fetchall()
    conn.close()

    time_labels = []
    left_count_values = []
    right_count_values = []
    current_left_durations = []
    current_right_durations = []

    for r in rows:
        time_str, act, cnt, dur_str = r
        time_labels.append(time_str)

        #上方長條圖：同一天的左腳、右腳次數分別累加(預設為右腳）
        if act == 'leg_raise_left':
            left_count_values.append(cnt)
            right_count_values.append(None)
        else:
            left_count_values.append(None)
            right_count_values.append(cnt)

        #下方折線圖：只保留最新一天（當前）的左腳與右腳維持秒數
        if dur_str:
            try:
                parsed_dur = json.loads(dur_str)
                if act == 'leg_raise_left':
                    current_left_durations = parsed_dur
                else:
                    current_right_durations = parsed_dur
            except Exception:
                pass

    return render_template(
        'index.html',
        username=username,
        time_labels=time_labels,
        left_count_values=left_count_values,
        right_count_values=right_count_values,
        current_left_durations=current_left_durations,
        current_right_durations=current_right_durations
    )

@app.route('/login_page')
def login_page():
    return render_template('login.html')

@app.route('/login', methods=['POST'])
def login():
    username = request.form.get('username')
    password = request.form.get('password') 
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM users WHERE username=%s", (username,))
    user = cursor.fetchone()
    conn.close()
    if user and check_password_hash(user[2], password):
        session['user'] = username
        return redirect(url_for('index'))
    else:
        flash('帳號或密碼錯誤，請再確認一次!', 'error')
        return redirect(url_for('login_page'))

@app.route('/register_page')
def register_page():
    return render_template('register.html')


@app.route('/register', methods=['POST'])
def register():
    username = (request.form.get('username') or '').strip()
    password = request.form.get('password') or ''
    if not username or not password:
        flash("帳號與密碼不能為空喔！", "warning")
        return redirect(url_for('register_page'))

    hash_password = generate_password_hash(password)
    conn = get_db_connection()
    try:
        with conn:
            with conn.cursor() as cursor:
                cursor.execute("SELECT 1 FROM users WHERE username=%s", (username,))
                if cursor.fetchone():
                    flash("這個帳號已經有人用了，換一個試試看？", "danger")
                    return redirect(url_for('register_page'))

                cursor.execute(
                    "INSERT INTO users (username, password) VALUES (%s, %s)",
                    (username, hash_password)
                )
        flash("註冊成功！現在您可以點擊下方返回登入了。", "success")
        return redirect(url_for('register_page'))
    except Exception as e:
        # 記錄完整錯誤
        app.logger.exception("註冊失敗")
        flash("註冊失敗，請稍後重試。", "danger")
        return redirect(url_for('register_page'))
    finally:
        conn.close()

@app.route('/logout')
def logout():
    session.pop('user', None)
    return redirect(url_for('login_page'))

@socketio.on('connect')
def handle_connect():
    print(f"【系統】新連線建立: sid={request.sid}")

@socketio.on('disconnect')
def handle_disconnect():
    sid = request.sid
    room = sid_to_room.pop(sid, None)
    username = sid_to_user.pop(sid, None)
    if room:
        # 通知房間內其他人，這個玩家已離線
        emit('opponent_left', room=room, include_self=False)
        print(f"【系統】使用者 [{username}] (sid={sid}) 已斷線，離開房間: {room}")


# 創建房間
@socketio.on('create_room')
def handle_create_room(data):
    room = str(data.get('room', '')).strip()
    if not room:
        return
    sid = request.sid
    join_room(room)
    sid_to_room[sid] = room
    sid_to_user[sid] = session.get('user')
    print(f"【系統】[{session.get('user')}] 創建並進入房間: {room} (sid={sid})")
    emit('room_created', {'room': room}, to=sid)

@socketio.on('join_room')
def handle_join_room(data):
    room = str(data.get('room', '')).strip()
    # 檢查目前命名空間 '/' 下是否存在該房間
    existing_rooms = socketio.server.manager.rooms.get('/', {})
    
    if room not in existing_rooms or len(existing_rooms[room]) == 0:
        emit('join_error', {'message': f'找不到房號 {room}，請確認後重新輸入！'})
        return

    if len(existing_rooms[room]) >= 2:
        emit('join_error', {'message': f'房號 {room} 已經滿人囉！'})
        return

    join_room(room)

    # 通知自己加入成功
    emit('room_joined', {'room': room})
    # 通知房間內其他人（房主），有對手加入了，可以開始 WebRTC 連線
    emit('opponent_joined', {'room': room}, room=room, include_self=False)

@socketio.on('signal')
def handle_signal(data):
    room = data.get('room')
    if not room:
        return
    emit('signal', data, room=room, include_self=False)

# 接收前端算好的分數與狀態，並同步給房間內的對手
@socketio.on('sync_score_status')
def handle_sync_score_status(data):
    room = data.get('room')
    if not room:
        return
    emit('update_opponent_view', {
        'score': data.get('score'),
        'stage': data.get('stage')
    }, room=room, include_self=False)

@socketio.on('update_view')
def handle_update_view(data):
    room = data.get('room')
    if not room:
        return
    emit('update_opponent_view', {
        'stage': data.get('stage')
    }, room=room, include_self=False)
     
@socketio.on('sync_pinball_result')
def handle_sync_pinball_result(data):
    room = data.get('room')
    if room:
        # 轉發給同房間的另一位玩家
        emit('opponent_pinball_result', {
            'pinball_score': data.get('pinball_score'),
            'slot_counts': data.get('slot_counts')
        }, to=room, include_self=False)

# 儲存復健紀錄
@socketio.on('save_rehab_record')
def handle_save_record(data):
    username = session.get('user')
    if not username or not data:
        return

    foot = data.get('foot', 'right')
    count = data.get('count', 0)
    durations = data.get('durations', [])
    action_name = 'leg_raise_left' if foot == 'left' else 'leg_raise_right'

    if count > 0:
        conn = get_db_connection()
        cursor = conn.cursor()
        try:
            json_durations = json.dumps(durations)
            # 使用伺服器本地時間
            now_local = datetime.now(TAIWAN_TZ).strftime("%Y-%m-%d %H:%M:%S")
            cursor.execute(
                "INSERT INTO records (username, action, count, duration_data, date) VALUES (%s, %s, %s, %s, %s)",
                (username, action_name, count, json_durations, now_local)
            )
            conn.commit()
            foot_zh = "左腳" if foot == 'left' else "右腳"
            print(f"--- 資料庫存檔成功： [{username}] 完成{foot_zh}直抬腿 {count} 次 ---")
            emit('response_save_success', {'saved': True})
        except Exception as e:
            conn.rollback()
            print(f"資料庫寫入失敗: {e}")
        finally:
            conn.close()

if __name__ == '__main__':
    port = int(os.environ.get("PORT", 5000))
    socketio.run(app, host="0.0.0.0", port=port, debug=False, allow_unsafe_werkzeug=True)