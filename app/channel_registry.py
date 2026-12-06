"""监听频道注册表。

.strm 里只能放字母数字短 key,私有频道则持久化 InputPeerChannel 所需的
id/access_hash。频道从配置里移除后记录仍保留,旧 .strm 才能继续播放。
"""
import json, os, re
from telethon import utils
from telethon.tl.types import Channel, InputPeerChannel, PeerChannel
from .config import DATA_DIR

PATH = os.path.join(DATA_DIR, "watch_channels.json")
_records = None
_active = {}
_by_chat = {}


def _load():
    global _records
    if _records is None:
        try:
            data = json.load(open(PATH, encoding="utf-8"))
        except Exception:
            data = {}
        _records = data.get("channels", {}) if isinstance(data, dict) else {}
    return _records


def _save():
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = PATH + ".tmp"
    json.dump({"channels": _load()}, open(tmp, "w", encoding="utf-8"),
              ensure_ascii=False, indent=1)
    os.replace(tmp, PATH)


def _numeric_peer(source):
    if not re.fullmatch(r"-?\d+", source or ""):
        return None
    value = int(source)
    if value >= 0:
        return PeerChannel(value)
    channel_id, peer_type = utils.resolve_id(value)
    if peer_type is not PeerChannel:
        raise ValueError("监听目标必须是频道: " + source)
    return PeerChannel(channel_id)


def _marked_id(entity):
    return utils.get_peer_id(PeerChannel(entity.id))


def _existing_for_source(source):
    records = _load()
    peer = _numeric_peer(source)
    if peer is not None:
        for key, rec in records.items():
            if int(rec.get("id", 0)) == peer.channel_id:
                return key, rec
        return None, None
    low = source.lower()
    for key, rec in records.items():
        if (rec.get("source", "").lower() == low or
                (rec.get("username") or "").lower() == low):
            return key, rec
    return None, None


async def _from_dialogs(client, peer):
    """StringSession 不持久化实体缓存;首次配置私有频道时从账号会话列表拿到 access_hash。"""
    async for dialog in client.iter_dialogs():
        ent = dialog.entity
        if isinstance(ent, Channel) and ent.id == peer.channel_id:
            return ent
    raise ValueError("账号的会话列表里找不到该私有频道,请确认已加入且 ID 正确")


async def _get_entity(client, source):
    key, rec = _existing_for_source(source)
    if rec and rec.get("access_hash") is not None:
        try:
            return await client.get_entity(
                InputPeerChannel(int(rec["id"]), int(rec["access_hash"])))
        except Exception:
            pass                         # access_hash 可能已换,按原配置重新解析
    peer = _numeric_peer(source)
    if peer is None:
        return await client.get_entity(source)
    try:
        return await client.get_entity(peer)
    except Exception:
        return await _from_dialogs(client, peer)


def _next_key(records):
    # 使用独立命名空间,尽量避免和普通频道 username 重名。
    nums = [int(m.group(1)) for k in records
            if (m := re.fullmatch(r"fyw(\d+)", k))]
    return "fyw%d" % (max(nums, default=0) + 1)


async def configure(client, sources):
    """解析当前配置并注册监听频道。单个源失败不影响其它源。"""
    global _active, _by_chat
    records = _load()
    active, by_chat = {}, {}
    for source in sources:
        try:
            ent = await _get_entity(client, source)
            if not isinstance(ent, Channel) or ent.access_hash is None:
                raise ValueError("不是可监听的频道")
            key, rec = _existing_for_source(source)
            if rec is None:
                key = _next_key(records)
                rec = {}
                records[key] = rec
            chat_id = _marked_id(ent)
            rec.update({"source": source, "id": ent.id,
                        "access_hash": ent.access_hash, "chat_id": chat_id,
                        "username": getattr(ent, "username", None),
                        "title": getattr(ent, "title", "")})
            active[key] = {"source": source, "chat_id": chat_id,
                           "peer": InputPeerChannel(ent.id, ent.access_hash)}
            by_chat[chat_id] = key
            print("[watch] 监听 %s → %s (%s)" %
                  (source, key, rec["title"] or chat_id), flush=True)
        except Exception as e:
            print("[watch] 无法解析监听频道 %s: %r" % (source, e), flush=True)
    _active, _by_chat = active, by_chat
    if sources:
        _save()
    return active


def peer(channel):
    """给 cache_server 用:短 key 转 InputPeerChannel,普通源名原样返回。"""
    rec = _load().get(channel)
    if rec and rec.get("access_hash") is not None:
        return InputPeerChannel(int(rec["id"]), int(rec["access_hash"]))
    return channel


def peer_for_alias(alias):
    rec = _load().get(alias)
    if not rec:
        raise ValueError("监听频道映射已不存在: " + alias)
    return InputPeerChannel(int(rec["id"]), int(rec["access_hash"]))


def info(alias):
    """给 Web 待确认列表用的频道元信息(标题/username/原始 id)。"""
    rec = _load().get(alias)
    return dict(rec) if rec else None


async def bot_peer_for_alias(client, alias):
    """bot 自己的 access_hash 和用户账号不通用,这里单独解析并缓存。"""
    records = _load()
    rec = records.get(alias)
    if not rec:
        raise ValueError("监听频道映射已不存在: " + alias)
    try:
        me = await client.get_me()
        bot_id = getattr(me, "id", None)
    except Exception:
        bot_id = None
    if rec.get("bot_access_hash") is not None and rec.get("bot_id") == bot_id:
        try:
            return InputPeerChannel(int(rec["id"]), int(rec["bot_access_hash"]))
        except Exception:
            pass
    username = (rec.get("username") or "").strip()
    if username:
        try:
            ent = await client.get_entity(username)
            if isinstance(ent, Channel) and ent.access_hash is not None:
                rec["bot_access_hash"] = ent.access_hash
                rec["bot_id"] = bot_id
                _save()
                return InputPeerChannel(ent.id, ent.access_hash)
        except Exception:
            pass
    peer = PeerChannel(int(rec["id"]))
    try:
        ent = await client.get_entity(peer)
    except Exception:
        ent = await _from_dialogs(client, peer)
    if not isinstance(ent, Channel) or ent.access_hash is None:
        raise ValueError("bot 无法解析频道: " + alias)
    rec["bot_access_hash"] = ent.access_hash
    rec["bot_id"] = bot_id
    _save()
    return InputPeerChannel(ent.id, ent.access_hash)


def active_peers():
    return [v["peer"] for v in _active.values()]


def active_aliases():
    return list(_active.keys())


def alias_for_chat(chat_id):
    return _by_chat.get(chat_id)
