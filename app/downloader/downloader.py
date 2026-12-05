import os
import time
from threading import Lock
from enum import Enum
import json

from apscheduler.schedulers.background import BackgroundScheduler

import log
from app.conf import ModuleConf
from app.conf import SystemConfig
from app.filetransfer import FileTransfer
from app.helper import DbHelper, ThreadHelper, SubmoduleHelper
from app.media import Media
from app.media.meta import MetaInfo
from app.mediaserver import MediaServer
from app.message import Message
from app.plugins import EventManager
from app.sites import Sites, SiteSubtitle
from app.utils import Torrent, StringUtils, SystemUtils, ExceptionUtils, NumberUtils
from app.utils.commons import singleton
from app.utils.media_classifier import MediaClassifier, MediaCategory
from app.utils.tags import Tags
from app.utils.types import MediaType, DownloaderType, SearchType, RmtMode, EventType, SystemConfigKey, DIR_CATEGORY_AUTO
from config import Config, PT_TAG, RMT_MEDIAEXT, PT_TRANSFER_INTERVAL

lock = Lock()
client_lock = Lock()

# 刷流「转移到媒体库」关闭的种子缓存时长（秒）。
# 目录同步每处理一个文件都要判定一次，不能每次都去问下载器。
BRUSH_SKIP_CACHE_INTERVAL = 60

# 上面那份缓存的「未命中兜底重查」间隔（秒）。
# 种子刚下载完成的那一刻，缓存里可能还没有它（清单最长 60 秒才刷新一次），
# 若此时目录同步正好处理它，就会漏判成「需要整理」。所以路径判定未命中时，
# 允许用这个更短的间隔再确认一次 —— 命中走 60 秒缓存（零额外开销），
# 只有「疑似要整理」的文件才可能触发重查，且有间隔限流，不会拖垮目录同步。
BRUSH_SKIP_RECHECK_INTERVAL = 5

# 添加下载失败后，默认最多再回退尝试几个同名候选（laboratory.search_retry_max）
DEFAULT_DOWNLOAD_RETRY_MAX = 20

# 「按类型自动分类」的扫描间隔（秒）
# 判定是纯本地正则，开销可忽略；间隔主要控制问下载器要任务列表的频率。
AUTO_CATEGORY_INTERVAL = 300


def _cfg_bool(value, default=False):
    """
    宽松布尔解析（配置开关专用）

    config.yaml 里可以直接写 YAML 布尔（``true`` / ``false``，ruamel 会解析成
    Python 的 True/False）；但从 WEB 设置页保存回来的值是**字符串** ——
    后端按 ``id="pt.xxx"`` 拆分后原样写入，不做任何类型转换。

    所以这里必须归一化：否则字符串 ``"false"`` 经 ``bool()`` 会变成 True，
    开关等于关不掉。无法识别的值一律回落 ``default``。
    """
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    return str(value).strip().lower() in ("1", "true", "yes", "on", "是", "开")


# 「下载目录设置」里「分类标签」列的取值（v6.0.2 起由原先独立的「分类标签」+
# 「自动分类」两列合并成这一列，控件是一个下拉 + 一个输入框）：
#   空串      = 不启用（该行既不参与自动分类扫描，下载时也不写分类名）
#   「自动」  = 自动判定：参与自动分类扫描，分类名由系统推导（电影 / 电视剧 / 其它）；
#               下载新任务时同样按媒体类型推导分类名
#   其它非空  = 自定义：分类名就是该值，**不参与自动分类扫描**，只用于下载新任务时归类
# 「未启用」的判据只有一条：取值去掉首尾空白后为空 —— 界面回显、提交保存、后端读取
# 三处共用 normalize_dir_category()，保证判定一致。
# 「自动判定」参与扫描时，「类型」列的取值 → 可命中的判定类别。
# 「动漫」已不再是界面上的可选类型（v6.5.0 起降为电影 / 剧集下的二级分类，下拉里已经去掉），
# 新版也不会再写入这个值 —— 这里保留它**只为兼容老配置里已经存下来的行**，
# 落到与「电视剧」完全相同的类别，与当年「自动分类时动漫按电视剧处理」的口径逐字一致。
AUTO_CATEGORY_TYPE_MAP = {
    "电影": "电影",
    "电视剧": "电视剧",
    "动漫": "电视剧",
    "全部": None,
}
# 媒体类型（MediaType 的取值）→ 分类名，口径与 AUTO_CATEGORY_TYPE_MAP 保持一致。
# ⚠️「动漫」这一项**必须保留**：识别器仍会把 genre 含 16 的剧判成 MediaType.ANIME
#   （枚举与识别逻辑没动，API 侧也不能断），它按产品口径同样归入「电视剧」；
#   删掉会让这类片子写不出分类名。只是界面上不再把它当作可选项呈现。
CATEGORY_MEDIA_TYPE_MAP = {
    "电影": "电影",
    "电视剧": "电视剧",
    # 遗留 / 内核兼容：动漫不是界面上的可选类型，但识别结果仍会给出这个值
    "动漫": "电视剧",
}


def get_auto_category_config():
    """
    读取「按类型自动分类」的兜底配置（config.yaml 的 pt 段）

    **主配置不在这里**，而是在下载器的「下载目录设置」里（每行一个「自动分类」
    下拉，见 :func:`get_auto_category_rules`）—— 配了规则就生效，全设成「不启用」
    就等于关闭功能，不需要额外的总开关。

    本节只放几个通常不用改的兜底项，配置缺失或写错时一律回落安全默认值。

    三个安全相关的默认值是有意选的：

    * ``create=True`` —— 目标分类不存在时自动创建（**不带保存路径**）。否则用户的
      qB 里没有同名分类时，写入会被 qB 拒绝（409），功能静默失效。
    * ``skip_auto_tmm=True`` —— 跳过开着「自动种子管理」的任务。qB 在改分类时会把
      这类任务的文件搬到分类的保存路径下，一旦搬动正在做种的数据就是事故。
    * ``use_files=False`` —— 文件清单二次确认会给每个判成「其它」的任务多一次
      请求，任务量大时明显变慢，默认关闭。

    :return: dict，键为 scope / create / skip_auto_tmm / use_files / other_keywords
    """
    pt_conf = Config().get_config("pt") or {}
    scope = str(pt_conf.get("auto_category_scope") or "completed").strip().lower()
    if scope not in ("completed", "all"):
        scope = "completed"
    return {
        "scope": scope,
        "create": _cfg_bool(pt_conf.get("auto_category_create"), True),
        "skip_auto_tmm": _cfg_bool(pt_conf.get("auto_category_skip_auto_tmm"), True),
        "use_files": _cfg_bool(pt_conf.get("auto_category_use_files"), False),
        "other_keywords": Tags.split(pt_conf.get("auto_category_other_keywords")),
    }


def get_auto_category_rules(download_dir):
    """
    从下载器的「下载目录设置」里提取自动分类规则

    下载目录设置每一行在 DB 里是一个 dict，字段对应界面上的列：

    ================  ==========================================
    ``type``          「类型」：全部 / 电影 / 电视剧（老配置里可能还留着「动漫」，按电视剧处理）
    ``category``      「二级分类」
    ``label``         合并前旧「分类标签」列的值，仅用于兼容老数据
    ``save_path``     「下载保存目录」
    ``container_path``「NAStool访问目录」
    ``auto_category`` 「分类标签」列（v6.0.2 起合并了原「分类标签」与「自动分类」）
    ================  ==========================================

    取值语义与「未启用」的判据见 :func:`normalize_dir_category`。这里**只取
    「自动判定」的行**：「自定义」只写分类名、不参与扫描，「不启用」直接跳过 ——
    因此「一行都不选自动判定」就等于关闭该功能。

    规则**按界面上的先后顺序**返回，先命中先用，用户可以把更具体的规则排前面。
    规则不带分类名：分类名恒为判定结果本身。

    :param download_dir: 下载器配置里的 download_dir（JSON 文本或已是列表）
    :return: [{"types": <可命中的类别集合或 None 表示任意>}, ...]
    """
    rules = []
    for attr in _load_download_dir(download_dir):
        if not isinstance(attr, dict):
            continue
        mode, _ = normalize_dir_category(attr)
        # 只有「自动判定」参与扫描：「自定义」只写分类名、「不启用」什么都不做
        if mode != "auto":
            continue
        rule_type = str(attr.get("type") or "").strip() or "全部"
        if rule_type not in AUTO_CATEGORY_TYPE_MAP:
            # 「类型」值异常（手工改过 DB / 旧数据）→ 当作「全部」，宁可多归类也不错停
            rule_type = "全部"
        match_type = AUTO_CATEGORY_TYPE_MAP[rule_type]
        rules.append({"types": {match_type} if match_type else None})
    return rules


def get_download_retry_max():
    """
    读取「添加下载失败后最多回退几个同名候选」

    背景：择优下载原先每个名称只取排序最高的一条，第 1 名添加失败后
    整部片子就直接判定为「未下载到资源」，排在后面、完全可用的候选
    一次都没有被尝试过。配置项 laboratory.search_retry_max 控制回退上限：
        0  -> 关闭回退（与老版本行为一致，可作回退开关）
        20 -> 最多再试 20 个同名候选（默认）
        -1 -> 不限制，把同名候选全部试完
    为什么不默认不限：每个失败候选都要走一次网络请求（站点下载域名不通时
    往往是等超时），而同名候选可能有几十条，全部试完会把单次搜索拖到数分钟。

    配置缺失或非法值一律回落默认值，保证不会因为配置写错而悄悄关掉回退。

    :return: 回退候选数量上限，-1 表示不限
    """
    laboratory = Config().get_config("laboratory") or {}
    try:
        value = int(laboratory.get("search_retry_max", DEFAULT_DOWNLOAD_RETRY_MAX))
    except (TypeError, ValueError):
        return DEFAULT_DOWNLOAD_RETRY_MAX
    # 小于 -1 视为非法：-1 是「不限」的合法取值，0 是「关闭」
    if value < -1:
        return DEFAULT_DOWNLOAD_RETRY_MAX
    return value


def normalize_dir_category(attr):
    """
    归一「下载目录设置」里「分类标签」列（v6.0.2 起合并了原「自动分类」列）

    返回 ``(mode, name)``：

    ==========  ================================================================
    ``off``     不启用 —— 该行不参与自动分类，下载时也不写分类名
    ``auto``    自动判定 —— 参与自动分类扫描；``name`` 恒为空串（名字由系统推导）
    ``custom``  自定义 —— ``name`` 为自定义的 qB 分类名，**不参与自动分类扫描**
    ==========  ================================================================

    **「未启用」的判据只有这一条**：``auto_category`` 去掉首尾空白后为空。
    界面回显、保存提交、后端读取三处都用本函数判定，因此结果必然一致。

    兼容既有数据（v6.0.2 之前是两个独立字段，DB 里是两个键）：

    * ``auto_category`` 为空、``label`` 非空 —— 老配置里「只填了分类标签、没启用自动
      分类」的行，归一成 ``custom``：下载时仍归入该分类名，且不参与扫描 —— 与升级前
      逐字一致（旧版 ``auto_category`` 为空同样不参与扫描）。
    * ``auto_category`` 为旧的固定档取值（``电影`` / ``电视剧`` / ``其它``）—— 这几个
      字符串在新模型下就是普通的自定义分类名，行为变为「不参与扫描」。旧档的语义已被
      「类型」列 +「自动判定」完全覆盖（两者命中的类别集合相同）。
    * ``auto_category`` 为 ``自动`` 时，旧版可能同时填了 ``label`` 当分类名；合并后
      「自动判定」的分类名恒为判定结果，不再读 ``label``。

    :param attr: 下载目录设置里的一行（dict）
    :return: (mode, name)
    """
    if not isinstance(attr, dict):
        return "off", ""
    target = str(attr.get("auto_category") or "").strip()
    if not target:
        # 老数据兜底：合并前「分类标签」单独存在 label 键里
        legacy = str(attr.get("label") or "").strip()
        return ("custom", legacy) if legacy else ("off", "")
    if target == DIR_CATEGORY_AUTO:
        return "auto", ""
    return "custom", target


def resolve_dir_category(attr, media_type=None):
    """
    解析一行下载目录配置最终的 qB 分类名（下载时归类 / 建分类用）

    「自定义」直接返回填的值；「自动判定」按媒体类型推导（动漫并入电视剧）；
    「不启用」返回 None。媒体类型未知时「自动判定」返回 None —— 宁可不写分类名，
    也不写一个猜出来的名字。

    :param attr: 下载目录设置里的一行（dict）
    :param media_type: 媒体类型（``MediaType`` 的取值，如 ``"电影"``）
    :return: 分类名；None 表示这一行不产生分类名
    """
    mode, name = normalize_dir_category(attr)
    if mode == "custom":
        return name or None
    if mode == "auto":
        return CATEGORY_MEDIA_TYPE_MAP.get(str(media_type or "").strip())
    return None


def _load_download_dir(raw):
    """
    解析下载器配置里的「下载目录」字段，恒返回列表

    该字段在 DB 里存的是 JSON 文本，可能是空串 / None / "null"，
    旧写法 json.loads(...) 会得到 None。而下游多处直接遍历它
    （`for attr in downloaddir`、`download_dirs += downloaddir`），
    None 会抛 TypeError: 'NoneType' object is not iterable
    —— 表现为 Web 端「下载目录」下拉框 500、相关接口无任何返回。
    """
    if isinstance(raw, list):
        return raw
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return data if isinstance(data, list) else []


# 日志里禁止原样出现的配置键（按小写子串匹配）
#   qBittorrent / Transmission 的登录密码存的就是明文 password 字段
_SECRET_KEY_HINTS = (
    "password", "passwd", "pwd", "secret", "token",
    "passkey", "api_key", "apikey", "auth", "cookie", "private_key",
)


def _mask_secrets(conf):
    """
    把配置里的敏感字段替换成 *** 后再用于日志输出

    为什么必须有这一步：`download()` 会把读到的下载器配置整条打进日志，
    而这份配置里带着 qBittorrent 的登录用户名与密码（明文）。日志文件、
    容器 stdout、以及复制出来的日志片段都会一直带着它 ——
    等于把下载器账号写进了长期留存的文件里（现场已复现：`'password': 'xxx'`）。

    只脱敏「值」，键名照留，方便对照是哪个字段没填。

    :param conf: 任意配置值（dict / list / 标量）
    :return: 脱敏后的副本，原对象不被修改
    """
    if isinstance(conf, dict):
        masked = {}
        for key, value in conf.items():
            if isinstance(key, str) and any(h in key.lower() for h in _SECRET_KEY_HINTS):
                masked[key] = "***"
            else:
                masked[key] = _mask_secrets(value)
        return masked
    if isinstance(conf, list):
        return [_mask_secrets(item) for item in conf]
    return conf


@singleton
class Downloader:
    # 客户端实例
    clients = {}

    _downloader_schema = []
    _download_order = None
    _download_settings = {}
    _downloader_confs = {}
    _monitor_downloader_ids = []
    # 下载器ID-名称枚举类
    _DownloaderEnum = None
    _scheduler = None
    # 转移账本上次清理时间（节流用，1 小时最多清一次）
    __ledger_prune_time = 0
    # 刷流「转移到媒体库」关闭的种子缓存：{下载器ID: {种子hash: 本机路径}}
    _brush_skip_map = {}
    __brush_skip_time = 0

    message = None
    mediaserver = None
    filetransfer = None
    media = None
    sites = None
    sitesubtitle = None
    dbhelper = None
    systemconfig = None
    eventmanager = None

    def __init__(self):
        self._downloader_schema = SubmoduleHelper.import_submodules(
            'app.downloader.client',
            filter_func=lambda _, obj: hasattr(obj, 'client_id')
        )
        log.debug(f"【Downloader】加载下载器类型：{self._downloader_schema}")
        self.init_config()

    def init_config(self):
        self.dbhelper = DbHelper()
        self.message = Message()
        self.mediaserver = MediaServer()
        self.filetransfer = FileTransfer()
        self.media = Media()
        self.sites = Sites()
        self.systemconfig = SystemConfig()
        self.eventmanager = EventManager()
        self.sitesubtitle = SiteSubtitle()
        # 清空已存在下载器实例
        self.clients = {}
        # 下载器配置，生成实例
        self._downloader_confs = {}
        self._monitor_downloader_ids = []
        for downloader_conf in self.dbhelper.get_downloaders():
            if not downloader_conf:
                continue
            did = downloader_conf.ID
            name = downloader_conf.NAME
            enabled = downloader_conf.ENABLED
            # 下载器监控配置
            transfer = downloader_conf.TRANSFER
            only_nastool = downloader_conf.ONLY_NASTOOL
            match_path = downloader_conf.MATCH_PATH
            rmt_mode = downloader_conf.RMT_MODE
            rmt_mode_name = ModuleConf.RMT_MODES.get(rmt_mode).value if rmt_mode else ""
            # 输出日志
            if transfer:
                log_content = ""
                if only_nastool:
                    log_content += "启用标签隔离，"
                if match_path:
                    log_content += "启用目录隔离，"
                log.info(f"【Downloader】读取到监控下载器：{name}{log_content}转移方式：{rmt_mode_name}")
                if enabled:
                    self._monitor_downloader_ids.append(did)
                else:
                    log.info(f"【Downloader】下载器：{name} 不进行监控：下载器未启用")
            # 下载器登录配置
            config = json.loads(downloader_conf.CONFIG)
            dtype = downloader_conf.TYPE
            self._downloader_confs[str(did)] = {
                "id": did,
                "name": name,
                "type": dtype,
                "enabled": enabled,
                "transfer": transfer,
                "only_nastool": only_nastool,
                "match_path": match_path,
                "rmt_mode": rmt_mode,
                "rmt_mode_name": rmt_mode_name,
                "config": config,
                "download_dir": _load_download_dir(downloader_conf.DOWNLOAD_DIR)
            }
        # 下载器ID-名称枚举类生成
        self._DownloaderEnum = Enum('DownloaderIdName',
                                    {did: conf.get("name") for did, conf in self._downloader_confs.items()})
        pt = Config().get_config('pt')
        if pt:
            self._download_order = pt.get("download_order")
        # 下载设置
        self._download_settings = {
            "-1": {
                "id": -1,
                "name": "预设",
                "category": '',
                "tags": PT_TAG,
                "is_paused": 0,
                "upload_limit": 0,
                "download_limit": 0,
                "ratio_limit": 0,
                "seeding_time_limit": 0,
                "downloader": "",
                "downloader_name": "",
                "downloader_type": ""
            }
        }
        download_settings = self.dbhelper.get_download_setting()
        for download_setting in download_settings:
            downloader_id = download_setting.DOWNLOADER
            download_conf = self._downloader_confs.get(str(downloader_id))
            if download_conf:
                downloader_name = download_conf.get("name")
                downloader_type = download_conf.get("type")
            else:
                downloader_name = ""
                downloader_type = ""
                downloader_id = ""
            self._download_settings[str(download_setting.ID)] = {
                "id": download_setting.ID,
                "name": download_setting.NAME,
                "category": download_setting.CATEGORY,
                "tags": download_setting.TAGS,
                "is_paused": download_setting.IS_PAUSED,
                "upload_limit": download_setting.UPLOAD_LIMIT,
                "download_limit": download_setting.DOWNLOAD_LIMIT,
                "ratio_limit": download_setting.RATIO_LIMIT / 100,
                "seeding_time_limit": download_setting.SEEDING_TIME_LIMIT,
                "downloader": downloader_id,
                "downloader_name": downloader_name,
                "downloader_type": downloader_type
            }
        # 启动下载器监控服务
        self.start_service()

    def __build_class(self, ctype, conf=None):
        for downloader_schema in self._downloader_schema:
            try:
                if downloader_schema.match(ctype):
                    return downloader_schema(conf)
            except Exception as e:
                ExceptionUtils.exception_traceback(e)
        return None

    @property
    def default_downloader_id(self):
        """
        获取默认下载器id
        """
        default_downloader_id = SystemConfig().get(SystemConfigKey.DefaultDownloader)
        if not default_downloader_id or not self.get_downloader_conf(default_downloader_id):
            default_downloader_id = ""
        return default_downloader_id

    @property
    def default_download_setting_id(self):
        """
        获取默认下载设置
        :return: 默认下载设置id
        """
        default_download_setting_id = SystemConfig().get(SystemConfigKey.DefaultDownloadSetting) or "-1"
        if not self._download_settings.get(default_download_setting_id):
            default_download_setting_id = "-1"
        return default_download_setting_id

    def get_downloader_type(self, downloader_id=None):
        """
        获取下载器的类型
        """
        if not downloader_id:
            return self.default_client.get_type()
        return self.__get_client(downloader_id).get_type()

    @property
    def default_client(self):
        """
        获取默认下载器实例
        """
        return self.__get_client(self.default_downloader_id)

    @property
    def monitor_downloader_ids(self):
        """
        获取监控下载器ID列表
        """
        return self._monitor_downloader_ids

    def start_service(self):
        """
        转移任务调度
        """
        # 移出现有任务
        self.stop_service()
        # 启动转移任务
        if not self._monitor_downloader_ids:
            return
        self._scheduler = BackgroundScheduler(timezone=Config().get_timezone())
        for downloader_id in self._monitor_downloader_ids:
            self._scheduler.add_job(func=self.transfer,
                                    args=[downloader_id],
                                    trigger='interval',
                                    seconds=PT_TRANSFER_INTERVAL)
        # 自动分类：与转移任务共用一个调度器，按自己的间隔独立触发。
        # 这里**不判断有没有配置规则** —— 规则存在下载器的「下载目录设置」里，
        # 用户随时可能在 Web 上新增一行，而 start_service 不会因此重启。
        # 所以固定注册、由任务自己判断「没有规则就直接返回」，避免出现
        # 「配好了却要重启程序才生效」这种最难排查的问题。
        self._scheduler.add_job(func=self.auto_category_torrents,
                                trigger='interval',
                                seconds=AUTO_CATEGORY_INTERVAL)
        self._scheduler.print_jobs()
        self._scheduler.start()
        log.info("下载文件转移服务启动，目的目录：媒体库")

    def __get_client(self, did=None):
        if not did:
            return None
        downloader_conf = self.get_downloader_conf(did)
        if not downloader_conf:
            log.info("【Downloader】下载器配置不存在")
            return None
        if not downloader_conf.get("enabled"):
            log.info(f"【Downloader】下载器 {downloader_conf.get('name')} 未启用")
            return None
        ctype = downloader_conf.get("type")
        config = downloader_conf.get("config")
        config["download_dir"] = downloader_conf.get("download_dir")
        config["name"] = downloader_conf.get("name")
        with client_lock:
            if not self.clients.get(str(did)):
                self.clients[str(did)] = self.__build_class(ctype, config)
            return self.clients.get(str(did))

    def __notify_download_fail(self, media_info, msg, in_from=None):
        """
        触发下载失败事件并发送失败消息

        v5.2.5 把原先 download() 里的闭包抽成独立方法：择优下载添加失败后会回退
        尝试下一个同名候选，中间候选必须「静默失败」—— 否则一次搜索下来
        （同名候选几十条就代表几十次尝试）就是几十条失败消息 + 几十次 webhook。
        所以只有调用方确认整组候选都失败时，才走这里通知一次。
        """
        self.eventmanager.send_event(EventType.DownloadFail, {
            "media_info": media_info.to_dict(),
            "reason": msg
        })
        if in_from:
            self.message.send_download_fail_message(media_info, f"添加下载任务失败：{msg}")

    def download(self,
                 media_info,
                 is_paused=None,
                 tag=None,
                 download_dir=None,
                 download_setting=None,
                 downloader_id=None,
                 upload_limit=None,
                 download_limit=None,
                 torrent_file=None,
                 in_from=None,
                 user_name=None,
                 skip_size_check=False,
                 proxy=None,
                 notify_fail=True):
        """
        添加下载任务，根据当前使用的下载器分别调用不同的客户端处理
        :param media_info: 需下载的媒体信息，含URL地址
        :param is_paused: 是否暂停下载
        :param tag: 种子标签
        :param download_dir: 指定下载目录
        :param download_setting: 下载设置id，为None则使用-1默认设置，为"-2"则不使用下载设置
        :param downloader_id: 指定下载器ID下载
        :param upload_limit: 上传速度限制
        :param download_limit: 下载速度限制
        :param torrent_file: 种子文件路径
        :param in_from: 来源
        :param user_name: 用户名
        :param skip_size_check: 跳过尺寸检查，用于刷流部分下载
        :param proxy: 是否使用代理，指定该选项为 True/False 会覆盖 site_info 的设置
        :param notify_fail: 添加失败时是否立刻发失败事件与消息。默认 True（原行为）；
            择优下载回退重试时对中间候选传 False，由 batch_download 汇总后统一通知一次。
        :return: 下载器类型, 种子ID，错误信息
        """

        def __download_fail(msg):
            """
            记录失败原因，并按需触发下载失败事件与消息
            """
            # 把失败原因写进日志：原先只发事件与消息，日志里看不到任何原因，
            # 排查「下载失败但界面无提示」时只能翻消息中心或外部插件。
            if notify_fail:
                log.error(f"【Downloader】{media_info.site or '未知站点'} "
                          f"{media_info.get_title_string()} 添加下载任务失败：{msg or '未知原因'}")
                self.__notify_download_fail(media_info, msg, in_from)
            else:
                # 回退重试中的中间候选：只留一条 warn，不发事件、不发消息
                log.warn(f"【Downloader】{media_info.site or '未知站点'} "
                         f"{media_info.get_title_string()} 候选添加失败（将继续尝试下一个候选）："
                         f"{msg or '未知原因'}")

        # 触发下载事件
        self.eventmanager.send_event(EventType.DownloadAdd, {
            "media_info": media_info.to_dict(),
            "is_paused": is_paused,
            "tag": tag,
            "download_dir": download_dir,
            "download_setting": download_setting,
            "downloader_id": downloader_id,
            "torrent_file": torrent_file
        })

        # 标题
        title = media_info.org_string
        # 详情页面
        page_url = media_info.page_url
        # 默认值
        site_info, dl_files_folder, dl_files, retmsg = {}, "", [], ""
        container_path = download_dir
        if torrent_file:
            # 有种子文件时解析种子信息
            url = os.path.basename(torrent_file)
            content, dl_files_folder, dl_files, retmsg = Torrent().read_torrent_content(torrent_file)
        else:
            # 没有种子文件解析链接
            url = media_info.enclosure
            if not url:
                __download_fail("下载链接为空")
                return None, None, None, "下载链接为空"
            # 获取种子内容，磁力链不解析
            if url.startswith("magnet:"):
                content = url
            else:
                # 获取Cookie和ua等
                site_info = self.sites.get_sites(siteurl=url)
                # 下载种子文件，并读取信息
                _, content, dl_files_folder, dl_files, retmsg = Torrent().get_torrent_info(
                    url=url,
                    cookie=site_info.get("cookie"),
                    ua=site_info.get("ua"),
                    referer=page_url if site_info.get("referer") else None,
                    proxy=proxy if proxy is not None else site_info.get("proxy")
                )

        # 解析完成
        if retmsg:
            log.warn("【Downloader】%s" % retmsg)

        if not content:
            __download_fail(retmsg)
            return None, None, None, retmsg

        # 下载设置
        if not download_setting and media_info.site:
            # 站点的下载设置
            download_setting = self.sites.get_site_download_setting(media_info.site)
        if download_setting == "-2":
            # 不使用下载设置
            download_attr = {}
        elif download_setting:
            # 传入的下载设置
            download_attr = self.get_download_setting(download_setting) \
                            or self.get_download_setting(self.default_download_setting_id)
        else:
            # 默认下载设置
            download_attr = self.get_download_setting(self.default_download_setting_id)

        # 下载设置名称
        download_setting_name = download_attr.get('name')

        # 下载器实例
        if not downloader_id:
            downloader_id = download_attr.get("downloader")
        # 顺序很重要：get_downloader_conf() 在 did 为空时会返回「全部下载器配置」
        # 这个真值 dict，先取配置会把「根本没选下载器」伪装成「下载器不存在」，
        # 报出来的原因就永远对不上，所以必须先判空
        if not downloader_id:
            __download_fail(
                f"下载设置「{download_setting_name or '预设'}」未指定下载器，"
                f"请到「设置 → 下载器」确认下载器已配置并启用，"
                f"再到「设置 → 基础设置」把它设为默认下载器")
            return None, None, None, f"下载设置 {download_setting_name} 未指定下载器"
        downloader_conf = self.get_downloader_conf(downloader_id)
        downloader = self.__get_client(downloader_id)

        if not downloader_conf or not downloader:
            __download_fail(
                f"下载器 ID={downloader_id} 不存在、未启用或初始化失败"
                f"（连不上下载器时也会走到这里），请检查「设置 → 下载器」")
            return None, None, None, f"下载设置 {download_setting_name} 所选下载器失效"
        downloader_name = downloader_conf.get("name")

        # 开始添加下载
        try:
            # 下载设置中的分类
            category = download_attr.get("category")
            # 合并TAG
            # 分隔符统一为英文逗号（历史版本此处按分号拆分，与刷流任务侧的逗号
            # 拆分不一致，导致同一个标签在不同入口写法不同、永远匹配不上）
            tags = Tags.split(download_attr.get("tags"))
            if tag:
                tags = Tags.merge(tags, tag)
            # 添加站点tag
            site_tags = self.sites.get_site_download_tags(media_info.site)
            if site_tags:
                tags = Tags.merge(tags, site_tags)

            # 暂停
            if is_paused is None:
                is_paused = StringUtils.to_bool(download_attr.get("is_paused"))
            else:
                is_paused = True if is_paused else False
            # 上传限速
            if not upload_limit:
                upload_limit = download_attr.get("upload_limit")
            # 下载限速
            if not download_limit:
                download_limit = download_attr.get("download_limit")
            # 分享率
            ratio_limit = download_attr.get("ratio_limit")
            # 做种时间
            seeding_time_limit = download_attr.get("seeding_time_limit")
            # 下载器类型（后面按类型分流，且「种子管理模式」只有 qBittorrent 有）
            downloader_type = downloader.get_type()
            # 实际下发给下载器的下载目录：默认就是传进来的那个
            add_dir = download_dir
            # qBittorrent 的「自动种子管理」开关，None = 不下发该参数
            auto_tmm = None
            if download_dir and downloader_type == DownloaderType.QB:
                # 调用方（刷流 / IYUU / 转移 / 订阅）显式指定了下载目录 —— 这是明确的
                # 指令，不是从「下载目录设置」推出来的，因此不走种子管理模式：
                # 目录照发，并强制关闭自动种子管理，避免下载器按分类把文件搬走。
                auto_tmm = False
            # 下载目录设置
            if not download_dir:
                log.info(f"【Downloader】下载器 before, down_dir: {download_dir}, media: {media_info}, "
                         f"down_conf: {_mask_secrets(downloader_conf)}")
                download_info = self.__get_download_dir_info(media_info, downloader_conf.get("download_dir"), skip_size_check)
                download_dir = download_info.get('path')
                container_path = download_info.get('container_path')
                # 从下载目录中获取分类标签
                log.info(f"【Downloader】下载器 after, down_dir: {download_dir}")
                if not category:
                    category = download_info.get('category')
                # 「下载目录设置」有两个用途，必须分开看：
                #   ① 内部用途：download_dir / container_path 用于「下载历史」登记、
                #      站点字幕目录（get_download_visit_dir）与转移链路的路径映射；
                #   ② 下发用途：真正传给下载器的 save_path / category。
                # 只有 qBittorrent 有「种子管理模式」，由它决定 ② 到底下发什么；
                # 其它下载器（TR / 其它）维持原样，①② 都用表格里解析出来的目录。
                add_dir = download_dir
                if downloader_type == DownloaderType.QB:
                    # 延迟导入：qbittorrent.py 依赖第三方库 qbittorrentapi，而下载器客户端
                    # 是运行期动态加载的（不是安装依赖）。放到模块顶层会让「没装这个库」
                    # 从「某一个下载器不可用」放大成「整个应用起不来」。
                    from app.downloader.client.qbittorrent import resolve_torrent_management
                    plan = resolve_torrent_management(downloader.get_torrent_management(),
                                                      download_dir, category)
                    self.__log_torrent_management(plan, downloader_name, media_info)
                    add_dir = plan.get("save_path")
                    category = plan.get("category")
                    auto_tmm = plan.get("auto_tmm")
            # 添加下载
            print_url = content if isinstance(content, str) else url
            if is_paused:
                log.info(f"【Downloader】下载器 {downloader_name} 添加任务并暂停：%s，目录：%s，Url：%s" % (
                    title, add_dir, print_url))
            else:
                log.info(f"【Downloader】下载器 {downloader_name} 添加任务：%s，目录：%s，Url：%s" % (
                    title, add_dir, print_url))
            # 下载ID
            download_id = None
            if downloader_type == DownloaderType.TR:
                ret = downloader.add_torrent(content,
                                             is_paused=is_paused,
                                             download_dir=download_dir,
                                             cookie=site_info.get("cookie"))
                if ret:
                    download_id = ret.hashString
                    downloader.change_torrent(tid=download_id,
                                              tag=tags,
                                              upload_limit=upload_limit,
                                              download_limit=download_limit,
                                              ratio_limit=ratio_limit,
                                              seeding_time_limit=seeding_time_limit)

            elif downloader_type == DownloaderType.QB:
                # 加标签以获取添加下载后的编号
                torrent_tag = "NT" + StringUtils.generate_random_str(5)
                if tags:
                    tags += [torrent_tag]
                else:
                    tags = [torrent_tag]
                # 布局默认原始
                ret = downloader.add_torrent(content,
                                             is_paused=is_paused,
                                             download_dir=add_dir,
                                             tag=tags,
                                             category=category,
                                             content_layout="Original",
                                             upload_limit=upload_limit,
                                             download_limit=download_limit,
                                             ratio_limit=ratio_limit,
                                             seeding_time_limit=seeding_time_limit,
                                             auto_tmm=auto_tmm,
                                             cookie=site_info.get("cookie"))
                if ret:
                    download_id = downloader.get_torrent_id_by_tag(torrent_tag)
            else:
                # 其它下载器，添加下载后需返回下载ID或添加状态
                ret = downloader.add_torrent(content,
                                             is_paused=is_paused,
                                             tag=tags,
                                             download_dir=download_dir,
                                             category=category)
                download_id = ret
            # 添加下载成功
            if ret:
                # 计算数据文件保存的路径
                save_dir = subtitle_dir = None
                visit_dir = self.get_download_visit_dir(download_dir)
                if visit_dir:
                    if dl_files_folder:
                        # 种子文件带目录
                        save_dir = os.path.join(visit_dir, dl_files_folder)
                        subtitle_dir = save_dir
                    elif dl_files:
                        # 种子文件为单独文件
                        save_dir = os.path.join(visit_dir, dl_files[0])
                        subtitle_dir = visit_dir
                    else:
                        save_dir = None
                        subtitle_dir = visit_dir
                # 登记下载历史，记录下载目录
                self.dbhelper.insert_download_history(media_info=media_info,
                                                      downloader=downloader_id,
                                                      download_id=download_id,
                                                      save_dir=save_dir)
                # 下载站点字幕文件
                if page_url \
                        and subtitle_dir \
                        and site_info \
                        and site_info.get("subtitle"):
                    ThreadHelper().start_thread(
                        self.sitesubtitle.download,
                        (
                            media_info,
                            site_info.get("id"),
                            site_info.get("cookie"),
                            site_info.get("ua"),
                            subtitle_dir
                        )
                    )
                # 发送下载消息
                if in_from:
                    media_info.user_name = user_name
                    self.message.send_download_message(in_from=in_from,
                                                       can_item=media_info,
                                                       download_setting_name=download_setting_name,
                                                       downloader_name=downloader_name)
                return downloader_id, download_id, container_path, ""
            else:
                __download_fail("请检查下载任务是否已存在")
                return downloader_id, None, None, f"下载器 {downloader_name} 添加下载任务失败，请检查下载任务是否已存在"
        except Exception as e:
            ExceptionUtils.exception_traceback(e)
            __download_fail(str(e))
            log.error(f"【Downloader】下载器 {downloader_name} 添加任务出错：%s" % str(e))
            return None, None, None, str(e)

    def transfer(self, downloader_id=None):
        """
        转移下载完成的文件，进行文件识别重命名到媒体库目录
        """
        # 定期清理转移账本（复用本调度，不额外起定时器）
        self.__prune_transfer_ledger()
        downloader_ids = [downloader_id] if downloader_id \
            else self._monitor_downloader_ids
        for downloader_id in downloader_ids:
            with lock:
                # 获取下载器配置
                downloader_conf = self.get_downloader_conf(downloader_id)
                name = downloader_conf.get("name")
                only_nastool = downloader_conf.get("only_nastool")
                match_path = downloader_conf.get("match_path")
                rmt_mode = ModuleConf.RMT_MODES.get(downloader_conf.get("rmt_mode"))
                # 获取下载器实例
                _client = self.__get_client(downloader_id)
                if not _client:
                    continue
                trans_tasks = _client.get_transfer_task(tag=PT_TAG if only_nastool else None, match_path=match_path)
                if trans_tasks:
                    log.info(f"【Downloader】下载器 {name} 开始转移下载文件...")
                else:
                    continue
                for task in trans_tasks:
                    # 刷流任务关闭「转移到媒体库」的种子只做种、不整理入库
                    if self.is_brush_skip_torrent(downloader_id, task.get("id")):
                        log.debug("【Downloader】下载器 %s 任务 %s 所属刷流任务已关闭"
                                  "「转移到媒体库」，跳过整理" % (name, task.get("id")))
                        continue
                    done_flag, done_msg = self.filetransfer.transfer_media(
                        in_from=self._DownloaderEnum[str(downloader_id)],
                        in_path=task.get("path"),
                        rmt_mode=rmt_mode)
                    if not done_flag:
                        log.warn(f"【Downloader】下载器 {name} 任务%s 转移失败：%s" % (task.get("path"), done_msg))
                        # 失败不登记账本，下轮会重试
                        continue
                    # 登记转移账本，避免下轮重复整理
                    # （不再往下载器写「已整理」标签 —— 该状态由程序自己维护）
                    self.__ledger_add(downloader_id, task.get("id"), task.get("path"))
                    if rmt_mode in [RmtMode.MOVE, RmtMode.RCLONE, RmtMode.MINIO]:
                        log.warn(f"【Downloader】下载器 {name} 移动模式下删除种子文件：%s" % task.get("id"))
                        _client.delete_torrents(delete_file=True, ids=task.get("id"))
                log.info(f"【Downloader】下载器 {name} 下载文件转移结束")

    def __ledger_add(self, downloader_id, torrent_id, path=None):
        """
        登记转移账本（开关关闭或异常时静默跳过）
        """
        pt_conf = Config().get_config("pt") or {}
        if not pt_conf.get("ledger_enable", True):
            return
        try:
            max_rows = NumberUtils.get_int(pt_conf.get("ledger_max_rows", 5000), 5000)
            DbHelper().insert_transfer_ledger(downloader=downloader_id,
                                              torrent_id=torrent_id,
                                              path=path,
                                              max_rows=max_rows)
        except Exception as err:
            log.debug(f"【Downloader】登记转移账本失败：{str(err)}")

    def __prune_transfer_ledger(self):
        """
        周期性清理转移账本中过期的记录（1 小时最多执行一次）
        """
        now = time.time()
        if now - self.__ledger_prune_time < 3600:
            return
        self.__ledger_prune_time = now
        try:
            pt_conf = Config().get_config("pt") or {}
            if not pt_conf.get("ledger_enable", True):
                return
            expire_days = NumberUtils.get_int(pt_conf.get("ledger_expire_days", 90), 90)
            deleted = DbHelper().prune_transfer_ledger(expire_days=expire_days)
            if deleted:
                log.info(f"【Downloader】转移账本清理完成，移除 {deleted} 条过期记录")
        except Exception as err:
            log.debug(f"【Downloader】转移账本清理失败：{str(err)}")

    def auto_category_torrents(self, downloader_id=None):
        """
        按种子名称自动判断媒体类型，并把「电影 / 电视剧 / 其它」写进下载器分类

        判定完全在本地完成（见 app/utils/media_classifier.py），不联网、不调用
        TMDB，因此可以对下载器里的全量任务周期性扫描 —— 包括手工添加的、刷流
        下载的、从未走过 nastool 识别链路的任务，这些是识别链路覆盖不到的部分。

        规则来源是**下载器自己的「下载目录设置」**（见 :func:`get_auto_category_rules`）：
        「分类标签」列选「自动判定」的行才参与扫描，命中的任务归入判定结果对应的分类名。
        所以「配了规则就生效、一行都不选自动判定就等于关闭」。

        只处理 qBittorrent：Transmission 没有「分类」这个概念（只有 labels），
        而 qB 的分类自带保存路径，两边语义无法简单对齐 —— 强行适配只会得到
        一个在 TR 上行为完全不同的功能。TR 的标签可以继续走别的手段。

        :param downloader_id: 指定下载器 ID，不传则处理所有「已监控」的下载器
        """
        conf = get_auto_category_config()
        downloader_ids = [downloader_id] if downloader_id else self._monitor_downloader_ids
        if not downloader_ids:
            return

        for did in downloader_ids:
            downloader_conf = self.get_downloader_conf(did) or {}
            name = downloader_conf.get("name") or did
            # 规则为空（用户在界面上一行都没启用）→ 直接返回，不碰下载器
            rules = get_auto_category_rules(downloader_conf.get("download_dir"))
            if not rules:
                continue

            _client = self.__get_client(did)
            if not _client:
                continue
            if getattr(_client, "client_id", "") != "qbittorrent":
                log.debug(f"【Downloader】下载器 {name} 不是 qBittorrent，自动分类跳过")
                continue

            try:
                if conf.get("scope") == "all":
                    torrents, error = _client.get_torrents()
                    if error:
                        continue
                else:
                    torrents = _client.get_completed_torrents()
            except Exception as err:
                ExceptionUtils.exception_traceback(err)
                log.error(f"【Downloader】下载器 {name} 获取任务列表出错：{str(err)}")
                continue

            if not torrents:
                continue

            # 分类清单只取一次：qB 的分类是全局的，逐任务去查会白打 N 次请求
            try:
                categories = _client.get_categories()
            except Exception as err:
                log.error(f"【Downloader】下载器 {name} 获取分类清单出错：{str(err)}")
                categories = {}

            changed = 0
            skipped_auto_tmm = 0
            missing_category = set()
            for torrent in torrents:
                # qBittorrent 的任务是 dict（keys: name/hash/category/auto_tmm）
                if not isinstance(torrent, dict):
                    continue
                title = torrent.get("name")
                tid = torrent.get("hash")
                if not title or tid is None:
                    continue
                current_category = str(torrent.get("category") or "").strip()

                result = MediaClassifier.classify(
                    title,
                    category=current_category,
                    extra_other_keywords=conf.get("other_keywords"),
                )
                # 「其它」是最需要二次确认的类别：标题里没有任何影视特征时，
                # 再看一眼任务内的文件清单（可选，默认关闭 —— 每个任务多一次请求）
                if conf.get("use_files") and result.category is MediaCategory.OTHER:
                    file_names = self.__get_torrent_file_names(_client, tid)
                    if file_names:
                        confirmed = MediaClassifier.classify(
                            title,
                            files=file_names,
                            category=current_category,
                            extra_other_keywords=conf.get("other_keywords"),
                        )
                        if confirmed.category is not MediaCategory.OTHER:
                            result = confirmed

                rule = self.__match_category_rule(rules, result.category)
                if not rule:
                    # 没有任何一行接收这一类，跳过（用户可能只配了「电影」）
                    continue
                label = rule.get("label") or result.category.value
                if current_category == label:
                    # 已经是目标分类，不重复调用下载器接口
                    continue

                # 开了「自动种子管理」的任务：qB 改分类时会连文件一起搬走。
                # 搬动正在做种的目录是有实际损失的操作，默认跳过并汇总提示。
                if conf.get("skip_auto_tmm") and torrent.get("auto_tmm"):
                    skipped_auto_tmm += 1
                    continue

                if label not in categories:
                    if not conf.get("create"):
                        missing_category.add(label)
                        continue
                    if not _client.create_category(label):
                        missing_category.add(label)
                        continue
                    # 建出来的分类没有保存路径，写入不会引发任何文件搬移
                    categories[label] = ""

                if not _client.set_torrents_category([tid], label):
                    continue
                changed += 1
                log.info(f"【Downloader】自动分类：{name} 「{title}」→ {label}"
                         f"（{result.reason}）")

            if changed:
                log.info(f"【Downloader】下载器 {name} 自动分类完成，"
                         f"共设置 {changed} 个任务的分类")
            if skipped_auto_tmm:
                log.warn(f"【Downloader】下载器 {name} 有 {skipped_auto_tmm} 个任务开启了"
                         f"「自动种子管理」，改分类会导致 qB 搬移任务文件，已跳过。"
                         f"确认可接受搬移时，把 pt.auto_category_skip_auto_tmm 设为 false")
            if missing_category:
                log.warn(f"【Downloader】下载器 {name} 以下分类在 qB 中不存在且未能创建，"
                         f"相关任务未归类：{'、'.join(sorted(missing_category))}"
                         f"（可在 pt.auto_category_create 开启自动创建）")

    @staticmethod
    def __match_category_rule(rules, category):
        """
        按顺序找出第一条接收该分类结果的规则，没有则返回 None

        规则里的 ``types`` 为 None 表示「任意类型都收」（对应界面上的「类型=全部」）。
        """
        for rule in rules:
            types = rule.get("types")
            if types is None or category.value in types:
                return rule
        return None

    @staticmethod
    def __get_torrent_file_names(_client, tid):
        """
        取任务内文件名清单，供媒体类型二次确认使用

        两种客户端返回的文件结构不同（qBittorrent 是 dict 列表、Transmission 是
        对象列表），这里统一抽成文件名列表；任何异常都吞掉并返回 None —— 拿不到
        文件清单只意味着少一个判定依据，不应影响本次扫描的其它任务。

        :return: 文件名列表；取不到时返回 None
        """
        try:
            files = _client.get_files(tid)
        except Exception:
            return None
        if not files:
            return None
        names = []
        for item in files:
            name = item.get("name") if isinstance(item, dict) else getattr(item, "name", None)
            if name:
                names.append(str(name))
        return names or None

    def get_brush_skip_map(self, force=False, min_interval=None):
        """
        获取「所属刷流任务已关闭『转移到媒体库』」的种子清单

        刷流下载是否入库由 SITE_BRUSH_TASK.TRANSFER 决定，但下载器监控只认标签、
        目录同步只认文件路径，两条链路都不知道种子属于哪个刷流任务，因此统一在这里
        反查：先从 SITE_BRUSH_TORRENTS 取到「已明确关闭转移」的种子，再问对应下载器
        要这些种子的本机路径（复用 get_transfer_task 的保存路径换算，避免重复实现）。

        :param force: 忽略缓存强制刷新
        :param min_interval: 自定义缓存时长，不传则用 BRUSH_SKIP_CACHE_INTERVAL。
            路径判定未命中时会传一个更短的值做兜底重查（见 is_brush_skip_path）
        :return: {下载器ID(str): {种子hash: 本机路径}}
        """
        now = time.time()
        interval = BRUSH_SKIP_CACHE_INTERVAL if min_interval is None else min_interval
        if not force and now - self.__brush_skip_time < interval:
            return self._brush_skip_map
        skip_map = {}
        try:
            by_downloader = {}
            for item in self.dbhelper.get_brushtask_untransfer_torrents() or []:
                by_downloader.setdefault(item.get("downloader"), set()).add(item.get("hash"))
            for downloader_id, hashes in by_downloader.items():
                _client = self.__get_client(downloader_id)
                if not _client:
                    continue
                for task in (_client.get_transfer_task(tag=None, match_path=False) or []):
                    if task.get("id") in hashes:
                        skip_map.setdefault(str(downloader_id), {})[task.get("id")] = task.get("path")
        except Exception as err:
            ExceptionUtils.exception_traceback(err)
        # 仅在清单内容变化时打日志，避免每轮刷屏
        old_keys = {(did, tid) for did, items in self._brush_skip_map.items() for tid in items}
        new_keys = {(did, tid) for did, items in skip_map.items() for tid in items}
        if new_keys != old_keys:
            log.info(f"【Downloader】刷流任务关闭「转移到媒体库」的种子 {len(new_keys)} 个，"
                     f"这些下载不会被整理入库")
        self._brush_skip_map = skip_map
        self.__brush_skip_time = now
        return self._brush_skip_map

    def is_brush_skip_torrent(self, downloader_id, torrent_id):
        """
        判断某个种子是否属于「已关闭『转移到媒体库』」的刷流任务（按 hash 精确判断）
        """
        if not downloader_id or not torrent_id:
            return False
        return torrent_id in (self.get_brush_skip_map().get(str(downloader_id)) or {})

    def __match_brush_skip(self, target, min_interval=None):
        """
        在清单里按路径前缀查 target 是否命中（target 需已归一化）

        :param min_interval: 透传给 get_brush_skip_map 的缓存时长
        """
        for items in self.get_brush_skip_map(min_interval=min_interval).values():
            for skip_path in items.values():
                if not skip_path:
                    continue
                skip_norm = os.path.normpath(skip_path).replace("\\", "/").rstrip("/")
                if target == skip_norm or target.startswith(skip_norm + "/"):
                    return True
        return False

    def is_brush_skip_path(self, path):
        """
        判断某个文件/目录是否属于「已关闭『转移到媒体库』」的刷流任务（按路径前缀判断）

        目录同步只有文件路径、拿不到种子信息，用它来跳过刷流的下载。
        """
        if not path:
            return False
        target = os.path.normpath(path).replace("\\", "/").rstrip("/")
        if self.__match_brush_skip(target):
            return True
        # 未命中：可能只是清单还没刷新（种子刚下完）→ 用短间隔兜底再确认一次，
        # 避免「下载目录 == 目录同步源目录」时把刚完成的刷流文件误整理入库。
        # 间隔内仍是直接读缓存，不会重复问库与下载器。
        return self.__match_brush_skip(target, min_interval=BRUSH_SKIP_RECHECK_INTERVAL)

    def get_torrents(self, downloader_id=None, ids=None, tag=None):
        """
        获取种子信息
        :param downloader_id: 下载器ID
        :param ids: 种子ID
        :param tag: 种子标签
        :return: 种子信息列表
        """
        if not downloader_id:
            downloader_id = self.default_downloader_id
        _client = self.__get_client(downloader_id)
        if not _client:
            log.error(f"【Downloader】为获取到对应的 client, {downloader_id}")
            return None
        try:
            torrents, error_flag = _client.get_torrents(tag=tag, ids=ids)
            if error_flag:
                log.error(f"【Downloader】获取种子列表异常 {tag}, ${ids}")
                return None
            return torrents
        except Exception as err:
            ExceptionUtils.exception_traceback(err)
            return None

    def get_remove_torrents(self, downloader_id=None, config=None):
        """
        查询符合删种策略的种子信息
        :return: 符合删种策略的种子信息列表
        """
        if not config or not downloader_id:
            return []
        _client = self.__get_client(downloader_id)
        if not _client:
            return []
        config["filter_tags"] = []
        if config.get("onlynastool"):
            config["filter_tags"] = config["tags"] + [PT_TAG]
        else:
            config["filter_tags"] = config["tags"]
        torrents = _client.get_remove_torrents(config=config)
        torrents.sort(key=lambda x: x.get("name"))
        return torrents

    def get_downloading_torrents(self, downloader_id=None, ids=None, tag=None):
        """
        查询正在下载中的种子信息
        :return: 下载器名称，发生错误时返回None
        """
        if not downloader_id:
            downloader_id = self.default_downloader_id
        _client = self.__get_client(downloader_id)
        if not _client:
            return None
        try:
            return _client.get_downloading_torrents(tag=tag, ids=ids)
        except Exception as err:
            ExceptionUtils.exception_traceback(err)
            return None

    def get_downloading_progress(self, downloader_id=None, ids=None, force_list = False):
        """
        查询正在下载中的进度信息
        """
        if not downloader_id:
            downloader_id = self.default_downloader_id
        downloader_conf = self.get_downloader_conf(downloader_id)
        only_nastool = downloader_conf.get("only_nastool") if not force_list else False
        _client = self.__get_client(downloader_id)
        if not _client:
            return []
        if only_nastool:
            tag = [PT_TAG]
        else:
            tag = None
        return _client.get_downloading_progress(tag=tag, ids=ids)

    def get_completed_torrents(self, downloader_id=None, ids=None, tag=None):
        """
        查询下载完成的种子列表
        :param downloader_id: 下载器ID
        :param ids: 种子ID列表
        :param tag: 种子标签
        :return: 种子信息列表，发生错误时返回None
        """
        if not downloader_id:
            downloader_id = self.default_downloader_id
        _client = self.__get_client(downloader_id)
        if not _client:
            return None
        return _client.get_completed_torrents(ids=ids, tag=tag)

    def start_torrents(self, downloader_id=None, ids=None):
        """
        下载控制：开始
        :param downloader_id: 下载器ID
        :param ids: 种子ID列表
        :return: 处理状态
        """
        if not ids:
            return False
        _client = self.__get_client(downloader_id) if downloader_id else self.default_client
        if not _client:
            return False
        return _client.start_torrents(ids)

    def stop_torrents(self, downloader_id=None, ids=None):
        """
        下载控制：停止
        :param downloader_id: 下载器ID
        :param ids: 种子ID列表
        :return: 处理状态
        """
        if not ids:
            return False
        _client = self.__get_client(downloader_id) if downloader_id else self.default_client
        if not _client:
            return False
        return _client.stop_torrents(ids)

    def delete_torrents(self, downloader_id=None, ids=None, delete_file=False):
        """
        删除种子
        :param downloader_id: 下载器ID
        :param ids: 种子ID列表
        :param delete_file: 是否删除文件
        :return: 处理状态
        """
        if not ids:
            return False
        _client = self.__get_client(downloader_id) if downloader_id else self.default_client
        if not _client:
            return False
        return _client.delete_torrents(delete_file=delete_file, ids=ids)

    def batch_download(self,
                       in_from: SearchType,
                       media_list: list,
                       need_tvs: dict = None,
                       user_name=None):
        """
        根据命中的种子媒体信息，添加下载，由RSS或Searcher调用
        :param in_from: 来源
        :param media_list: 命中并已经识别好的媒体信息列表，包括名称、年份、季、集等信息
        :param need_tvs: 缺失的剧集清单，对于剧集只有在该清单中的季和集才会下载，对于电影无需输入该参数
        :param user_name: 用户名称
        :return: 已经添加了下载的媒体信息表表、剩余未下载到的媒体信息
        """

        # 已下载的项目
        return_items = []
        # 本次已成功添加下载的媒体名（含回退成功的候选）。
        # 与 return_items 的区别：回退成功时实际下载的是同名候选，
        # 而调用方（TV 路径）是按原始 item 判断「这一季集是否已经下过」的，
        # 只记 item 会让原始项在后续季集轮次里被再下一次。
        downloaded_names = set()
        # 添加下载失败后最多回退尝试几个同名候选（laboratory.search_retry_max）
        retry_max = get_download_retry_max()
        # 返回按季、集数倒序排序的列表
        download_list = Torrent().get_download_list(media_list, self._download_order)

        def __download(download_item, torrent_file=None, tag=None, is_paused=None):
            """
            下载及发送通知

            v5.2.5：添加下载失败时自动回退到下一个同名候选（顺序即择优顺序），
            直到成功或用尽候选项。中间候选静默失败（不发事件、不发消息），
            只有整组候选都失败时才统一通知一次，避免一次搜索产生几十条通知。
            """
            # 候选清单：原始选中项 + 挂在它身上的同名其他候选
            candidates = [download_item]
            if retry_max != 0:
                fallbacks = list(getattr(download_item, "_fallback_list", None) or [])
                if retry_max > 0:
                    fallbacks = fallbacks[:retry_max]
                candidates.extend(fallbacks)

            last_msg = ""
            for index, candidate in enumerate(candidates):
                _downloader_id, did, dir, msg = self.download(
                    media_info=candidate,
                    download_dir=candidate.save_path,
                    download_setting=candidate.download_setting,
                    # 种子文件只对首个候选有效：回退候选没有对应的本地种子文件，
                    # 交给 download() 用 enclosure 链接重新解析
                    torrent_file=torrent_file if candidate is download_item else None,
                    tag=tag,
                    is_paused=is_paused,
                    in_from=in_from,
                    user_name=user_name,
                    # 通知时机由这里统一控制，download() 内部不再各自发消息
                    notify_fail=False)
                if did:
                    if index > 0:
                        log.info("【Downloader】%s 前 %s 个候选均失败，已回退到第 %s 个候选添加成功：%s | %s"
                                 % (download_item.get_title_string(), index, index + 1,
                                    candidate.site or "未知站点", candidate.org_string))
                    if candidate not in return_items:
                        return_items.append(candidate)
                    downloaded_names.add(Torrent._media_name(download_item))
                    return _downloader_id, did
                last_msg = msg or "未知原因"
                if index < len(candidates) - 1:
                    log.info("【Downloader】%s 第 %s/%s 个候选添加失败：%s | %s —— %s，继续尝试下一个候选"
                             % (download_item.get_title_string(), index + 1, len(candidates),
                                candidate.site or "未知站点", candidate.org_string, last_msg))

            # 走到这里说明候选全部失败，统一通知一次（不再逐条发）
            if len(candidates) > 1:
                summary = "已尝试 %s 个同名候选全部失败，最后一个失败原因：%s" % (len(candidates), last_msg)
                log.warn("【Downloader】%s %s" % (download_item.get_title_string(), summary))
            else:
                summary = last_msg
            self.__notify_download_fail(download_item, summary, in_from)
            return None, None

        def __update_seasons(tmdbid, need, current):
            """
            更新need_tvs季数
            """
            need = list(set(need).difference(set(current)))
            for cur in current:
                for nt in need_tvs.get(tmdbid):
                    if cur == nt.get("season") or (cur == 1 and not nt.get("season")):
                        need_tvs[tmdbid].remove(nt)
            if not need_tvs.get(tmdbid):
                need_tvs.pop(tmdbid)
            return need

        def __update_episodes(tmdbid, seq, need, current):
            """
            更新need_tvs集数
            """
            need = list(set(need).difference(set(current)))
            if need:
                need_tvs[tmdbid][seq]["episodes"] = need
            else:
                need_tvs[tmdbid].pop(seq)
                if not need_tvs.get(tmdbid):
                    need_tvs.pop(tmdbid)
            return need

        def __get_season_episodes(tmdbid, season):
            """
            获取需要的季的集数
            """
            if not need_tvs.get(tmdbid):
                return 0
            for nt in need_tvs.get(tmdbid):
                if season == nt.get("season"):
                    return nt.get("total_episodes")
            return 0

        # 下载掉所有的电影
        for item in download_list:
            if item.type == MediaType.MOVIE:
                __download(item)

        # 电视剧整季匹配
        if need_tvs:
            # 先把整季缺失的拿出来，看是否刚好有所有季都满足的种子
            need_seasons = {}
            for need_tmdbid, need_tv in need_tvs.items():
                for tv in need_tv:
                    if not tv:
                        continue
                    if not tv.get("episodes"):
                        if not need_seasons.get(need_tmdbid):
                            need_seasons[need_tmdbid] = []
                        need_seasons[need_tmdbid].append(tv.get("season") or 1)
            # 查找整季包含的种子，只处理整季没集的种子或者是集数超过季的种子
            for need_tmdbid, need_season in need_seasons.items():
                for item in download_list:
                    if item.type == MediaType.MOVIE:
                        continue
                    item_season = item.get_season_list()
                    if item.get_episode_list():
                        continue
                    if need_tmdbid == item.tmdb_id:
                        if set(item_season).issubset(set(need_season)):
                            if len(item_season) == 1:
                                # 只有一季的可能是命名错误，需要打开种子鉴别，只有实际集数大于等于总集数才下载
                                torrent_episodes, torrent_path = self.get_torrent_episodes(
                                    url=item.enclosure,
                                    page_url=item.page_url)
                                if not torrent_episodes \
                                        or len(torrent_episodes) >= __get_season_episodes(need_tmdbid, item_season[0]):
                                    _, download_id = __download(download_item=item, torrent_file=torrent_path)
                                else:
                                    log.info(
                                        f"【Downloader】种子 {item.org_string} 未含集数信息，解析文件数为 {len(torrent_episodes)}")
                                    continue
                            else:
                                _, download_id = __download(item)
                            if download_id:
                                # 更新仍需季集
                                need_season = __update_seasons(tmdbid=need_tmdbid,
                                                               need=need_season,
                                                               current=item_season)
        # 电视剧季内的集匹配
        skipped_not_needed = 0
        if need_tvs:
            need_tv_list = list(need_tvs)
            for need_tmdbid in need_tv_list:
                need_tv = need_tvs.get(need_tmdbid)
                if not need_tv:
                    continue
                index = 0
                for tv in need_tv:
                    need_season = tv.get("season") or 1
                    need_episodes = tv.get("episodes")
                    total_episodes = tv.get("total_episodes")
                    # 缺失整季的转化为缺失集进行比较
                    if not need_episodes:
                        need_episodes = list(range(1, total_episodes + 1))
                    for item in download_list:
                        if item.type == MediaType.MOVIE:
                            continue
                        if item.tmdb_id == need_tmdbid:
                            # 判据与控重一致（片名 + 季集）：回退成功时实际下载的是
                            # 同名候选，此时原始项也算「已下过」，否则会被重复下载
                            if Torrent._media_name(item) in downloaded_names:
                                continue
                            # 只处理单季含集的种子
                            item_season = item.get_season_list()
                            if len(item_season) != 1:
                                continue
                            item_episodes = item.get_episode_list()
                            if not item_episodes:
                                continue
                            # 字幕组常用篇章号或全剧累计集号（如动画 S05E177，
                            # TMDB 却只有 S01），按 TMDB 真实分集表归一化后再判门槛。
                            normalized = self.media.normalize_tv_episodes(need_tmdbid,
                                                                          item_season[0],
                                                                          item_episodes)
                            if normalized:
                                norm_season, norm_eps, _ = normalized
                            else:
                                # 拿不到 TMDB 分集表时保留原判据，不让识别抖动挡住正常下载
                                norm_season, norm_eps = item_season[0], item_episodes
                            if norm_season != need_season:
                                continue
                            # 为需要集的子集才下载；不在缺失集的候选明确跳过，
                            # 避免「选中已下载集 -> 同名候选全败 -> 未下载到资源」这种
                            # 看起来像下载失败、实际是搜索结果不含缺失集的误导日志。
                            if not set(norm_eps).issubset(set(need_episodes)):
                                skipped_not_needed += 1
                                if skipped_not_needed <= 3:
                                    log.info("【Downloader】%s 归一化后为 %s，不在缺失集 %s，跳过"
                                             % (item.org_string, norm_eps, need_episodes))
                                continue
                            _, download_id = __download(item)
                            if download_id:
                                # 更新仍需集数（用归一化后的真实集号）
                                need_episodes = __update_episodes(tmdbid=need_tmdbid,
                                                                  need=need_episodes,
                                                                  seq=index,
                                                                  current=norm_eps)
                    index += 1
        if skipped_not_needed:
            log.info("【Downloader】季内集匹配共跳过 %s 条不在缺失集的候选（明细只记录前 3 条）"
                     % skipped_not_needed)

        # 仍然缺失的剧集，从整季中选择需要的集数文件下载，仅支持QB和TR
        if need_tvs:
            need_tv_list = list(need_tvs)
            for need_tmdbid in need_tv_list:
                need_tv = need_tvs.get(need_tmdbid)
                if not need_tv:
                    continue
                index = 0
                for tv in need_tv:
                    need_season = tv.get("season") or 1
                    need_episodes = tv.get("episodes")
                    if not need_episodes:
                        continue
                    for item in download_list:
                        if item.type == MediaType.MOVIE:
                            continue
                        if Torrent._media_name(item) in downloaded_names:
                            continue
                        if not need_episodes:
                            break
                        # 选中一个单季整季的或单季包括需要的所有集的
                        if item.tmdb_id == need_tmdbid \
                                and (not item.get_episode_list()
                                     or set(item.get_episode_list()).intersection(set(need_episodes))) \
                                and len(item.get_season_list()) == 1 \
                                and item.get_season_list()[0] == need_season:
                            # 检查种子看是否有需要的集
                            torrent_episodes, torrent_path = self.get_torrent_episodes(
                                url=item.enclosure,
                                page_url=item.page_url)
                            selected_episodes = set(torrent_episodes).intersection(set(need_episodes))
                            if not selected_episodes:
                                log.info("【Downloader】%s 没有需要的集，跳过..." % item.org_string)
                                continue
                            # 添加下载并暂停
                            downloader_id, download_id = __download(download_item=item,
                                                                    torrent_file=torrent_path,
                                                                    is_paused=True)
                            if not download_id:
                                continue
                            # 更新仍需集数
                            need_episodes = __update_episodes(tmdbid=need_tmdbid,
                                                              need=need_episodes,
                                                              seq=index,
                                                              current=selected_episodes)
                            # 设置任务只下载想要的文件
                            log.info("【Downloader】从 %s 中选取集：%s" % (item.org_string, selected_episodes))
                            self.set_files_status(tid=download_id,
                                                  need_episodes=selected_episodes,
                                                  downloader_id=downloader_id)
                            # 重新开始任务
                            log.info("【Downloader】%s 开始下载 " % item.org_string)
                            self.start_torrents(ids=download_id,
                                                downloader_id=downloader_id)
                            # 记录下载项
                            return_items.append(item)
                index += 1

        # 返回下载的资源，剩下没下完的
        return return_items, need_tvs

    def check_exists_medias(self, meta_info, no_exists=None, total_ep=None):
        """
        检查媒体库，查询是否存在，对于剧集同时返回不存在的季集信息
        :param meta_info: 已识别的媒体信息，包括标题、年份、季、集信息
        :param no_exists: 在调用该方法前已经存储的不存在的季集信息，有传入时该函数搜索的内容将会叠加后输出
        :param total_ep: 各季的总集数
        :return: 当前媒体是否缺失，各标题总的季集和缺失的季集，需要发送的消息
        """
        if not no_exists:
            no_exists = {}
        if not total_ep:
            total_ep = {}
        # 查找的季
        if not meta_info.begin_season:
            search_season = None
        else:
            search_season = meta_info.get_season_list()
        # 查找的集
        search_episode = meta_info.get_episode_list()
        if search_episode and not search_season:
            search_season = [1]

        # 返回的消息列表
        message_list = []
        if meta_info.type != MediaType.MOVIE:
            # 是否存在的标志
            return_flag = False
            # 搜索电视剧的信息
            tv_info = self.media.get_tmdb_info(mtype=MediaType.TV, tmdbid=meta_info.tmdb_id)
            if tv_info:
                # 传入检查季
                total_seasons = []
                if search_season:
                    for season in search_season:
                        if total_ep.get(season):
                            episode_num = total_ep.get(season)
                        else:
                            episode_num = self.media.get_tmdb_season_episodes_num(tv_info=tv_info, season=season)
                        if not episode_num:
                            log.info("【Downloader】%s 第%s季 不存在" % (meta_info.get_title_string(), season))
                            message_list.append("%s 第%s季 不存在" % (meta_info.get_title_string(), season))
                            continue
                        total_seasons.append({"season_number": season, "episode_count": episode_num})
                        log.info(
                            "【Downloader】%s 第%s季 共有 %s 集" % (meta_info.get_title_string(), season, episode_num))
                else:
                    # 共有多少季，每季有多少季
                    total_seasons = self.media.get_tmdb_tv_seasons(tv_info=tv_info)
                    log.info(
                        "【Downloader】%s %s 共有 %s 季" % (
                            meta_info.type.value, meta_info.get_title_string(), len(total_seasons)))
                    message_list.append(
                        "%s %s 共有 %s 季" % (meta_info.type.value, meta_info.get_title_string(), len(total_seasons)))
                # 没有得到总季数时，返回None
                if not total_seasons:
                    return_flag = None
                else:
                    # 查询缺少多少集
                    for season in total_seasons:
                        season_number = season.get("season_number")
                        episode_count = season.get("episode_count")
                        if not season_number or not episode_count:
                            continue
                        # 检查Emby
                        no_exists_episodes = self.mediaserver.get_no_exists_episodes(meta_info,
                                                                                     season_number,
                                                                                     episode_count)
                        # 没有配置Emby
                        if no_exists_episodes is None:
                            no_exists_episodes = self.filetransfer.get_no_exists_medias(meta_info,
                                                                                        season_number,
                                                                                        episode_count)
                        if no_exists_episodes:
                            # 排序
                            no_exists_episodes.sort()
                            # 缺失集初始化
                            if not no_exists.get(meta_info.tmdb_id):
                                no_exists[meta_info.tmdb_id] = []
                            # 缺失集提示文本
                            exists_tvs_str = "、".join(["%s" % tv for tv in no_exists_episodes])
                            # 存入总缺失集
                            if len(no_exists_episodes) >= episode_count:
                                no_item = {"season": season_number, "episodes": [], "total_episodes": episode_count}
                                log.info(
                                    "【Downloader】%s 第%s季 缺失 %s 集" % (
                                        meta_info.get_title_string(), season_number, episode_count))
                                if search_season:
                                    message_list.append(
                                        "%s 第%s季 缺失 %s 集" % (meta_info.title, season_number, episode_count))
                                else:
                                    message_list.append("第%s季 缺失 %s 集" % (season_number, episode_count))
                            else:
                                no_item = {"season": season_number, "episodes": no_exists_episodes,
                                           "total_episodes": episode_count}
                                log.info(
                                    "【Downloader】%s 第%s季 缺失集：%s" % (
                                        meta_info.get_title_string(), season_number, exists_tvs_str))
                                if search_season:
                                    message_list.append(
                                        "%s 第%s季 缺失集：%s" % (meta_info.title, season_number, exists_tvs_str))
                                else:
                                    message_list.append("第%s季 缺失集：%s" % (season_number, exists_tvs_str))
                            if no_item not in no_exists.get(meta_info.tmdb_id):
                                no_exists[meta_info.tmdb_id].append(no_item)
                            # 输入检查集
                            if search_episode:
                                # 有集数，肯定只有一季
                                if not set(search_episode).intersection(set(no_exists_episodes)):
                                    # 搜索的跟不存在的没有交集，说明都存在了
                                    msg = f"媒体库中已存在剧集：\n" \
                                          f" • {meta_info.get_title_string()} {meta_info.get_season_episode_string()}"
                                    log.info(f"【Downloader】{msg}")
                                    message_list.append(msg)
                                    return_flag = True
                                    break
                        else:
                            log.info("【Downloader】%s 第%s季 共%s集 已全部存在" % (
                                meta_info.get_title_string(), season_number, episode_count))
                            if search_season:
                                message_list.append(
                                    "%s 第%s季 共%s集 已全部存在" % (meta_info.title, season_number, episode_count))
                            else:
                                message_list.append(
                                    "第%s季 共%s集 已全部存在" % (season_number, episode_count))
            else:
                log.info("【Downloader】%s 无法查询到媒体详细信息" % meta_info.get_title_string())
                message_list.append("%s 无法查询到媒体详细信息" % meta_info.get_title_string())
                return_flag = None
            # 全部存在
            if return_flag is False and not no_exists.get(meta_info.tmdb_id):
                return_flag = True
            # 返回
            return return_flag, no_exists, message_list
        # 检查电影
        else:
            exists_movies = self.mediaserver.get_movies(meta_info.title, meta_info.year)
            if exists_movies is None:
                exists_movies = self.filetransfer.get_no_exists_medias(meta_info)
            if exists_movies:
                movies_str = "\n • ".join(["%s (%s)" % (m.get('title'), m.get('year')) for m in exists_movies])
                msg = f"媒体库中已存在电影：\n • {movies_str}"
                log.info(f"【Downloader】{msg}")
                message_list.append(msg)
                return True, {}, message_list
            return False, {}, message_list

    def get_files(self, tid, downloader_id=None):
        """
        获取种子文件列表
        """
        # 客户端
        _client = self.__get_client(downloader_id) if downloader_id else self.default_client
        if not _client:
            return []
        # 种子文件
        torrent_files = _client.get_files(tid)
        if not torrent_files:
            return []

        ret_files = []
        if _client.get_type() == DownloaderType.TR:
            for file_id, torrent_file in enumerate(torrent_files):
                ret_files.append({
                    "id": file_id,
                    "name": torrent_file.name,
                    "size": torrent_file.size
                })
        elif _client.get_type() == DownloaderType.QB:
            for torrent_file in torrent_files:
                ret_files.append({
                    "id": torrent_file.get("index"),
                    "name": torrent_file.get("name"),
                    "size": torrent_file.get("size")
                })

        return ret_files

    def set_files_status(self, tid, need_episodes, downloader_id=None):
        """
        设置文件下载状态，选中需要下载的季集对应的文件下载，其余不下载
        :param tid: 种子的hash或id
        :param need_episodes: 需要下载的文件的集信息
        :param downloader_id: 下载器ID
        :return: 返回选中的集的列表
        """
        sucess_epidised = []

        # 客户端
        if not downloader_id:
            downloader_id = self.default_downloader_id
        _client = self.__get_client(downloader_id)
        downloader_conf = self.get_downloader_conf(downloader_id)
        if not _client:
            return []
        # 种子文件
        torrent_files = self.get_files(tid=tid, downloader_id=downloader_id)
        if not torrent_files:
            return []
        if downloader_conf.get("type") == "transmission":
            files_info = {}
            for torrent_file in torrent_files:
                file_id = torrent_file.get("id")
                file_name = torrent_file.get("name")
                meta_info = MetaInfo(file_name)
                if not meta_info.get_episode_list():
                    selected = False
                else:
                    selected = set(meta_info.get_episode_list()).issubset(set(need_episodes))
                    if selected:
                        sucess_epidised = list(set(sucess_epidised).union(set(meta_info.get_episode_list())))
                if not files_info.get(tid):
                    files_info[tid] = {file_id: {'priority': 'normal', 'selected': selected}}
                else:
                    files_info[tid][file_id] = {'priority': 'normal', 'selected': selected}
            if sucess_epidised and files_info:
                _client.set_files(file_info=files_info)
        elif downloader_conf.get("type") == "qbittorrent":
            file_ids = []
            for torrent_file in torrent_files:
                file_id = torrent_file.get("id")
                file_name = torrent_file.get("name")
                meta_info = MetaInfo(file_name)
                if not meta_info.get_episode_list() or not set(meta_info.get_episode_list()).issubset(
                        set(need_episodes)):
                    file_ids.append(file_id)
                else:
                    sucess_epidised = list(set(sucess_epidised).union(set(meta_info.get_episode_list())))
            if sucess_epidised and file_ids:
                _client.set_files(torrent_hash=tid, file_ids=file_ids, priority=0)
        return sucess_epidised

    def get_download_dirs(self, setting=None):
        """
        返回下载器中设置的保存目录
        """
        if not setting:
            setting = self.default_download_setting_id
        # 查询下载设置
        download_setting = self.get_download_setting(sid=setting)
        downloader_conf = self.get_downloader_conf(download_setting.get("downloader"))
        if not downloader_conf:
            return []
        # download_dir 兜底成 []：老配置里该字段可能是 None（见 _load_download_dir）
        downloaddir = downloader_conf.get("download_dir") or []
        # 查询目录
        save_path_list = [attr.get("save_path") for attr in downloaddir if attr.get("save_path")]
        save_path_list.sort()
        return list(set(save_path_list))

    def get_download_visit_dirs(self):
        """
        返回所有下载器中设置的访问目录
        """
        download_dirs = []
        for downloader_conf in self.get_downloader_conf().values():
            download_dirs += downloader_conf.get("download_dir") or []
        visit_path_list = [attr.get("container_path") or attr.get("save_path") for attr in download_dirs if
                           attr.get("save_path")]
        visit_path_list.sort()
        return list(set(visit_path_list))

    @staticmethod
    def __log_torrent_management(plan, downloader_name, media_info):
        """
        按「种子管理模式」的回答输出一行日志

        判定全部来自 :func:`app.downloader.client.qbittorrent.resolve_torrent_management`，
        三种模式只在自己该说话的时候说话：

        * 默认模式 —— 不向下载器下发任何参数，因此**只记 info、绝不 warn**：
          「沿用下载器自身设置」是用户明确选的，没有任何「NAStool 的判断」需要报警。
        * 手动模式 —— 目录已下发记 info；没匹配到目录是真故障，记 warn。
        * 自动模式 —— 按分类 / 按目录都是正常路径，记 info；
          分类与目录都没有（只能用下载器默认保存路径）记 warn。
        """
        title = media_info.get_title_string()
        reason = plan.get("reason")
        if reason == "default_mode":
            log.info(f"【Downloader】下载器 {downloader_name} 种子管理模式为「默认」，"
                     f"不下发下载目录与分类，沿用下载器自身的设置：{title}")
        elif reason == "manual_dir":
            log.info(f"【Downloader】下载器 {downloader_name} 种子管理模式为「手动」，"
                     f"下发下载目录：{plan.get('save_path')} —— {title}")
        elif reason == "manual_no_dir":
            log.warn(f"【Downloader】下载器 {downloader_name} 种子管理模式为「手动」，"
                     f"但「下载目录设置」没有匹配到可用的「下载保存目录」，"
                     f"本次下载将落在下载器默认保存路径：{title}")
        elif reason == "auto_category":
            log.info(f"【Downloader】下载器 {downloader_name} 种子管理模式为「自动」，"
                     f"下发分类「{plan.get('category')}」，由下载器按该分类的保存路径落盘：{title}")
        elif reason == "auto_dir":
            log.info(f"【Downloader】下载器 {downloader_name} 种子管理模式为「自动」，"
                     f"本次没有解析出分类，改为下发下载目录：{plan.get('save_path')} —— {title}")
        else:
            log.warn(f"【Downloader】下载器 {downloader_name} 种子管理模式为「自动」，"
                     f"但既没有解析出分类、也没有匹配到「下载保存目录」，"
                     f"本次下载将落在下载器默认保存路径：{title}")

    def get_download_visit_dir(self, download_dir, downloader_id=None):
        """
        返回下载器中设置的访问目录
        """
        if not downloader_id:
            downloader_id = self.default_downloader_id
        downloader_conf = self.get_downloader_conf(downloader_id)
        _client = self.__get_client(downloader_id)
        if not _client:
            return ""
        true_path, _ = _client.get_replace_path(download_dir, downloader_conf.get("download_dir"))
        return true_path

    @staticmethod
    def __get_download_dir_info(media, downloaddir, skip_size_check=False):
        """
        根据媒体信息读取一个下载目录的信息
        """
        if media:
            for attr in downloaddir or []:
                if not attr:
                    continue
                if attr.get("type") and attr.get("type") != media.type.value:
                    continue
                if attr.get("category") and attr.get("category") != media.category:
                    continue
                # 「分类标签」列解析出的分类名：「自定义」就是填的值，「自动判定」
                # 按媒体类型推导。两者都没有、又没有保存目录时，这一行没有可用信息
                dir_category = resolve_dir_category(attr, media.type.value)
                if not attr.get("save_path") and not dir_category:
                    continue
                # 刷流的部分下载功能需要跳过目录检查，因为种子文件大小是动态确定的
                if not skip_size_check:
                    if (attr.get("container_path") or attr.get("save_path")) \
                            and os.path.exists(attr.get("container_path") or attr.get("save_path")) \
                            and media.size \
                            and SystemUtils.get_free_space(
                        attr.get("container_path") or attr.get("save_path")
                    ) < NumberUtils.get_size_gb(
                        StringUtils.num_filesize(media.size)
                    ):
                        log.info(f'{attr.get("save_path")} not have enough space')
                        continue
                return {
                    "path": attr.get("save_path"),
                    "category": dir_category,
                    "container_path": attr.get("container_path")
                }
        return {"path": None, "category": None}

    @staticmethod
    def __get_client_type(type_name):
        """
        根据名称返回下载器类型
        """
        if not type_name:
            return None
        for dict_type in DownloaderType:
            if dict_type.name == type_name or dict_type.value == type_name:
                return dict_type

    def get_torrent_episodes(self, url, page_url=None):
        """
        解析种子文件，获取集数
        :return: 集数列表、种子路径
        """
        site_info = self.sites.get_sites(siteurl=url)
        # 保存种子文件
        file_path, _, _, files, retmsg = Torrent().get_torrent_info(
            url=url,
            cookie=site_info.get("cookie"),
            ua=site_info.get("ua"),
            referer=page_url if site_info.get("referer") else None,
            proxy=site_info.get("proxy")
        )
        if not files:
            log.error("【Downloader】读取种子文件集数出错：%s" % retmsg)
            return [], None
        episodes = []
        for file in files:
            if os.path.splitext(file)[-1] not in RMT_MEDIAEXT:
                continue
            meta = MetaInfo(file)
            if not meta.begin_episode:
                continue
            episodes = list(set(episodes).union(set(meta.get_episode_list())))
        return episodes, file_path

    def get_download_setting(self, sid=None):
        """
        获取下载设置
        :return: 下载设置
        """
        # 更新预设
        preset_downloader_conf = self.get_downloader_conf(self.default_downloader_id)
        if preset_downloader_conf:
            self._download_settings["-1"]["downloader"] = self.default_downloader_id
            self._download_settings["-1"]["downloader_name"] = preset_downloader_conf.get("name")
            self._download_settings["-1"]["downloader_type"] = preset_downloader_conf.get("type")
        if not sid:
            return self._download_settings
        return self._download_settings.get(str(sid)) or {}

    def set_speed_limit(self, downloader_id=None, download_limit=None, upload_limit=None):
        """
        设置速度限制
        :param downloader_id: 下载器ID
        :param download_limit: 下载速度限制，单位KB/s
        :param upload_limit: 上传速度限制，单位kB/s
        """
        if not downloader_id:
            return
        _client = self.__get_client(downloader_id)
        if not _client:
            return
        try:
            download_limit = int(download_limit) if download_limit else 0
        except Exception as err:
            ExceptionUtils.exception_traceback(err)
            download_limit = 0
        try:
            upload_limit = int(upload_limit) if upload_limit else 0
        except Exception as err:
            ExceptionUtils.exception_traceback(err)
            upload_limit = 0
        _client.set_speed_limit(download_limit=download_limit, upload_limit=upload_limit)

    def get_downloader_conf(self, did=None):
        """
        获取下载器配置
        """
        if not did:
            return self._downloader_confs
        return self._downloader_confs.get(str(did))

    def get_downloader_conf_simple(self):
        """
        获取简化下载器配置
        """
        ret_dict = {}
        for downloader_conf in self.get_downloader_conf().values():
            ret_dict[str(downloader_conf.get("id"))] = {
                "id": downloader_conf.get("id"),
                "name": downloader_conf.get("name"),
                "type": downloader_conf.get("type"),
                "enabled": downloader_conf.get("enabled"),
            }
        return ret_dict

    def get_downloader(self, downloader_id=None):
        """
        获取下载器实例
        """
        if not downloader_id:
            return self.default_client
        return self.__get_client(downloader_id)

    def get_downloader(self, downloader_id=None):
        """
        获取下载器实例
        """
        if not downloader_id:
            return self.default_client
        return self.__get_client(downloader_id)

    def get_status(self, dtype=None, config=None):
        """
        测试下载器状态
        """
        if not config or not dtype:
            return False
        # 测试状态
        download_client = self.__build_class(ctype=dtype, conf=config)
        state = download_client.get_status() if download_client else False
        if not state:
            log.error(f"【Downloader】下载器连接测试失败")
        return state

    def recheck_torrents(self, downloader_id=None, ids=None):
        """
        下载控制：重新校验种子
        :param downloader_id: 下载器ID
        :param ids: 种子ID列表
        :return: 处理状态
        """
        if not ids:
            return False
        _client = self.__get_client(downloader_id) if downloader_id else self.default_client
        if not _client:
            return False
        return _client.recheck_torrents(ids)

    def stop_service(self):
        """
        停止服务
        """
        try:
            if self._scheduler:
                self._scheduler.remove_all_jobs()
                if self._scheduler.running:
                    self._scheduler.shutdown()
                self._scheduler = None
        except Exception as e:
            print(str(e))

    def get_download_history(self, date=None, hid=None, num=30, page=1):
        """
        获取下载历史记录
        """
        return self.dbhelper.get_download_history(date=date, hid=hid, num=num, page=page)

    def get_download_history_by_title(self, title):
        """
        根据标题查询下载历史记录
        :return:
        """
        return self.dbhelper.get_download_history_by_title(title=title) or []

    def get_download_history_by_downloader(self, downloader, download_id):
        """
        根据下载器和下载ID查询下载历史记录
        :return:
        """
        return self.dbhelper.get_download_history_by_downloader(downloader=downloader,
                                                                download_id=download_id)

    def update_downloader(self,
                          did,
                          name,
                          enabled,
                          dtype,
                          transfer,
                          only_nastool,
                          match_path,
                          rmt_mode,
                          config,
                          download_dir):
        """
        更新下载器
        """
        ret = self.dbhelper.update_downloader(
            did=did,
            name=name,
            enabled=enabled,
            dtype=dtype,
            transfer=transfer,
            only_nastool=only_nastool,
            match_path=match_path,
            rmt_mode=rmt_mode,
            config=config,
            download_dir=download_dir
        )
        self.init_config()
        return ret

    def delete_downloader(self, did):
        """
        删除下载器
        """
        ret = self.dbhelper.delete_downloader(did=did)
        self.init_config()
        return ret

    def check_downloader(self, did=None, transfer=None, only_nastool=None, enabled=None, match_path=None):
        """
        检查下载器
        """
        ret = self.dbhelper.check_downloader(did=did,
                                             transfer=transfer,
                                             only_nastool=only_nastool,
                                             enabled=enabled,
                                             match_path=match_path)
        self.init_config()
        return ret

    def delete_download_setting(self, sid):
        """
        删除下载设置
        """
        ret = self.dbhelper.delete_download_setting(sid=sid)
        self.init_config()
        return ret

    def update_download_setting(self,
                                sid,
                                name,
                                category,
                                tags,
                                is_paused,
                                upload_limit,
                                download_limit,
                                ratio_limit,
                                seeding_time_limit,
                                downloader):
        """
        更新下载设置
        """
        ret = self.dbhelper.update_download_setting(
            sid=sid,
            name=name,
            category=category,
            tags=tags,
            is_paused=is_paused,
            upload_limit=upload_limit,
            download_limit=download_limit,
            ratio_limit=ratio_limit,
            seeding_time_limit=seeding_time_limit,
            downloader=downloader
        )
        self.init_config()
        return ret

    def set_downloadspeed_limit(self, downloader_id, torrent_ids, limit):
        """
        设置种子的下载限速 kb/s
        """
        log.info(f"【Downloader】设置种子: %s 下载限速 %s" % (torrent_ids, limit))
        if not downloader_id:
            return
        _client = self.__get_client(downloader_id)
        if not _client:
            return

        _client.set_downloadspeed_limit(torrent_ids, limit)

    def fraction_download(self, fraction_rule, origin_limit, size, download_dir, downloader_id, download_id):
        """
        做种使用文件部分下载，开启最小化文件做种模式后使用
        fraction_rule: 部分下载规则
        size: rss 中种子总大小，后续会给出真实使用的大小
        :param download_dir: 下载目录
        :param origin_limit: 还有多少保种的体积没有使用
        return:
        result: 当前种子是否要触发下载
        real_size: 当前种子触发下载后，真实下载多大
        """
        gb2bytes = 1024*1024*1024
        log.info(f"【Downloader】部分下载开始, 剩余保种体积:%s GB" % str(round(origin_limit / gb2bytes, 2)))
        _client = self.__get_client(downloader_id)
        torrent_files = self.get_files(tid=download_id, downloader_id=downloader_id)
        downloader_conf = self.get_downloader_conf(downloader_id)
        if not torrent_files:
            return False, 0, "torrent content files get error"

        limit_size = size
        percent = 1
        # 根据规则挑选合适的文件
        try:
            if fraction_rule:
                before_range = fraction_rule.get("frac_before_range")
                before_percent = fraction_rule.get("frac_before_percent")
                after_range = fraction_rule.get("frac_after_range")
                if before_range and before_percent:
                    before_range_num = len(before_range.split(","))
                    before_percent_num = len(before_percent.split(","))
                    if before_range_num == before_percent_num:
                        target_range_index = -2
                        #
                        """
                        查找目标index，假设range为10,20,100，percent为 1, 0.5, 0.25
                        <10，index=-1, percent 为默认1，不裁切
                        10<size<20,index=0, percent=1
                        20<size<100,index=1, percent=0.5
                        100<size, index=-2, percent=0.25
                        """
                        before_range_array = before_range.split(",")
                        before_percent_array = before_percent.split(",")
                        for index in range(before_range_num):
                            if size <= int(before_range_array[index]) * gb2bytes:
                                target_range_index = index - 1
                                break
                        if target_range_index == -1:
                            # 命中最左边无界区间
                            percent = 1
                        elif target_range_index == -2:
                            # 命中最右边无界区间
                            percent = before_percent_array[before_range_num-1]
                        else:
                            percent = before_percent_array[target_range_index]

                        limit_size = size * float(percent)
                    else:
                        log.info(f"【部分下载】下载前设置区间个数不一致，range: {before_range} 个数{before_range_num} 和 percent: {before_percent} 个数{before_percent_num}，请修正！")

                # 计算后的尺寸限制
                if after_range:
                    if len(after_range.split(",")) == 2:
                        after_range_array = after_range.split(",")
                        limit_size = max(limit_size, int(after_range_array[0]) * gb2bytes)
                        limit_size = min(limit_size, int(after_range_array[1]) * gb2bytes)
                    else:
                        log.info(f"下载后设置格式错误，应该为 A,B 形式，请修正！")
        except Exception as e:
            ExceptionUtils.exception_traceback(e)
            log.error("【部分下载】部分下载规则参数出错：%s" % (str(e)))

        # 不要超过磁盘剩余空间，如果目录没找到，默认为0
        if not os.path.exists(download_dir):
            return False, 0, "下载目录不存在 %s，请检查磁盘空间或者是否挂载正常" %(str(download_dir))

        free_space = SystemUtils.get_free_space(download_dir)
        if free_space == 0:
            return False, 0, "%s 目录空间为 0，请检查磁盘空间或者是否挂载正常" % (str(download_dir))

        limit_size = min(origin_limit, limit_size)

        limit_size = min(limit_size, free_space * gb2bytes)

        # 计算出来的限制大小为0，跳过文件优先级处理
        if limit_size == 0:
            return False, 0, "torrent limit file size is 0"

        # for qb
        priority_info = {
            "high": [],
            "mid": [],
            "normal": [],
            "donotdownload": []
        }
        # for transmission
        transmission_priority_info = {}

        cur_size = 0
        for torrent_file in torrent_files:
            file_id = torrent_file.get("id")
            file_size = torrent_file.get("size")
            cur_size += file_size

            if cur_size > limit_size:
                priority_info['donotdownload'].append(file_id)
                transmission_priority_info[file_id] = {'priority': 'low', 'selected': False}
                # 加了当前文件超标了，不添加了，继续往下找合适的(多加的file_size记得减回去）
                cur_size -= file_size
                continue

            if cur_size < limit_size/3:
                priority_info['high'].append(file_id)
                transmission_priority_info[file_id] = {'priority': 'high', 'selected': True}
            elif cur_size < limit_size * 2 /3:
                priority_info['mid'].append(file_id)
                transmission_priority_info[file_id] = {'priority': 'normal', 'selected': True}
            elif cur_size <= limit_size:
                priority_info['normal'].append(file_id)
                transmission_priority_info[file_id] = {'priority': 'low', 'selected': True}

        log.info(f"【Downloader】部分下载添加文件: {priority_info}, 限制大小: {round(limit_size/gb2bytes, 2)}GB, 磁盘剩余空间: {round(free_space, 2)}GB")

        if downloader_conf.get("type") == "transmission":
            _client.set_files(file_info={download_id: transmission_priority_info})
        elif downloader_conf.get("type") == "qbittorrent":
            _client.set_files(torrent_hash=download_id, file_ids=priority_info['donotdownload'], priority=0)
            _client.set_files(torrent_hash=download_id, file_ids=priority_info['normal'], priority=1)
            _client.set_files(torrent_hash=download_id, file_ids=priority_info['mid'], priority=6)
            _client.set_files(torrent_hash=download_id, file_ids=priority_info['high'], priority=7)

        # 如果没有找到合适的文件，删除这个任务
        if cur_size == 0:
            return False, 0, "didn't find property files in torrent matched rule"

        return True, cur_size, "success"
