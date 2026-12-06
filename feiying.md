## 1. 项目整体架构
### 1.1 入口与四种形态
形态	入口	关键点
NAS / Docker	main.py amain()	同一事件循环里跑 uvicorn(8080) + telethon + 缓存流服务(8890)
Windows 桌面	shell.py _run_core()	pywebview 窗口 + 内置 mpv，Web 只绑 127.0.0.1
Android	mobile_shell.py start()	Chaquopy 宿主，注入 ExoPlayer 播桥，端口 27125
fnOS fpk	docker-compose.yaml	本质仍是 Docker 镜像

启动顺序（NAS）：`main.amain` →`config.Config.load()` （ main.py#L12 ）→`follows.load()` →`selfcheck.run()` →`service.boot()` →`create_app()` → uvicorn 阻塞。

### 1.2 模块职责
文件	职责	关键函数
config.py	配置读写、默认值、stream_base 校验	DEFAULTS L9、Config L77、sources() L112
state.py	全局单例运行时状态	cfg/client/proxy/cache/follows L3-L11
service.py	生命周期编排：代理→client→服务→看门狗	boot L51、connect_client L23、start_services L29、recover L78
tg.py	Telethon client 构建与登录	make_client L8、connect L14、send_code L31、sign_in L37
proxy.py	vmess/vless 解析 + 内置 xray 子进程	telethon_proxy L47、XrayProxy L105
control.py	入库管线总编排（唯一业务入口）	ingest L15
finder.py	多源资源发现（频道/搜索bot/深链bot）	find L302、discover L235、materialize L271
ai.py	DeepSeek 匹配 + 正则兜底	normalize L36、analyze L85、pick_deeplink L143
strm.py	生成 .strm 文件	write_strm L48、write_movie L21、write_movie_parts L33
library.py	data/library.json 本地库索引	add_series L31、add_movie L51
follows.py	data/follows.json 追更列表	add L25、remove L34
updater.py	定时追更	loop L72、check_all L49、check_one L16
cache_server.py	块缓存 HTTP 流服务（预取/LRU/滚动）	CacheServer L158、Cacher L23
prepare.py	坏交错片源的“下满+转封装”	check_and_route L228、_do_one L101
watchdog.py	15 分钟自愈	loop L8
web/routes.py	FastAPI 路由（配置/登录/入库）	create_app L39、do_ingest L127
selfcheck.py / logbuf.py	启动自检、内存日志	run L100 / install L82
mp4probe.py / holecut.py	moov 解析判交错 / 剪坏段	—

### 1.3 关键依赖使用位置
- telethon ：仅在 4 个文件使用 —— tg.py#L2-L4 （client/session）、 finder.py#L8-L9 （entity、`iter_messages` 、`send_message` ）、 cache_server.py#L84 （`iter_download` ）、 prepare.py#L28 （`iter_download` ）。
- fastapi/uvicorn/jinja2 ：只在 routes.py 和各入口。
- httpx ：只在 ai.py#L21-L31 调 DeepSeek（OpenAI 兼容）。
- python-socks ： proxy.py#L35-L44 外部代理。
- cryptg ：Telethon AES 加速（安卓有 libssl 兜底，见 mobile_shell.py#L10-L19 ）。
- ffmpeg / xray ：Dockerfile 内置二进制（ Dockerfile#L2-L9 ）。
## 2. Telegram 侧的连接与消息处理
### 2.1 client 初始化与登录
- 构建： tg.py#L8-L11`make_client(cfg)` ——`TelegramClient(StringSession(cfg.session or None), cfg.api_id, cfg.api_hash, proxy=telethon_proxy(cfg))` 。
- api_id/api_hash：默认用公共 TDesktop 值`2040 / b18441a1...` ，见 config.py#L10-L11 。
- Userbot + 手机号登录 ，session 是 StringSession 字符串 ，登录成功后写入`config.json` 的`session` 字段（ tg.py#L47 ）。不是`*.session` 文件。
- 连接： tg.py#L14-L24`connect()` —— 每次调用都会 disconnect 旧 client 并新建一个 ，赋给全局`state.client` 。
- 登录流程：`send_code` （ L31 ）→`sign_in` （ L37 ），2FA 抛`SessionPasswordNeededError` 返回`"NEED_2FA"` 。入口在 routes.py#L89-L108 。
- 代理：`telethon_proxy` （ proxy.py#L47-L53 ），优先级 外部代理 > 内置 xray > 直连。
### 2.2 事件监听器
没有任何事件监听器。 全仓无`add_event_handler` 、无`telethon.events` 、无`NewMessage` （grep 已验证）。所谓“消息处理”全部是 请求-响应式拉取 ：

- 搜索/读历史： finder.py#L52`iter_messages(ent, search=film, limit=300)` ；
- 给 bot 发片名再读回复： finder.py#L85-L90 ；
- 按 id 批量取消息： finder.py#L153 、 cache_server.py#L180 ；
- 扫描下一集： cache_server.py#L275 。
### 2.3 “从消息到业务”的完整调用链（现状）
真正的消息入口只有 Web 表单 ：

POST /ingest  [routes.py#L127-L132]
  └─ control.ingest(name, start_ep)        [control.py#L15]
       ├─ ai.normalize(text)               [ai.py#L36]        # 模糊描述 → 片名
       ├─ finder.find(film)                [finder.py#L302]
       │    ├─ finder.discover            [finder.py#L235]
       │    │    ├─ _collect              [finder.py#L185]
       │    │    │    ├─ _from_entity     [finder.py#L49]   # 频道搜索：iter_messages(search=片名)
       │    │    │    ├─ _from_bot        [finder.py#L81]   # 搜索bot：send_message → get_messages → 解析 t.me 链接/深链
       │    │    │    └─ (深链) _parse_entities [L32]
       │    │    ├─ _resolve_links        [finder.py#L138]  # t.me/频道/msgid → 视频消息
       │    │    ├─ _discover_deeplinks   [finder.py#L211] → ai.pick_deeplink [ai.py#L143]
       │    │    └─ ai.analyze            [ai.py#L85]       # 判电影/剧集 + 选集
       │    └─ finder.materialize         [finder.py#L271]  # 深链在此 _redeem [L163]（发 /start TOKEN）
       ├─ strm.write_*                    [strm.py]         # 写 .strm
       ├─ library.add_*                   [library.py]
       ├─ follows.add                     [control.py#L48]  # 剧集自动加入追更
       └─ prepare.check_and_route         [prepare.py#L228] # 坏交错片源改走后台转封装

另一条独立的定时链路：`updater.loop` （ updater.py#L72-L78 ）。

## 3. 核心业务链路
### 3.1 “自动追剧（追更）”的触发条件与流程
触发条件（只有两个）：

1. 剧集入库成功时自动加入追更：`control.ingest` → control.py#L47-L48`library.add_series(...)` +`follows.add(film, season)` 。仅`result["type"] != "movie"` 且`result["episodes"]` 非空时。
2. 手动触发：`POST /check_now` （ routes.py#L119-L125 ）→`asyncio.create_task(updater.check_all())` 。
定时流程：

updater.loop                      [updater.py#L72]   每 update_interval_hours(默认12h)
  └─ updater.check_all            [updater.py#L49]   遍历 state.follows
       └─ check_one(show, season) [updater.py#L16]
            ├─ finder.discover(show)                    # 按“剧名”重新全网搜索（不是按消息 id）
            ├─ finder.available_eps - existing_eps      # existing_eps L6：读 .strm 文件名 + library.series_eps
            ├─ finder.materialize(disc, eps=新增集)      # 只兑换新增集
            ├─ library.add_series
            ├─ prepare.check_and_route
            ├─ strm.write_strm(..., clear=False)        # 追加，不清旧
            └─ state.add_ingest                         # 首页可见
       └─ 连续 follow_idle_days(默认10天) 没新集 → follows.remove 自动停止 [updater.py#L60-L66]

关键点： 追更完全是“片名级”的重新搜索 ，不保存原消息引用。你要加“频道转发触发”，这跟追更机制是两套东西。

### 3.2 从“片名/消息”到 .strm 的完整链路
步骤	函数:位置	说明
① 片名规范化	ai.normalize ai.py#L36-L49	短文本直通；否则调 DeepSeek
② 多源收集候选	_collect finder.py#L185-L208	候选结构统一为 {mid, channel, filename, size}
├ 频道直搜	_from_entity L49-L58	过滤 VIDEO_EXT 扩展名（L17）
├ 搜索 bot	_from_bot L81-L135	发片名，sleep(9) 后读回复，支持翻页
├ 深链 bot	_redeem L163-L182	/start TOKEN 后轮询新视频消息
③ 匹配	ai.analyze ai.py#L85-L140	DeepSeek 在此调用（_chat L10）；无 key 走 _regex_select L66；深链走 ai.pick_deeplink L143
④ 生成结果	materialize finder.py#L271-L299	深链在此兑换成 mid
⑤ 交错探测	prepare.check_and_route prepare.py#L228-L247	probe L35 只下几 MB moov；GAP_LIMIT=32MB
⑥a 正常：写 .strm	strm.write_strm strm.py#L48-L63	不下载正文，只写 URL
⑥b 坏片源：后台下满+转封装	enqueue prepare.py#L197 → _run L180 → _do_one L101 → _cache_fully L61 → _remux L80	出真 .mp4 文件
⑦ 库索引	library.add_series/add_movie library.py#L31	给桌面/安卓版用

重要事实：正常入库路径没有“下载”这一步。`.strm` 只是一个指向本机 8890 缓存流的 URL，真正的下载发生在播放器请求时（见 3.3）。只有“坏交错片源”才在入库阶段全量下载。

DeepSeek 调用点共 3 处，全在 ai.py ：

- `normalize` L36 →`_chat` L10
- `analyze` L85 →`_chat`
- `pick_deeplink` L143 →`_chat` （`select` L202 是保留的旧接口）
### 3.3 缓存 / 流播机制
机制	实现位置	说明
HTTP 流服务	CacheServer.start cache_server.py#L170-L174	asyncio.start_server 绑 0.0.0.0:8890
请求解析 / Range	_one_request L312-L389	手写 HTTP/1.1，支持 keep-alive、206
URL 规则	"re.match(r""/([A-Za-z0-9_]+)/(\d+)"", path) L340"	只接受字母数字下划线的频道名 + 纯数字 mid
4MB 块缓存	BLOCK L9、Cacher L23-L111	稀疏 .bin + .bm 位图持久化
下载	Cacher._download L81-L88	state.client.iter_download(msg, offset, 512KB)，受 dl_sem 限流
预取并发控制	self.workers = max(1, min(5, cfg.prefetch_workers)) L161	硬上限 5，防 flood-wait；默认 4（config.py#L25）
环形预取	_next_missing L113-L122、_prefetch_loop L128-L155	从当前播放块 demand 起绕圈扫缺块
坏块放弃	BAD_BLOCK_TRIES=3 L10、self.bad L35	同一块连续失败 3 次不碰
滚动预取下一集	prefetch_next_episode L266-L288	当前集下满后 iter_messages(min_id=mid, reverse=True, limit=12) 找下一条 video
抖动抑制	CHAIN_COOLDOWN=300 L11、检查 L269-L272	同一集 5 分钟内不重复查下一集
LRU 淘汰	enforce_quota L183-L220	按 st_atime 排序删 .bin/.bm，跳过正在预取的
断点续缓	resume_incomplete L234-L264	启动时最多恢复 2 部
下载并发上限	dl_sem = Semaphore(cfg.dl_sem) L172	默认 5（config.py#L26）

### 3.4 媒体信息在链路中如何传递
1. 片名 ：`text` →`ai.normalize` →`film` （字符串），作为后续所有匹配的键。
2. 消息定位 ：候选统一是`{mid:int, channel:str, filename:str, size:int}` ；`channel` 是 源字符串 （配置里的 username / t.me 链接里的用户名 / bot 用户名），不是 chat_id —— 见 finder.py#L54 、 L159 、 L181 。
3. 文件名 ：只用于取扩展名（`os.path.splitext(fn)[1]` ， strm.py#L58 ）和 AI 判集； 不落盘 。
4. `.strm` 内容 ：仅`http://stream_base/{channel}/{mid}/ep%02d{ext}` 或`/movie{ext}` （ strm.py#L28 、 L43 、 L59 ）。
5. file reference ： 不显式保存 。播放时`get_msg(ch, mid)` （ cache_server.py#L176-L181 ）用`get_messages(ent, ids=mid)` 重新取整个`Message` 对象，`file_reference` 由 Telethon 从该对象里取；然后`Cacher.msg` 持有它传给`iter_download` 。`msgcache` 是进程内字典， 没有任何失效/淘汰逻辑 （只在 L178/L181/L280 写入）。
## 4. 配置与运行
### 4.1 配置
- 位置：`FEIYING_DATA` （默认`/data` ）下的`config.json` （ config.py#L4-L6 ）；缓存目录`data/cache` ；追更`data/follows.json` ；库索引`data/library.json` ；后台准备队列`data/prepare_pending.json` （ prepare.py#L13 ）。
- 关键配置项（ config.py#L9-L29 ）：
键	默认	含义
api_id / api_hash	2040 / TDesktop 值	TG 应用凭据
phone / session	空	手机号 / StringSession
source	空	资源源列表，逗号/中文逗号/分号/空格分隔（sources() L112），可填频道 username 或 bot
vmess / proxy_url	空	内置 xray / 外部 socks5·http 代理
deepseek_key / _base / _model	空 / https://api.deepseek.com / deepseek-chat	AI
media_dir / movie_dir	/media/tv / /media/movies	.strm 输出根
stream_base / stream_port	空 / 8890	播放器访问地址 / 监听端口
cache_quota_gb	18	LRU 配额
prefetch_workers	4	预取并发（代码 clamp ≤5）
dl_sem	5	全局下载并发
update_interval_hours	12	追更间隔
follow_idle_days	10	多久没新集判完结

注意： 没有“监听频道 ID”这一项 ，`source` 只用于搜索，不是监听。

### 4.2 部署与启动
- Docker： Dockerfile`CMD ["python", "-m", "app.main"]` ，暴露 8080/8890； docker-compose.yml 挂载`./data:/data` + 两个媒体目录。
- fpk：`fpk/project/app/docker/docker-compose.yaml` ，用`FEIYING_HOST_TV/MOVIES` 环境变量把宿主路径传给自检。
- Windows/Android：见第 1 节入口。
- 启动流程：`config.load` →`follows.load` →`selfcheck` →`service.boot` （起代理 →`tg.connect` → 已登录则`start_services` ：缓存流服务 + 续缓 +`prepare.resume_pending` ）→`_start_watchdog` （watchdog + updater）→ uvicorn。
## 5. 与你的改造目标相关的观察
### 5.1 最合适的插入点
推荐位置： tg.py 的`connect()` 末尾 （或紧跟其后的`service.connect_client()` service.py#L23-L26 ）。

理由（这是代码结构决定的，不是偏好）：

- `tg.connect()` 每次都会 新建一个`TelegramClient` （L21-L23），旧 client 被 disconnect。事件处理器挂在旧 client 上会随重连丢失。所以必须“每建一次 client 就注册一次”。
- 重连路径有三条：`service.boot` L51、`reload_after_config` L66（Web 保存配置）、`recover` L78（看门狗）。它们最终都走`tg.connect()` ，在此注册可覆盖全部。
建议新增独立模块（例如`app/watcher.py` ），在`connect()` 里调用`watcher.attach(c)` ，避免业务逻辑塞进`tg.py` 。伪结构：

from telethon import events

def attach(client, chats):
    async def handler(event):
        if event.out:                       # 自己发出的（copy/转发）直接忽略，防死循环
            return
        if not (event.video or event.document):
            return
        await ingest_queue.put(event.message)   # 只入队，不在 handler 里做重活

    client.add_event_handler(handler, events.NewMessage(chats=chats))

随后由队列消费协程（单个串行 worker +`asyncio.Semaphore` ）调用复用函数。

### 5.2 已具备、可直接复用的能力
能力	复用点	适配说明
片名解析	ai.normalize ai.py#L36	caption 可直接喂
集号解析	ai._parse_ep ai.py#L53、finder._ep_of_title finder.py#L309	从文件名/caption 提集号
片名校验	ai._title_hit ai.py#L61	判断文件名是否含片名核心字
候选匹配	ai.analyze(film, candidates) ai.py#L85	可喂单条 {mid, channel, filename, size}；但 AI 有“宁可返回 none”的强约束，单候选可能被判 none，建议直接构造结果、去 AI
深链解析	finder._parse_entities finder.py#L32	若消息里是 t.me 链接/深链则复用
写 .strm	strm.write_strm / write_movie / write_movie_parts strm.py#L48/L21/L33	逐集入库必须 clear=False（见风险 5）
库索引	library.add_series/add_movie library.py#L31/L51	自动按 ep 合并
坏片源判定	prepare.check_and_route prepare.py#L228	单集也可传 [{ep, mid, filename}]
预热点缓存	state.cache.get_cacher((ch,mid), size, msg, chain=True) cache_server.py#L222	可直接触发预取
进度上报	state.add_ingest state.py#L14	首页/日志可见

没有现成能力、需要新写的：

- `client.add_event_handler(...)` 监听；
- “copy 消息”（转发/重发）：全仓无`forward_messages` /`send_file` ，唯一的 outgoing 调用是`find_bot` 的`send_message` （ finder.py#L85 ）和`_redeem` 的`/start` （ L172 ）；
- 监听频道配置项（`config.DEFAULTS` 里加 key + Web 表单 +`/save` 参数，三处联动： config.py#L9 、 routes.py#L56-L81 、 index.html#L100-L105 ）。
### 5.3 风险点（按严重程度）
1. 消息失效 / 无法播放（最实际）
   
   - `.strm` 只存`channel + mid` 。消息被删 →`get_msg` 返回`None` → 404（ cache_server.py#L348-L349 ）；`get_msg` 抛错 → 502（ L346-L347 ）。已有补救只有手动`prepare.reroll` （ prepare.py#L271 ）。
   - `msgcache` 永不失效（ L165/L178-L181 ），长时间运行后持有的`Message.file_reference` 可能过期。Telethon 是否在`iter_download` 内部自动刷新`FileReferenceExpiredError` —— 需进一步确认 （当前环境未装 telethon，无法查源码；代码本身无显式刷新逻辑）。
2. 频道标识与 URL 不兼容（如果你的目标是私有频道，这条会直接卡住）
   
   - `_one_request` 的路径正则`([A-Za-z0-9_]+)` （ cache_server.py#L340 ） 不接受`-100...` 形式的数字频道 ID ；`get_entity(ch)` 对数字字符串也会当 username 解析失败。
   - 结论：目标是“有公开 username 的频道”可直接用；否则需要扩展 URL 方案（例如用内部短 key 映射 channel_id），属于额外改造。 私有频道场景需进一步确认可行性。
3. 死循环 / 自触发
   
   - 同账号 Userbot：自己 copy/转发产生的消息在事件里`event.out=True` ，必须过滤，否则会无限触发。
   - 更隐蔽的一条：如果 被监听的频道同时也在`cfg.source` 里 ，`updater` /`ingest` 的`_from_bot` 会向它`send_message(film)` （ finder.py#L85 ），这几条文本消息会被你的新监听器收到 → 可能被当成新的入库请求，形成循环。必须做`(chat_id, message_id)` 去重 + 文本类消息直接忽略（只处理 video/document）。
   - 建议再加“处理中/已处理”持久化集合，避免重启后重复入库。
4. Flood-wait 限流
   
   - 全仓 没有任何`FloodWaitError` 捕获 （grep 仅有注释与`sleep` ）。现有防护全靠“节流”：`prefetch_workers ≤ 5` 、`dl_sem` 、`sleep(9)` （ finder.py#L86 ）、`CHAIN_COOLDOWN` 。
   - 你新增的“copy + 解析 + 匹配”若每条转发都立刻发 API 调用，峰值会叠加在播放/预取之上。务必 队列 + 单并发 + 失败退避 ，不要直接在 handler 里跑完整管线。
5. `write_strm` 默认`clear=True` 会误删同剧其它集
   
   - strm.py#L53-L54 ：`clear=True` 时会`_clear(d)` 清掉该剧该季 所有`.strm` 。逐条消息入库时如果直接调用默认参数，会把之前已入库的集全删掉。必须`clear=False` （参考追更用法 updater.py#L35 ）。
6. 误入追更体系
   
   - 若你在新链路里复用`follows.add` （ control.py#L48 ），这部剧会被`updater` 每 12h 按 片名 重新搜索一遍，可能引入与你指定频道不同的源，甚至覆盖`library` 里同集的`mid` （`add_series` 会更新`channel` 并合并集）。是否加入追更建议显式决定。
7. 单账号共享一条 telethon 连接
   
   - 搜索、`/start` 兑换、`iter_download` 全用同一个`state.client` 。新增监听不影响连接数，但会增加请求量；`iter_download` 本身受`dl_sem` 约束，而`send_message` /`forward_messages` 不受 —— 需要你自行限速。
8. “copy 到哪个频道”语义需确认
   
   - 若用户是 手动把视频转发进你指定的频道 ，那么事件里的消息本身就是“复制品”，业务只需记录 这条消息的`(channel, mid)` ，不需要再 copy 一次。
   - 若是“监听 A 频道，自动 copy 到 B 频道再入库”，则必须使用 B 频道里新消息的 mid （转发后 id 会变），不能用原始 mid；且 copy 目标若等于监听源会自触发。 这两种理解的落点不同，需进一步确认。
### 附：一句话定位
现有系统 = “Web 片名 → AI 规范化 → 多源搜索 → AI 挑源 → 写`.strm` （懒下载）→ 播放时块缓存流播 + 追更定时重搜”。
你的改造 = 在 tg.py#L14-L24 挂一个`NewMessage` 处理器，把`event.message` （含`mid/channel/file.name/caption` ）转成现有候选结构，绕开`finder` （直接用消息）或复用`ai.normalize + ai._parse_ep + strm.write_strm(clear=False) + library.add_series + prepare.check_and_route` ，并配套解决“私有频道 ID 不能进 URL”“自触发去重”“限流”三件事。