import os, asyncio, logging, tkinter as tk
from tkinter import filedialog
from telethon import TelegramClient, functions, types, errors
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Request, HTTPException
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from contextlib import asynccontextmanager
from urllib.parse import urlparse
from dotenv import load_dotenv

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger("APP")
load_dotenv()

API_ID = int(os.getenv('API_ID', 0))
API_HASH = os.getenv('API_HASH', '')
GROUP_ID = int(os.getenv('GROUP_ID', 0))

client = TelegramClient("bot_session", API_ID, API_HASH)
scan_semaphore = asyncio.Semaphore(1) 
dl_semaphore = asyncio.Semaphore(3)
# Ограничения на очередь фоновых задач (активных и ожидающих семафор) и на размер результатов скана.
MAX_PENDING_TASKS_PER_CONN = int(os.getenv('MAX_PENDING_TASKS_PER_CONN', 1000))
MAX_PENDING_TASKS_GLOBAL = int(os.getenv('MAX_PENDING_TASKS_GLOBAL', 2000))
MAX_SCAN_RESULTS = int(os.getenv('MAX_SCAN_RESULTS', 5000))
GLOBAL_TASKS = set()

def get_track_info(msg):
    p, t = "Неизвестен", "Без названия"
    if msg.document:
        for attr in msg.document.attributes:
            if isinstance(attr, types.DocumentAttributeAudio):
                p = (attr.performer or "Неизвестен").strip()
                t = (attr.title or "Без названия").strip()
                return p, t
    if msg.file and msg.file.name: t = msg.file.name
    return p, t

STATIC_DIR = os.path.realpath("static")
DEFAULT_DOWNLOAD_ROOT = os.path.realpath(os.getenv('DOWNLOAD_ROOT') or os.path.join(os.path.expanduser("~"), "Downloads"))
# Корни, в которые разрешена запись: DOWNLOAD_ROOT и каталоги, выбранные через серверный диалог /api/select_folder.
APPROVED_DOWNLOAD_ROOTS = {DEFAULT_DOWNLOAD_ROOT}

def _is_within(child: str, parent: str) -> bool:
    try:
        return os.path.commonpath([child, parent]) == parent
    except ValueError:
        return False

def resolve_download_dir(base, safe_folder):
    """Возвращает канонический каталог назначения либо None, если он вне разрешенных корней."""
    if not isinstance(base, str) or not base.strip() or "\x00" in base:
        return None
    base_real = os.path.realpath(base)
    if base_real not in APPROVED_DOWNLOAD_ROOTS and not any(_is_within(base_real, r) for r in APPROVED_DOWNLOAD_ROOTS):
        return None
    target = os.path.realpath(os.path.join(base_real, safe_folder))
    if not any(_is_within(target, r) for r in APPROVED_DOWNLOAD_ROOTS):
        return None
    # Запись в каталог, раздаваемый по HTTP, запрещена.
    if _is_within(target, STATIC_DIR) or _is_within(STATIC_DIR, target):
        return None
    return target

@asynccontextmanager
async def lifespan(app: FastAPI):
    await client.connect()
    logger.info("БЭКЕНД ГОТОВ К РАБОТЕ")
    yield
    await client.disconnect()

app = FastAPI(lifespan=lifespan)
app.mount("/static", StaticFiles(directory="static"), name="static")

@app.get("/")
async def get_index(): return FileResponse('static/index_new.html')

folder_dialog_lock = asyncio.Lock()

def _ask_directory_blocking():
    root = tk.Tk()
    try:
        root.withdraw(); root.attributes('-topmost', True)
        return filedialog.askdirectory()
    finally:
        root.destroy()

@app.get("/api/select_folder")
async def select_folder(request: Request):
    # Проверка до любых операций с GUI: только локальный клиент, разрешенный Host и same-origin запрос.
    if not is_ws_request_allowed(request) or request.headers.get("sec-fetch-site", "same-origin") not in ("same-origin", "none"):
        logger.warning(f"select_folder отклонен: client={request.client}, origin={request.headers.get('origin')}")
        raise HTTPException(status_code=403, detail="Forbidden")
    # Одновременно допускается не более одного диалога.
    if folder_dialog_lock.locked():
        raise HTTPException(status_code=409, detail="Folder dialog already open")
    async with folder_dialog_lock:
        # Блокирующий Tk-диалог выполняется в отдельном потоке, чтобы не останавливать event loop.
        path = await asyncio.to_thread(_ask_directory_blocking)
    if path:
        # Каталог, явно выбранный пользователем в диалоге на сервере, становится разрешенным корнем загрузки.
        APPROVED_DOWNLOAD_ROOTS.add(os.path.realpath(path))
    return {"path": path}

async def scan_topic_task(websocket: WebSocket, tid: int):
    async with scan_semaphore:
        try:
            msgs = []
            async for m in client.iter_messages(GROUP_ID, reply_to=tid):
                if m.audio or m.voice or m.photo or (m.document and m.file and "image" in (m.file.mime_type or "")):
                    msgs.append(m)
                    if len(msgs) >= MAX_SCAN_RESULTS:
                        logger.warning(f"Скан темы {tid} ограничен {MAX_SCAN_RESULTS} результатами")
                        break
            
            total = len(msgs)
            if total == 0:
                await websocket.send_json({"type": "scan_done", "topic_id": tid})
                return

            for i, msg in enumerate(reversed(msgs)):
                p, t = get_track_info(msg)
                track_data = {
                    "id": msg.id, "type": "audio" if (msg.audio or msg.voice) else "image",
                    "p": p if (msg.audio or msg.voice) else "[ОБЛОЖКА]", "t": t,
                    "s": f"{msg.file.size / 1048576:.1f} МБ" if (msg.audio or msg.voice) else f"{msg.file.size / 1024:.1f} КБ"
                }
                await websocket.send_json({
                    "type": "entry", "topic_id": tid, "scan_percent": int(((i+1)/total)*100), 
                    "track": track_data, "total_found": total
                })
                if i % 5 == 0: await asyncio.sleep(0.01) # Даем WS продышаться
            await websocket.send_json({"type": "scan_done", "topic_id": tid})
        except Exception as e: logger.error(f"Ошибка скана: {e}")

async def download_task(websocket: WebSocket, data: dict):
    async with dl_semaphore:
        mid, tid = data['id'], data['topic_id']
        try:
            safe_folder = "".join([c for c in str(data['folder']) if c.isalnum() or c==' ']).strip()
            if not safe_folder:
                safe_folder = f"topic_{int(tid)}"
            target_dir = resolve_download_dir(data['path'], safe_folder)
            if target_dir is None:
                logger.warning(f"Загрузка отклонена: путь вне разрешенных каталогов: {data.get('path')!r}")
                return
            msg = await client.get_messages(GROUP_ID, ids=int(mid))
            p, t = get_track_info(msg)
            os.makedirs(target_dir, exist_ok=True)
            ext = msg.file.ext if msg.file.ext else (".mp3" if msg.audio else ".jpg")
            fname = f"{p} - {t}{ext}" if msg.audio else (msg.file.name or f"img_{mid}{ext}")
            fname = os.path.basename(fname.replace("\\", "_").replace("/", "_"))
            if fname in ("", ".", ".."):
                fname = f"file_{int(mid)}{ext}"
            
            async def cb(c, t_val):
                try: await websocket.send_json({"type": "dl_status", "id": mid, "progress": int((c/t_val)*100), "topic_id": tid})
                except: pass
            
            await client.download_media(msg, file=os.path.join(target_dir, fname), progress_callback=cb)
            await websocket.send_json({"type": "dl_done", "id": mid, "topic_id": tid})
        except Exception as e: logger.error(f"Ошибка загрузки: {e}")

LOOPBACK_CLIENTS = {"127.0.0.1", "::1", "::ffff:127.0.0.1"}
ALLOWED_HOSTS = {h.strip().lower() for h in os.getenv('ALLOWED_HOSTS', 'localhost,127.0.0.1,::1').split(',') if h.strip()}

def _host_without_port(netloc: str) -> str:
    netloc = (netloc or "").strip().lower()
    if netloc.startswith("["):
        return netloc[1:].split("]", 1)[0]
    return netloc.rsplit(":", 1)[0] if netloc.count(":") == 1 else netloc

def is_ws_request_allowed(websocket: WebSocket) -> bool:
    """Разрешает только локальных клиентов и same-origin запросы браузера."""
    client_host = websocket.client.host if websocket.client else None
    if client_host not in LOOPBACK_CLIENTS:
        return False
    host_header = websocket.headers.get("host", "")
    # Защита от DNS rebinding: Host должен быть из белого списка.
    if _host_without_port(host_header) not in ALLOWED_HOSTS:
        return False
    # Защита от cross-site WebSocket hijacking: Origin (если есть) должен совпадать с Host.
    origin = websocket.headers.get("origin")
    if origin is not None and urlparse(origin).netloc.lower() != host_header.strip().lower():
        return False
    return True

@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    # Авторизация до accept(): до этого момента никакие операции с Telegram не выполняются.
    if not is_ws_request_allowed(websocket):
        logger.warning(f"WebSocket отклонен: client={websocket.client}, origin={websocket.headers.get('origin')}")
        await websocket.close(code=1008)
        return
    await websocket.accept()
    conn_tasks = set()

    def spawn(coro):
        """Создает задачу только в пределах лимитов ожидающих/активных задач; иначе отклоняет."""
        if len(conn_tasks) >= MAX_PENDING_TASKS_PER_CONN or len(GLOBAL_TASKS) >= MAX_PENDING_TASKS_GLOBAL:
            coro.close()
            return False
        task = asyncio.create_task(coro)
        conn_tasks.add(task)
        GLOBAL_TASKS.add(task)
        def _done(t):
            conn_tasks.discard(t)
            GLOBAL_TASKS.discard(t)
        task.add_done_callback(_done)
        return True

    try:
        res = await client(functions.channels.GetForumTopicsRequest(channel=GROUP_ID, offset_date=0, offset_id=0, offset_topic=0, limit=100))
        ts = [{"id": t.id, "title": t.title} for t in res.topics if hasattr(t, 'title')]
        await websocket.send_json({"type": "init", "topics": ts})
        while True:
            d = await websocket.receive_json()
            if d['type'] == 'scan_topic': coro = scan_topic_task(websocket, int(d['topic_id']))
            elif d['type'] == 'download': coro = download_task(websocket, d)
            else: continue
            if not spawn(coro):
                logger.warning(f"Команда отклонена: превышен лимит очереди задач, client={websocket.client}")
                try: await websocket.send_json({"type": "error", "message": "too many pending tasks"})
                except Exception: pass
    except WebSocketDisconnect: pass
    finally:
        # При разрыве соединения все связанные фоновые задачи отменяются.
        for t in list(conn_tasks):
            t.cancel()
        if conn_tasks:
            await asyncio.gather(*list(conn_tasks), return_exceptions=True)

if __name__ == "__main__":
    import uvicorn, sys
    bind_host = (os.getenv('HOST') or '127.0.0.1').strip()
    bind_port = int(os.getenv('PORT', 8000))
    ssl_cert = os.getenv('SSL_CERTFILE') or None
    ssl_key = os.getenv('SSL_KEYFILE') or None
    if bool(ssl_cert) != bool(ssl_key):
        logger.error("Необходимо задать одновременно SSL_CERTFILE и SSL_KEYFILE")
        sys.exit(1)
    # Открытый HTTP/ws допускается только на loopback-интерфейсе; для остальных адресов обязателен TLS.
    if bind_host.lower() not in ("localhost", "127.0.0.1", "::1") and not ssl_cert:
        logger.error(f"Отказ от запуска на {bind_host!r} без TLS: задайте SSL_CERTFILE и SSL_KEYFILE либо HOST=localhost")
        sys.exit(1)
    uvicorn.run(app, host=bind_host, port=bind_port, ssl_certfile=ssl_cert, ssl_keyfile=ssl_key)