"""共享运行时状态(单进程单实例)。各模块通过它拿 client/config/proxy 等。"""

cfg = None            # config.Config 实例
client = None         # telethon 用户 client(全局唯一,单账号)
bot_client = None     # 类型选择 bot client(仅负责提示按钮/回调)
bot_me = None         # bot 自己的 User 对象
owner_id = None       # 用户 client 自己的 id,用于限制谁能点按钮
proxy = None          # proxy.XrayProxy 实例
cache = None          # cache_server.CacheServer 实例
login_state = {}      # 登录中间态: {phone, phone_code_hash}
ingests = []          # 最近入库记录 [{name, show, count, status, ts}]
follows = []          # 追更列表 [{show, season, ts, last, last_count}]
player = None         # desktop 版注入的播放回调 play(url, title);NAS 版恒为 None
problems = []         # selfcheck 发现的配置问题,首页红字展示


def add_ingest(rec):
    ingests.insert(0, rec)
    del ingests[30:]
