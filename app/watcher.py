"""监听频道视频:bot 多步表单确认 → user client copy 回原频道 → 入库。

user client 只负责监听频道和真正入库;bot client 负责预览、类型按钮、
文本输入和确认按钮。wizard 状态在内存里,重启后回到类型选择;
用户一旦确认,任务落盘 watcher_state.json,重启可续做。所有 TG 写操作都走
串行 prompt worker,所有 copy/下载/写盘都走 user client 的单串行 worker。
"""
import asyncio, json, os, re, time
from telethon import Button, events
from telethon.errors import FloodWaitError
from telethon.tl.types import ReplyInlineMarkup
from . import channel_registry, finder, library, prepare, state, strm
from .config import DATA_DIR

PENDING = "⏳ 入库中"
SUCCESS = "✅ 入库成功"
FAILED = "❌ 入库失败"
PREFIXES = (PENDING, SUCCESS, FAILED)
STATE_PATH = os.path.join(DATA_DIR, "watcher_state.json")
PENDING_TTL = 24 * 3600
MAX_PENDING = 200

TEXT_STEPS = ("await_title", "await_year", "await_episode")
EDIT_STEPS = {"title": "await_title", "year": "await_year", "ep": "await_episode"}

_queue = None
_worker = None
_sem = None
_queued = set()
_prompt_queue = None
_prompt_worker = None
_pending = {}
_reply_index = {}       # (prompt_chat_id, prompt_mid) -> (key, 期望的文本 step)


def _load_state():
    try:
        data = json.load(open(STATE_PATH, encoding="utf-8"))
    except Exception:
        data = {}
    if not isinstance(data, dict):
        data = {}
    data.setdefault("records", {})
    data.setdefault("generated", {})
    return data


def _save_state(data):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = STATE_PATH + ".tmp"
    json.dump(data, open(tmp, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    os.replace(tmp, STATE_PATH)


def _key(chat_id, mid):
    return "%s:%d" % (chat_id, mid)


def _get(key):
    return _load_state()["records"].get(key)


def _update(key, generated_mid=None, **fields):
    data = _load_state()
    rec = data["records"].get(key)
    if rec is None:
        return
    rec.update(fields)
    if generated_mid is not None:
        data["generated"][_key(rec["chat_id"], generated_mid)] = int(time.time())
    _save_state(data)


def _is_generated(chat_id, mid):
    return _key(chat_id, mid) in _load_state()["generated"]


def _pending_from_record(key, rec):
    now = int(time.time())
    ts = int(rec.get("ts") or now)
    return {
        "key": key,
        "chat_id": int(rec.get("chat_id") or 0),
        "original_mid": int(rec.get("original_mid") or 0),
        "alias": rec.get("alias"),
        "options": list(rec.get("options") or state.cfg.ingest_type_list()),
        "created_at": ts,
        "expires_at": int(rec.get("expires_at") or (ts + PENDING_TTL)),
        "prompt_chat_id": rec.get("prompt_chat_id"),
        "prompt_mid": rec.get("prompt_mid"),
        "state": "awaiting_confirm",
        # 输入提示的消息 id 不持久化;重启后从类型选择继续,按钮仍可用。
        "step": "await_type",
        "return_to": None,
        "media_type": rec.get("media_type") or "",
        "title": rec.get("title") or "",
        "year": rec.get("year"),
        "season": int(rec.get("season") or 1),
        "episode": int(rec.get("episode") or 1),
        "ep_default": bool(rec.get("ep_default", True)),
        "type_hint": rec.get("type_hint") or "",
        "prompts": {},
        "input_messages": [tuple(x) for x in rec.get("input_messages") or []],
    }


def _restore_pending():
    """恢复还没确认的条目;过期的直接标记 expired。"""
    data = _load_state()
    changed = False
    now = int(time.time())
    for key, rec in list(data["records"].items()):
        if rec.get("status") != "awaiting_type":
            continue
        expires = int(rec.get("expires_at") or (int(rec.get("ts") or now) + PENDING_TTL))
        if expires <= now:
            rec["status"] = "expired"
            changed = True
            _pending.pop(key, None)
            continue
        if key not in _pending:
            _pending[key] = _pending_from_record(key, rec)
    if changed:
        _save_state(data)


def _expire_pending(key):
    p = _pending.pop(key, None)
    _clear_reply_index(key)
    if not p:
        return
    data = _load_state()
    rec = data["records"].get(key)
    if rec and rec.get("status") == "awaiting_type":
        rec["status"] = "expired"
        _save_state(data)
    if p.get("prompt_mid"):
        _enqueue_prompt(("edit", p["prompt_chat_id"], p["prompt_mid"],
                         "该入库任务已过期,请重新转发视频"))


def _prune_pending():
    now = int(time.time())
    for key in [k for k, p in _pending.items()
                if p.get("state") == "awaiting_confirm" and p.get("expires_at", 0) <= now]:
        _expire_pending(key)
    if len(_pending) > MAX_PENDING:
        old = sorted(_pending, key=lambda k: _pending[k].get("created_at", 0))
        for key in old[:len(_pending) - MAX_PENDING]:
            _expire_pending(key)


def _message_link(alias, mid):
    rec = channel_registry.info(alias) or {}
    username = (rec.get("username") or "").strip()
    if username:
        return "https://t.me/%s/%d" % (username, mid)
    cid = rec.get("id")
    if cid:
        return "https://t.me/c/%s/%d" % (cid, mid)
    return ""


def _is_movie(p):
    return "电影" in (p.get("media_type") or "")


def pending_snapshot():
    """给 Web 待确认卡片用。wizard 的当前步骤和解析结果一并展示。"""
    _prune_pending()
    out = []
    for key, p in sorted(_pending.items(), key=lambda kv: kv[1].get("created_at", 0), reverse=True):
        rec = _get(key) or {}
        info = channel_registry.info(p.get("alias")) or {}
        caption = (rec.get("caption") or "").strip()
        out.append({
            "key": key,
            "alias": p.get("alias"),
            "title": info.get("title") or p.get("alias") or "",
            "filename": rec.get("filename") or "",
            "caption_preview": caption.splitlines()[0][:120] if caption else "",
            "link": _message_link(p.get("alias"), p.get("original_mid") or 0),
            "options": list(p.get("options") or []),
            "created_at": p.get("created_at", 0),
            "expires_at": p.get("expires_at", 0),
            "state": p.get("state", "awaiting_confirm"),
            "step": p.get("step"),
            "media_type": p.get("media_type") or "",
            "parsed_title": p.get("title") or "",
            "year": p.get("year"),
            "season": p.get("season"),
            "episode": p.get("episode"),
            "prompt_sent": bool(p.get("prompt_mid")),
        })
    return out


def _wizard_fields(p):
    return {"media_type": p.get("media_type") or "", "title": p.get("title") or "",
            "year": p.get("year"), "season": int(p.get("season") or 1),
            "episode": int(p.get("episode") or 1),
            "ep_default": bool(p.get("ep_default", True)),
            "step": p.get("step")}


def _save_wizard(p):
    _update(p["key"], **_wizard_fields(p))


def confirm_pending(key, idx):
    """Web 的快速通道:选类型即按当前解析值确认;TG 上仍是完整多步表单。"""
    _prune_pending()
    p = _pending.get(key)
    if not p:
        return False, "待确认项不存在或已过期"
    if p.get("state") != "awaiting_confirm":
        return False, "已处理"
    try:
        idx = int(idx)
    except (TypeError, ValueError):
        return False, "类型无效"
    options = p.get("options") or []
    if idx < 0 or idx >= len(options):
        return False, "类型无效"
    if not (p.get("title") or "").strip():
        return False, "片名为空,请在 TG 的多步表单里补全"
    label = options[idx]
    p["media_type"] = label
    p["state"] = "processing"
    p["step"] = "processing"
    p["selected_idx"] = idx
    try:
        _update(key, status="queued", **_wizard_fields(p))
        _enqueue(key)
    except Exception as e:
        p["state"] = "awaiting_confirm"
        p["step"] = "await_type"
        p.pop("selected_idx", None)
        return False, "提交失败: %r" % e
    _clear_reply_index(key)
    _enqueue_prompt_edit(p, label)
    return True, "已选择：%s，开始入库" % label


def _reserve(chat_id, mid, alias, caption, filename, options, parsed):
    data = _load_state()
    key = _key(chat_id, mid)
    if key in data["records"]:
        return None
    now = int(time.time())
    data["records"][key] = {
        "chat_id": chat_id, "original_mid": mid, "alias": alias,
        "caption": caption, "filename": filename,
        "status": "awaiting_type", "ts": now,
        "options": list(options), "expires_at": now + PENDING_TTL,
        "prompt_mid": None, "prompt_chat_id": None,
        "step": "await_type", "media_type": "",
        "title": parsed["title"], "year": parsed["year"],
        "season": parsed["season"], "episode": parsed["episode"],
        "ep_default": parsed["ep_default"], "type_hint": parsed["type_hint"],
    }
    _save_state(data)
    return key


def _is_video(msg):
    if not msg or not msg.file:
        return False
    if not (getattr(msg, "video", None) or getattr(msg, "document", None)):
        return False
    if (msg.file.mime_type or "").startswith("video"):
        return True
    return (msg.file.name or "").lower().endswith(finder.VIDEO_EXT)


def _ingest_ts(rec):
    return int(rec.get("ingest_ts") or rec.get("ts") or 0) or int(time.time())


def _status_caption(status_line, rec, original=None):
    """生成 copy 消息 caption;成功时使用固定的五项信息。"""
    rec = rec or {}
    if status_line.startswith(SUCCESS):
        lines = ["✅入库成功",
                 "片名：%s" % (rec.get("show") or rec.get("title") or "未填"),
                 "类型：%s" % (rec.get("media_type") or "未填"),
                 "年份:%s" % (rec.get("year") or "未填")]
    else:
        lines = [status_line]
        media_type = (rec.get("media_type") or "").strip()
        if media_type:
            lines.append("类型：%s" % media_type)
    lines.append("入库时间：%s" % time.strftime("%Y-%m-%d %H:%M:%S",
                                               time.localtime(_ingest_ts(rec))))
    if original and not status_line.startswith(SUCCESS):
        lines.append(original)
    text = "\n".join(lines)
    return text if len(text) <= 1000 else text[:999] + "…"


def _reason(e):
    text = "%s: %s" % (type(e).__name__, str(e))
    return re.sub(r"\s+", " ", text).strip()[:160]


def _enqueue(key):
    if key in _queued:
        return
    _queued.add(key)
    _ensure_worker()
    _queue.put_nowait(key)


def _ensure_worker():
    global _queue, _worker, _sem
    if _queue is None:
        _queue = asyncio.Queue()
    if _sem is None:
        _sem = asyncio.Semaphore(1)
    if _worker is None or _worker.done():
        _worker = asyncio.create_task(_run())


def _ensure_prompt_worker():
    global _prompt_queue, _prompt_worker
    if _prompt_queue is None:
        _prompt_queue = asyncio.Queue()
    if _prompt_worker is None or _prompt_worker.done():
        _prompt_worker = asyncio.create_task(_run_prompts())


def _enqueue_prompt(job):
    _ensure_prompt_worker()
    _prompt_queue.put_nowait(job)


def _enqueue_prompt_edit(p, label):
    if state.bot_client is None or not p.get("prompt_mid") or not p.get("prompt_chat_id"):
        return
    _enqueue_prompt(("edit", p["prompt_chat_id"], p["prompt_mid"],
                     "已选择：%s\n入库处理中…" % label))


def resume_prompts():
    """bot 连上/重启后,把还没发过预览的待确认项补发一遍。"""
    if state.bot_client is None:
        return
    for key, p in list(_pending.items()):
        if p.get("state") == "awaiting_confirm" and not p.get("prompt_mid"):
            _enqueue_prompt(("send", key, "preview"))


def _clear_reply_index(key):
    for k, v in list(_reply_index.items()):
        if v[0] == key:
            _reply_index.pop(k, None)


def _prompt_items(key, rec=None):
    """预览 + 各输入提示 + 确认消息,成功后一起删除。"""
    rec = rec or _get(key) or {}
    items = []
    if rec.get("prompt_chat_id") and rec.get("prompt_mid"):
        items.append((int(rec["prompt_chat_id"]), int(rec["prompt_mid"])))
    p = _pending.get(key)
    if p:
        if p.get("prompt_chat_id") and p.get("prompt_mid"):
            items.append((int(p["prompt_chat_id"]), int(p["prompt_mid"])))
        for chat_id, mid in (p.get("prompts") or {}).values():
            if chat_id and mid:
                items.append((int(chat_id), int(mid)))
    return list(dict.fromkeys(items))


def _input_items(key, rec=None):
    """用户手动输入的片名、年份、季集等消息。"""
    rec = rec or _get(key) or {}
    refs = list(rec.get("input_messages") or [])
    p = _pending.get(key)
    if p:
        refs.extend(p.get("input_messages") or [])
    return list(dict.fromkeys((int(chat_id), int(mid)) for chat_id, mid in refs))


async def _on_message(event):
    msg = event.message
    caption = msg.message or ""
    if caption.startswith(PREFIXES):
        return
    if state.bot_me is not None and event.sender_id == state.bot_me.id:
        return
    if getattr(msg, "reply_markup", None):
        return
    chat_id = event.chat_id
    if _is_generated(chat_id, msg.id):
        return
    alias = channel_registry.alias_for_chat(chat_id)
    if not alias or not _is_video(msg):
        return
    options = state.cfg.ingest_type_list()
    filename = msg.file.name or ""
    parsed = _parse_caption(caption, filename)
    # 不过滤所有 event.out:用户手动转发进频道的原消息也可能是 out=True。
    key = _reserve(chat_id, msg.id, alias, caption, filename, options, parsed)
    if not key:
        return
    rec = _get(key)
    if rec:
        _pending[key] = _pending_from_record(key, rec)
        if state.bot_client is not None:
            _enqueue_prompt(("send", key, "preview"))


async def attach(client):
    """每次 tg.connect 后调用。配置变更/看门狗重连都会得到一套新 handler。"""
    if not await client.is_user_authorized():
        return
    _ensure_worker()
    _restore_pending()
    resume_prompts()
    for key, rec in _load_state()["records"].items():
        if rec.get("status") in ("queued", "copying"):
            try:
                channel_registry.peer_for_alias(rec["alias"])
                _enqueue(key)
            except Exception as e:
                print("[watch] 无法续做 %s: %r" % (key, e), flush=True)
    sources = state.cfg.watch_channel_list()
    if not sources:
        return
    active = await channel_registry.configure(client, sources)
    if not active:
        return
    client.add_event_handler(
        _on_message, events.NewMessage(chats=channel_registry.active_peers()))
    await _verify_bot_channels()
    print("[watch] 已监听 %d 个频道,待确认 %d 条" % (len(active), len(_pending)), flush=True)


async def _verify_bot_channels():
    bot = state.bot_client
    if bot is None:
        return
    for alias in channel_registry.active_aliases():
        try:
            await channel_registry.bot_peer_for_alias(bot, alias)
            print("[watch] bot 可访问监听频道", alias, flush=True)
        except Exception as e:
            print("[watch] bot 无法访问监听频道 %s(检查是否已加入并设为管理员): %r"
                  % (alias, e), flush=True)


async def attach_callbacks(bot):
    """按钮与文本输入都挂在 bot client 上,互不混用事件类型。"""
    bot.add_event_handler(_on_callback, events.CallbackQuery(pattern=r"^w[12]:"))
    bot.add_event_handler(_on_bot_text, events.NewMessage())
    print("[watch] bot 多步表单回调已注册", flush=True)


def _advance(p):
    """文本步骤走完:编辑模式回确认页,否则按顺序进入下一步。"""
    if p.get("return_to"):
        p["step"] = p.pop("return_to")
        _save_wizard(p)
        _enqueue_prompt(("confirm", p["key"]))
        return
    step = p["step"]
    if step == "await_title":
        p["step"] = "await_year"
        _save_wizard(p)
        _enqueue_prompt(("force", p["key"], "await_year"))
    elif step == "await_year":
        if _is_movie(p):
            p["step"] = "await_confirm"
            _save_wizard(p)
            _enqueue_prompt(("confirm", p["key"]))
        else:
            p["step"] = "await_episode"
            _save_wizard(p)
            _enqueue_prompt(("force", p["key"], "await_episode"))
    else:
        p["step"] = "await_confirm"
        _save_wizard(p)
        _enqueue_prompt(("confirm", p["key"]))


def _handle_wizard_text(p, step, text):
    text = (text or "").strip()
    skip = not text or text.lower() in ("/skip", "跳过")
    if step == "await_title":
        if not skip:
            p["title"] = _clean_title(text)
        if not p.get("title"):
            _enqueue_prompt(("force", p["key"], "await_title"))
            return
    elif step == "await_year":
        if not skip:
            if not re.fullmatch(r"(?:19|20)\d{2}", text):
                _enqueue_prompt(("force", p["key"], "await_year"))
                return
            p["year"] = int(text)
    elif step == "await_episode":
        m = None if skip else re.fullmatch(r"(?i)S(\d{1,2})\s*E(\d{1,3})", text)
        if m:
            p["season"], p["episode"] = int(m.group(1)), int(m.group(2))
            p["ep_default"] = False
        elif not skip:
            # 格式不对不阻断流程,按方案回退 S01E01,确认页会明确标“默认”。
            p["season"], p["episode"], p["ep_default"] = 1, 1, True
        elif not p.get("season") or not p.get("episode"):
            p["season"], p["episode"], p["ep_default"] = 1, 1, True
    _save_wizard(p)
    _advance(p)


def _pending_text_wizards(chat_id=None):
    out = []
    for p in _pending.values():
        if p.get("state") != "awaiting_confirm" or p.get("step") not in TEXT_STEPS:
            continue
        if chat_id is not None and int(p.get("chat_id") or 0) != int(chat_id):
            continue
        out.append(p)
    return out


def _is_wizard_text(text):
    """频道内的普通发言也可能被当成输入;命令类消息不吞,只放行 /skip。"""
    t = (text or "").strip()
    if not t:
        return False
    return not t.startswith("/") or t.lower() == "/skip"


def _accept_text(p, step, text, input_ref=None):
    print("[watch] %s 第 %s 步收到输入: %s" % (p["key"], step, (text or "")[:40]), flush=True)
    if input_ref:
        inputs = p.setdefault("input_messages", [])
        if input_ref not in inputs:
            inputs.append(input_ref)
        _update(p["key"], input_messages=inputs)
    old = (p.get("prompts") or {}).pop(step, None)
    _handle_wizard_text(p, step, text)
    if old:
        _enqueue_prompt(("delete", [old]))


def _is_prompt_message(chat_id, mid):
    """兜底识别 bot 自己发出的预览/输入提示/确认消息,避免被当成用户输入。"""
    for p in _pending.values():
        if int(p.get("prompt_chat_id") or 0) == int(chat_id) and int(p.get("prompt_mid") or 0) == int(mid):
            return True
        for c, m in (p.get("prompts") or {}).values():
            if int(c or 0) == int(chat_id) and int(m or 0) == int(mid):
                return True
    return False


async def _on_bot_text(event):
    """接收输入提示的回复,也兼容在频道里直接发文本。

    频道里的发言 sender_id 是频道本身而不是操作者,拿不到真实用户 id,所以
    频道场景改用“该频道当前只有一个待输入项”来限定;私聊仍校验 owner。
    """
    msg = event.message
    # 频道里 bot 自己发的消息 sender 也可能显示成频道;out 才是可靠的自发标记。
    if getattr(msg, "out", False):
        return
    if state.bot_me is not None and event.sender_id == state.bot_me.id:
        return
    if _is_prompt_message(event.chat_id, msg.id):
        return
    text = msg.message or ""
    if not _is_wizard_text(text):
        return
    chat_id = event.chat_id
    chat_pending = bool(_pending_text_wizards(chat_id))
    if state.owner_id and event.sender_id != state.owner_id and not chat_pending:
        return
    reply_mid = getattr(msg, "reply_to_msg_id", None)
    if not reply_mid and getattr(msg, "reply_to", None):
        reply_mid = getattr(msg.reply_to, "reply_to_msg_id", None)
    if reply_mid:
        index_key = (chat_id, reply_mid)
        found = _reply_index.get(index_key)
        if found:
            key, step = found
            _reply_index.pop(index_key, None)   # 一条提示只消费一次
            p = _pending.get(key)
            if p and p.get("state") == "awaiting_confirm" and p.get("step") == step:
                _accept_text(p, step, text, (chat_id, msg.id))
                return
    # 没按提示回复时,同频道只有一条待输入项才接受,避免多条任务串单。
    cands = _pending_text_wizards(chat_id)
    if len(cands) == 1:
        p = cands[0]
        _accept_text(p, p["step"], text, (chat_id, msg.id))
        return
    # 私聊 bot:全局只有一条待输入时也接受,给频道收不到消息的情况留条退路。
    if getattr(event, "is_private", False):
        cands = _pending_text_wizards()
        if len(cands) == 1:
            p = cands[0]
            _accept_text(p, p["step"], text, (chat_id, msg.id))
            return
    print("[watch] 收到未匹配的输入(%s):%s" % (chat_id, text[:40]), flush=True)


async def _answer(event, text, alert=False):
    try:
        await event.answer(text, alert=alert)
    except Exception:
        pass


async def _on_callback(event):
    data = (event.data or b"").decode("utf-8", "ignore")
    parts = data.split(":")
    if state.owner_id and event.sender_id != state.owner_id:
        await _answer(event, "无权限", True)
        return
    # 升级前的单步提示按钮仍可用。
    if len(parts) == 4 and parts[0] == "w1":
        try:
            key = _key(int(parts[1]), int(parts[2]))
            idx = int(parts[3])
        except ValueError:
            return
        ok, msg = confirm_pending(key, idx)
        await _answer(event, msg, not ok)
        return
    if len(parts) < 3 or parts[0] != "w2":
        return
    try:
        mid = int(parts[1])
    except ValueError:
        return
    act = parts[2]
    arg = parts[3] if len(parts) > 3 else ""
    _prune_pending()
    key = _key(event.chat_id, mid)
    p = _pending.get(key)
    if not p:
        await _answer(event, "待确认项不存在或已过期", True)
        return
    if p.get("state") != "awaiting_confirm":
        await _answer(event, "已处理")
        return
    if act == "cx":
        p["state"] = "cancelled"
        _update(key, status="cancelled")
        items = _prompt_items(key)
        if items:
            _enqueue_prompt(("delete", items))
        _clear_reply_index(key)
        _pending.pop(key, None)
        await _answer(event, "已取消")
        return
    if act == "t":
        if p.get("step") != "await_type":
            await _answer(event, "当前不在类型选择步骤")
            return
        try:
            idx = int(arg)
            label = p["options"][idx]
        except (ValueError, IndexError):
            await _answer(event, "类型无效", True)
            return
        p["media_type"] = label
        if p.get("return_to"):
            p["step"] = p.pop("return_to")
            _save_wizard(p)
            _enqueue_prompt(("confirm", key))
        else:
            p["step"] = "await_title"
            _save_wizard(p)
            _enqueue_prompt(("force", key, "await_title"))
        await _answer(event, "已选择：%s" % label)
        return
    if act == "sk":
        step = p.get("step")
        if step not in TEXT_STEPS:
            await _answer(event, "当前不能跳过")
            return
        _accept_text(p, step, "/skip")
        await _answer(event, "已按 /skip 处理")
        return
    if act == "ed":
        if p.get("step") != "await_confirm":
            await _answer(event, "当前不能返回修改")
            return
        if arg == "type":
            p["step"] = "await_type"
            p["return_to"] = "await_confirm"
            _save_wizard(p)
            _enqueue_prompt(("send", key, "types"))
        elif arg in EDIT_STEPS and (arg != "ep" or not _is_movie(p)):
            p["step"] = EDIT_STEPS[arg]
            p["return_to"] = "await_confirm"
            _save_wizard(p)
            _enqueue_prompt(("force", key, p["step"]))
        else:
            await _answer(event, "修改项无效", True)
            return
        await _answer(event, "请按新提示修改")
        return
    if act == "ok":
        if p.get("step") != "await_confirm":
            await _answer(event, "请先完成当前步骤")
            return
        if not (p.get("title") or "").strip():
            await _answer(event, "片名为空,请先修改片名", True)
            return
        if not _is_movie(p) and (not p.get("season") or not p.get("episode")):
            p["season"], p["episode"], p["ep_default"] = 1, 1, True
        p["state"] = "processing"
        p["step"] = "processing"
        _update(key, status="queued", **_wizard_fields(p))
        _clear_reply_index(key)
        _enqueue(key)
        _enqueue_prompt_edit(p, p.get("media_type") or "")
        confirm = (p.get("prompts") or {}).get("confirm")
        if confirm:
            _enqueue_prompt(("edit", confirm[0], confirm[1],
                             _summary_text(p) + "\n\n入库处理中…"))
        await _answer(event, "已确认,开始入库")
        return


async def _with_flood_retry(key):
    for attempt in range(2):
        try:
            return await _ingest(key)
        except FloodWaitError as e:
            if attempt:
                raise
            wait = max(1, int(e.seconds))
            print("[watch] %s 触发 flood-wait,%d 秒后重试" % (key, wait), flush=True)
            await asyncio.sleep(wait)


def _clean_title(text):
    text = re.sub(r"(?<=\w)\.(?=\w)", " ", text or "").replace("_", " ")
    text = re.sub(r"(?i)\bS\d{1,2}\s*E\d{1,3}\b.*$", "", text)
    text = re.sub(r"(?i)(?:第\s*\d{1,3}\s*集|\bEP?\s*\d{1,3}\b).*$", "", text)
    text = re.sub(r"(?i)\b(?:2160p|1080p|720p|4k|8k|web-?dl|bluray|remux|hdr|"
                  r"x26[45]|h26[45])\b.*$", "", text)
    text = re.sub(r"(?<!\d)(?:19|20)\d{2}(?!\d)", "", text)
    text = re.sub(r"[\(\[（【]\s*[\)\]）】]", "", text)
    text = re.sub(r"\s+", " ", text).strip(" .-_—")
    return re.sub(r"[\\/:*?\"<>|]", "_", text).strip(" .")


def _year_of(text):
    m = re.search(r"(?<!\d)((?:19|20)\d{2})(?!\d)", text or "")
    return int(m.group(1)) if m else None


def _parse_caption(caption, filename):
    """纯正则解析,不调 AI;认不出时首行/文件名作片名,其它字段留给用户补。"""
    caption = caption or ""
    m = re.search(r"(?im)^\s*片名\s*[：:]\s*(.+?)\s*$", caption)
    raw = m.group(1) if m else next((x.strip() for x in caption.splitlines() if x.strip()), "")
    if not raw:
        raw = os.path.splitext(os.path.basename(filename or ""))[0]
    title = _clean_title(raw)
    m = re.search(r"上映时间\s*[：:]\s*((?:19|20)\d{2})", caption)
    year = int(m.group(1)) if m else (_year_of(caption) or _year_of(filename))
    m = re.search(r"(?i)S(\d{1,2})\s*E(\d{1,3})", caption + "\n" + (filename or ""))
    season, episode = (int(m.group(1)), int(m.group(2))) if m else (1, 1)
    t = re.search(r"类型\s*[：:]\s*(\S+)", caption)
    return {"title": title, "year": year, "season": season, "episode": episode,
            "ep_default": not bool(m), "type_hint": t.group(1) if t else ""}


async def _copy_if_needed(key, rec):
    peer = channel_registry.peer_for_alias(rec["alias"])
    client = state.client
    if rec.get("new_mid"):
        msg = await client.get_messages(peer, ids=rec["new_mid"])
        if not msg or not msg.file:
            raise ValueError("入库版消息不存在或已失效")
        return msg
    original = await client.get_messages(peer, ids=rec["original_mid"])
    if not _is_video(original):
        raise ValueError("原视频消息不存在或已失效")
    ingest_ts = int(time.time())
    _update(key, status="copying", ingest_ts=ingest_ts)
    rec["ingest_ts"] = ingest_ts
    copied = await client.send_file(
        peer, original.media,
        caption=_status_caption(PENDING, rec, rec.get("caption") or ""),
        parse_mode=None)
    if not copied or not copied.id:
        raise ValueError("copy 后没有取得新消息 ID")
    _update(key, generated_mid=copied.id, new_mid=copied.id, status="copying")
    fresh = await client.get_messages(peer, ids=copied.id)
    return fresh or copied


async def _ingest(key):
    rec = _get(key)
    if not rec:
        raise ValueError("入库任务记录不存在")
    # tg.connect/首次登录会先挂监听,service.start_services 随后才起缓存服务。
    for _ in range(150):
        if state.cache is not None:
            break
        await asyncio.sleep(0.2)
    if state.cache is None:
        raise RuntimeError("缓存流服务尚未启动")
    msg = await _copy_if_needed(key, rec)
    filename = (msg.file.name or rec.get("filename") or "video.mp4")
    parsed = _parse_caption(rec.get("caption") or "", filename)
    show = _clean_title(rec.get("title") or parsed["title"])
    if not show:
        raise ValueError("片名为空,无法生成 Jellyfin 目录")
    year = rec.get("year") or parsed["year"]
    year = int(year) if year else None
    media_type = (rec.get("media_type") or "").strip()
    # 兼容 wizard 改造前已确认的记录:没有类型时按是否识别到集号判断。
    is_movie = "电影" in media_type if media_type else rec.get("episode") is None and parsed["ep_default"]
    root = state.cfg.ingest_dir_for(media_type)
    if is_movie:
        _, d = strm.write_movie(show, year, rec["alias"], msg.id, filename, root=root)
        library.add_movie(show, year, rec["alias"], msg.id, filename)
        return {"show": show, "count": 1, "year": year, "media_type": media_type,
                "msg": "电影《%s》已入库 → %s" % (show, d),
                "status_text": "%s｜《%s》" % (SUCCESS, show)}
    season = int(rec.get("season") or parsed["season"] or 1)
    ep = int(rec.get("episode") or parsed["episode"] or 1)
    episodes = [{"mid": msg.id, "ep": ep, "filename": filename}]
    library.add_series(show, rec["alias"], episodes, season)
    bad, _ = await prepare.check_and_route(show, season, rec["alias"], episodes,
                                           root=root, year=year, jellyfin=True)
    code = "S%02dE%02d" % (season, ep)
    if bad:
        msg_text = "《%s》%s 已入库,坏交错片源后台转封装" % (show, code)
        status_text = "%s｜《%s》%s(后台转封装)" % (SUCCESS, show, code)
    else:
        _, d = strm.write_strm(show, rec["alias"], episodes, season, clear=False,
                               root=root, year=year, jellyfin=True)
        msg_text = "《%s》%s 已入库 → %s" % (show, code, d)
        status_text = "%s｜《%s》%s" % (SUCCESS, show, code)
    return {"show": show, "count": 1, "year": year, "media_type": media_type,
            "msg": msg_text, "status_text": status_text}


async def _edit_status(key, status_line):
    rec = _get(key)
    if not rec or not rec.get("new_mid"):
        return False
    try:
        peer = channel_registry.peer_for_alias(rec["alias"])
        # Telethon edit_message 的 text 参数对媒体消息就是修改 caption。
        await state.client.edit_message(
            peer, rec["new_mid"], text=_status_caption(status_line, rec), parse_mode=None)
        return True
    except Exception as e:
        # 业务结果不回滚;新消息被删/无权限时只补一条明确日志。
        print("[watch] %s 状态消息编辑失败: %r" % (key, e), flush=True)
        _update(key, status_edit_error=repr(e))
        return False


async def _delete_original(key, rec):
    try:
        peer = channel_registry.peer_for_alias(rec["alias"])
        await state.client.delete_messages(peer, [rec["original_mid"]])
        print("[watch] 已删除原消息 %s" % key, flush=True)
        return True
    except Exception as e:
        print("[watch] %s 删除原消息失败: %r" % (key, e), flush=True)
        _update(key, delete_error=repr(e)[:200])
        return False


async def _delete_prompts(key, rec):
    """原消息删除成功后,提示消息和用户手动输入的消息一起清理。"""
    client = state.bot_client or state.client
    if client is None:
        return
    items = _prompt_items(key, rec) + _input_items(key, rec)
    for chat_id, mid in dict.fromkeys(items):
        try:
            await client.delete_messages(chat_id, [mid])
        except Exception as e:
            print("[watch] 删除提示/输入消息 %s:%s 失败: %r" % (chat_id, mid, e), flush=True)
    print("[watch] 已清理多步提示及手动输入消息 %s" % key, flush=True)


def _notify_prompt_failure(key, reason):
    rec = _get(key) or {}
    if state.bot_client is None or not rec.get("prompt_mid") or not rec.get("prompt_chat_id"):
        return
    _enqueue_prompt(("edit", rec["prompt_chat_id"], rec["prompt_mid"],
                     "%s：%s" % (FAILED, reason)))


async def _process(key):
    rec = _get(key)
    if not rec or rec.get("status") in ("done", "failed", "expired", "cancelled"):
        return
    try:
        result = await _with_flood_retry(key)
        _update(key, status="done", show=result["show"], year=result["year"],
                media_type=result["media_type"], msg=result["msg"])
        state.add_ingest({"name": rec.get("filename") or key,
                          "show": result["show"], "count": result["count"],
                          "status": "done", "msg": result["msg"],
                          "ts": int(time.time())})
        print("[watch] %s %s" % (key, result["msg"]), flush=True)
        edited = await _edit_status(key, result["status_text"])
        if edited and bool(getattr(state.cfg, "ingest_delete_original", True)):
            rec = _get(key) or rec
            if await _delete_original(key, rec):
                await _delete_prompts(key, rec)
        _clear_reply_index(key)
        _pending.pop(key, None)
    except Exception as e:
        reason = _reason(e)
        _update(key, status="failed", error=reason)
        state.add_ingest({"name": rec.get("filename") or key,
                          "show": rec.get("show") or rec.get("title") or rec.get("filename") or key,
                          "count": 0, "status": "error", "msg": reason,
                          "ts": int(time.time())})
        print("[watch] %s 入库失败: %s" % (key, reason), flush=True)
        await _edit_status(key, "%s：%s" % (FAILED, reason))
        rec = _get(key) or rec
        if not rec.get("new_mid"):
            _notify_prompt_failure(key, reason)
        _clear_reply_index(key)
        _pending.pop(key, None)


def _preview_text(p):
    lines = ["片名：%s" % (p.get("title") or "未识别"),
             "上映时间：%s" % (p.get("year") or "未填")]
    if p.get("type_hint"):
        lines.append("caption 类型：%s（以按钮选择为准）" % p["type_hint"])
    lines.append("如果解析有误或为空，选择类型后可修改。")
    return "\n".join(lines)


def _summary_text(p):
    lines = ["请确认入库信息：", "类型：%s" % (p.get("media_type") or "未选择"),
             "片名：%s" % (p.get("title") or "未填"),
             "上映时间：%s" % (p.get("year") or "未填（刮削可能不准）")]
    if not _is_movie(p):
        code = "S%02dE%02d" % (int(p.get("season") or 1), int(p.get("episode") or 1))
        lines.append("季集：%s%s" % (code, "（默认）" if p.get("ep_default") else ""))
    return "\n".join(lines)


def _force_text(p, step):
    """可直接发送或回复提示消息;跳过按钮与 /skip 命令等价。"""
    tip = ("直接在本频道发送即可；回复本条消息也可以。点击“跳过”或发送 /skip 保留原值。"
           "频道里发不出时可私聊 bot 直接发送。")
    if step == "await_title":
        return "请确认/修改片名\n当前：%s\n%s" % (p.get("title") or "未识别", tip)
    if step == "await_year":
        return ("请输入上映时间（4 位年份，如 2024）\n当前：%s\n"
                "不填年份也可以入库。%s") % (p.get("year") or "未填", tip)
    code = "S%02dE%02d" % (int(p.get("season") or 1), int(p.get("episode") or 1))
    return ("请输入季集信息，格式如 S01E01\n当前：%s\n"
            "格式不对将使用 S01E01（默认），确认页可返回修改。%s") % (code, tip)


def _type_rows(p):
    rows, row = [], []
    for i, label in enumerate(p.get("options") or []):
        data = ("w2:%d:t:%d" % (p["original_mid"], i)).encode("utf-8")
        row.append(Button.inline(label, data))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return rows


def _confirm_rows(p):
    mid = p["original_mid"]
    rows = [[Button.inline("✅ 确认入库", ("w2:%d:ok" % mid).encode())],
            [Button.inline("改片名", ("w2:%d:ed:title" % mid).encode()),
             Button.inline("改年份", ("w2:%d:ed:year" % mid).encode())],
            [Button.inline("改类型", ("w2:%d:ed:type" % mid).encode())]]
    if not _is_movie(p):
        rows[-1].append(Button.inline("改季集", ("w2:%d:ed:ep" % mid).encode()))
    rows.append([Button.inline("取消", ("w2:%d:cx" % mid).encode())])
    return rows


async def _bot_send(bot, peer, text, **kwargs):
    for attempt in range(2):
        try:
            return await bot.send_message(peer, text, parse_mode=None, link_preview=False, **kwargs)
        except FloodWaitError as e:
            if attempt:
                raise
            wait = max(1, int(e.seconds))
            print("[watch] bot 发消息 flood-wait,%d 秒后重试" % wait, flush=True)
            await asyncio.sleep(wait)


async def _delete_old_prompt(p, name):
    old = (p.get("prompts") or {}).pop(name, None)
    if not old or state.bot_client is None:
        return
    _reply_index.pop((old[0], old[1]), None)
    try:
        await state.bot_client.delete_messages(old[0], [old[1]])
    except Exception:
        pass


async def _send_prompt(key, kind):
    p = _pending.get(key)
    rec = _get(key)
    if not p or not rec or p.get("state") != "awaiting_confirm" or p.get("step") != "await_type":
        return
    if kind == "preview" and p.get("prompt_mid"):
        return
    bot = state.bot_client
    if bot is None:
        return
    try:
        peer = await channel_registry.bot_peer_for_alias(bot, p["alias"])
        text = _preview_text(p) if kind == "preview" else "请选择新的入库类型："
        link = _message_link(p["alias"], p["original_mid"])
        if kind == "preview" and link:
            text += "\n" + link
        if kind == "types":
            await _delete_old_prompt(p, "types")
        sent = await _bot_send(bot, peer, text, reply_to=rec["original_mid"],
                               buttons=_type_rows(p))
        if kind == "preview":
            p["prompt_chat_id"], p["prompt_mid"] = sent.chat_id, sent.id
            _update(key, prompt_chat_id=sent.chat_id, prompt_mid=sent.id)
        else:
            p["prompts"]["types"] = (sent.chat_id, sent.id)
    except Exception as e:
        print("[watch] %s 发预览失败: %r" % (key, e), flush=True)
        _update(key, prompt_error=repr(e)[:200])


async def _send_force(key, step):
    p = _pending.get(key)
    if not p or p.get("state") != "awaiting_confirm" or p.get("step") != step:
        return
    bot = state.bot_client
    if bot is None:
        return
    try:
        peer = await channel_registry.bot_peer_for_alias(bot, p["alias"])
        await _delete_old_prompt(p, step)
        text = _force_text(p, step)
        sent = await _bot_send(
            bot, peer, text,
            buttons=Button.inline("跳过", ("w2:%d:sk" % p["original_mid"]).encode()))
        p["prompts"][step] = (sent.chat_id, sent.id)
        _reply_index[(sent.chat_id, sent.id)] = (key, step)
    except Exception as e:
        print("[watch] %s 发 %s 输入提示失败: %r" % (key, step, e), flush=True)


async def _send_confirm(key):
    p = _pending.get(key)
    if not p or p.get("state") != "awaiting_confirm" or p.get("step") != "await_confirm":
        return
    bot = state.bot_client
    if bot is None:
        return
    try:
        peer = await channel_registry.bot_peer_for_alias(bot, p["alias"])
        await _delete_old_prompt(p, "confirm")
        sent = await _bot_send(bot, peer, _summary_text(p), buttons=_confirm_rows(p))
        p["prompts"]["confirm"] = (sent.chat_id, sent.id)
    except Exception as e:
        print("[watch] %s 发确认消息失败: %r" % (key, e), flush=True)


async def _edit_prompt_message(chat_id, mid, text):
    bot = state.bot_client
    if bot is None or not chat_id or not mid:
        return
    try:
        await bot.edit_message(chat_id, mid, text=text, parse_mode=None,
                               buttons=ReplyInlineMarkup([]))
    except Exception as e:
        print("[watch] 编辑提示消息失败: %r" % (e,), flush=True)


async def _run_prompts():
    while True:
        job = await _prompt_queue.get()
        try:
            if job[0] == "send":
                await _send_prompt(job[1], job[2])
            elif job[0] == "force":
                await _send_force(job[1], job[2])
            elif job[0] == "confirm":
                await _send_confirm(job[1])
            elif job[0] == "edit":
                await _edit_prompt_message(job[1], job[2], job[3])
            elif job[0] == "delete":
                bot = state.bot_client
                if bot is not None:
                    for chat_id, mid in job[1]:
                        try:
                            await bot.delete_messages(chat_id, [mid])
                        except Exception:
                            pass
        except Exception as e:
            print("[watch] 提示任务异常 %r" % (e,), flush=True)
        finally:
            _prompt_queue.task_done()


async def _run():
    while True:
        key = await _queue.get()
        try:
            async with _sem:
                await _process(key)
        except Exception as e:
            print("[watch] worker 异常 %s %r" % (key, e), flush=True)
        finally:
            _queued.discard(key)
            _queue.task_done()
