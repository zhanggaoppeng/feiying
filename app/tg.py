"""telethon 用户 client 管理 + 登录流程。全局单 client(单账号,复用现有 signin/send 逻辑)。"""
from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.errors import SessionPasswordNeededError
from . import state, proxy as proxymod


def make_client(cfg):
    return TelegramClient(
        StringSession(cfg.session or None), cfg.api_id, cfg.api_hash,
        proxy=proxymod.telethon_proxy(cfg))


def make_bot_client(cfg):
    return TelegramClient(
        StringSession(cfg.bot_session or None), cfg.api_id, cfg.api_hash,
        proxy=proxymod.telethon_proxy(cfg))


async def _attach_watcher(c):
    try:
        from . import watcher
        await watcher.attach(c)
    except Exception as e:
        # 监听配置错误不能拖垮登录、播放和手动入库。
        print("[tg] 频道监听注册失败:", repr(e), flush=True)


async def _attach_bot(c):
    """类型选择 bot 只负责发提示/收回调;失败不影响用户 client。"""
    old = state.bot_client
    if old is not None:
        try:
            await old.disconnect()
        except Exception:
            pass
        state.bot_client = None
        state.bot_me = None
    try:
        me = await c.get_me()
        state.owner_id = getattr(me, "id", None)
    except Exception:
        pass
    token = (state.cfg.bot_token or "").strip()
    if not token:
        return
    b = None
    try:
        b = make_bot_client(state.cfg)
        await b.connect()
        if not await b.is_user_authorized():
            await b.sign_in(bot_token=token)
            try:
                state.cfg.set(bot_session=b.session.save())
            except Exception as e:
                print("[tg] bot session 保存失败(本次仍可用):", repr(e), flush=True)
        state.bot_client = b
        state.bot_me = await b.get_me()
        from . import watcher
        await watcher.attach_callbacks(b)
        watcher.resume_prompts()
        print("[tg] bot 已连接:", getattr(state.bot_me, "username", "") or
              getattr(state.bot_me, "first_name", ""), flush=True)
    except Exception as e:
        # bot 挂了也要保证登录、播放、手动入库正常;Web 待确认列表仍可用。
        print("[tg] bot 连接/注册失败:", repr(e), flush=True)
        if b is not None:
            try:
                await b.disconnect()
            except Exception:
                pass
        state.bot_client = None
        state.bot_me = None


async def connect():
    """(重新)建立并连接全局 client。需先起代理。"""
    if state.client is not None:
        try:
            await state.client.disconnect()
        except Exception:
            pass
    c = make_client(state.cfg)
    await c.connect()
    state.client = c
    await _attach_bot(c)           # 先断开旧 bot/连新 bot,避免恢复 pending 时用旧连接
    await _attach_watcher(c)       # client 每次重建,handler 也必须每次重挂
    return c


async def is_authorized():
    return state.client is not None and await state.client.is_user_authorized()


async def send_code(phone):
    sent = await state.client.send_code_request(phone)
    state.login_state = {"phone": phone, "phone_code_hash": sent.phone_code_hash}
    return sent


async def sign_in(code, password=None):
    """返回 'NEED_2FA' 需要二步密码,否则返回登录用户名。"""
    c, ls = state.client, state.login_state
    try:
        await c.sign_in(ls["phone"], code, phone_code_hash=ls["phone_code_hash"])
    except SessionPasswordNeededError:
        if not password:
            return "NEED_2FA"
        await c.sign_in(password=password)
    me = await c.get_me()
    state.cfg.set(session=c.session.save(), phone=ls["phone"])
    await _attach_watcher(c)       # 首次登录前 connect 会跳过监听,这里补上
    await _attach_bot(c)           # 首次登录前可能没有 bot session,这里补登录
    return me.first_name
