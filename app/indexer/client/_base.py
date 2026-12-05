import datetime
from abc import ABCMeta, abstractmethod

import log
from app.filter import Filter
from app.helper import ProgressHelper
from app.media import Media
from app.media.meta import MetaInfo
from app.utils.string_utils import StringUtils
from app.utils.types import MediaType, SearchType, ProgressKey
from config import Config
import jellyfish


# 「不匹配」的细分口径
#   老代码里「不匹配」是 4~7 个出口共用的大口袋，现场只能看到一个总数，
#   无法判断到底是名字太脏、TMDB 没条目、tmdbid 不一致，还是年份口径太严。
#   这里把每个出口分别计数并拼成一行短描述，供进度文案与日志展示。
#   ⚠ 只做统计与展示，不参与任何判定，不改动匹配结果。
_MATCH_FAIL_LABELS = [
    ("name", "名称脏"),
    ("ratio", "相似度低"),
    ("tmdb", "TMDB无条目"),
    ("id", "ID不符"),
    ("year", "年份不符"),
    ("season", "季不符"),
    ("sey", "季集年不符"),
]

# 子项 -> 可读的排查建议（用于「全部未通过」时的归因提示）
_MATCH_FAIL_HINTS = {
    "name": "种子名解析不出片名（发布组前缀/纯数字等），属正常损耗",
    "ratio": "种子名与媒体名相似度过低，多为译名或命名习惯差异",
    "tmdb": "种子名能解析但 TMDB 搜不到条目（检查 TMDB Key/网络，或该片无此译名）",
    "id": "识别到了条目但 tmdb_id 与所选卡片不一致（可能选错卡片，或站点上是另一部同名片）",
    "year": "年份不相等（卡片年份与资源年份不一致，年份为严格相等判断）",
    "season": "季号不匹配",
    "sey": "季/集/年份不匹配（is_torrent_match_sey 未通过，年份为严格相等判断）",
}


def _norm_year(value):
    """
    把年份归一化成可直接比较的字符串

    ⚠ 这个函数是给「类型不一致」擦屁股的，不是放松口径：

      · 种子名一侧走 MetaVideoV2 + guessit，guessit 返回的 year 是 **int**（1999）；
      · 目标媒体一侧由 set_tmdb_info 用 release_date[0:4] 赋值，是 **str**（"1999"）。

    两边直接 `==` 比较恒为 False，于是出现「种子名里明明写着 1999，
    却被判成『与 1999 年份不匹配』」——所有站点所有带年份的资源被全部误杀，
    现场表现就是「返回数据 N 条，不匹配 N 条（年份不符 N），有效 0」。

    这里只把两侧统一成字符串，比较口径仍然是**严格相等**，不多认一个年份。

    :param value: 任意形态的年份（int / str / None）
    :return: 归一化后的字符串，无法识别时返回空串
    """
    if value is None:
        return ""
    text = str(value).strip()
    if not text:
        return ""
    # 兼容 "1999-04-16"、"1999年" 这类带后缀的写法：只取前 4 位，且要求第 5 位不是数字
    # （"19996" 这种不成形的值保持原样，避免把 5 位数误截成 4 位后反而匹配上）
    if len(text) > 4 and text[:4].isdigit() and not text[4].isdigit():
        return text[:4]
    return text


def _retry_sey_without_subtitle(filter_obj, media_info, torrent_name, filter_args):
    """
    副标题篇章号覆盖标题季集时的兜底重判

    字幕组常在副标题里写「S05E177-E228」表示篇章，而标题写的是 TMDB 口径的
    「S01E195」。MetaInfo 解析时副标题优先，于是 S01E195 被整个盖成
    S05 + 52 集，随后被 is_torrent_match_sey 判「季集年不符」砍掉——
    现场就是站点明明有缺失集，搜索却返回 0 条有效资源。

    这里只用**不带副标题的原始标题**重解析一次季集，且只有修正后能通过
    原有校验才保留；否则立刻恢复原值，不放宽任何正常过滤。

    :return: True 表示已修正并保留；False 表示未改动 media_info
    """
    if not media_info or not torrent_name:
        return False
    try:
        raw = MetaInfo(title=torrent_name)
    except Exception:
        return False
    raw_seasons = raw.get_season_list()
    raw_episodes = raw.get_episode_list()
    if not raw_seasons or not raw_episodes:
        return False
    if raw_seasons == media_info.get_season_list() and raw_episodes == media_info.get_episode_list():
        return False
    current = (media_info.begin_season, media_info.end_season,
               media_info.begin_episode, media_info.end_episode)
    media_info.set_season(raw_seasons)
    media_info.set_episode(raw_episodes)
    if filter_obj.is_torrent_match_sey(media_info,
                                       filter_args.get("season"),
                                       filter_args.get("episode"),
                                       filter_args.get("year")):
        return True
    (media_info.begin_season, media_info.end_season,
     media_info.begin_episode, media_info.end_episode) = current
    return False


def _recheck_match_media(media_obj, meta_info, match_media, torrent_name, description):
    """
    缓存 ID 不符 / 重新识别失败时，用订阅标题复核种子原文

    与 RSS 层 v7.0.1 的复核同源：英文标题变体（撇号、空格、所有格）在 TMDB
    搜不到条目时，不能因此把种子丢掉。只要订阅的中/英文标题（繁简归一化后）
    出现在种子标题或副标题里，就按订阅的 TMDB 信息放行，季集仍取种子自身解析值。

    ⚠ 只用于**已有 match_media 上下文**的搜索路径，不给无目标的泛搜索放行。
    :return: 可放行的 media_info；复核不通过返回 None
    """
    if not match_media or not meta_info:
        return None
    text = StringUtils.to_simplified("%s %s" % (torrent_name or "", description or "")).lower()
    for value in (getattr(match_media, "org_string", None),
                  getattr(match_media, "original_title", None),
                  getattr(match_media, "title", None)):
        if not value:
            continue
        name = StringUtils.to_simplified(str(value).strip()).lower()
        if len(name) >= 2 and name in text:
            return media_obj.merge_media_info(meta_info, match_media)
    return None


def _bump_match_fail(detail: dict, key: str):
    """
    给「不匹配」的某个子项计数

    与 index_match_fail += 1 成对出现，保证 index_match_fail == 各子项之和。

    :param detail: 子项计数字典
    :param key: 子项键名，见 _MATCH_FAIL_LABELS
    """
    detail[key] = detail.get(key, 0) + 1


def _format_match_fail_detail(detail: dict) -> str:
    """
    把「不匹配」子项计数拼成一行短描述，如「（名称脏2/ID不符3/年份不符1）」

    全为 0 时返回空串，保证老格式（只有总数）不变。

    :param detail: 子项计数字典
    :return: 形如「（a1/b2）」的字符串，或空串
    """
    if not detail:
        return ""
    parts = ["%s%d" % (label, detail.get(key, 0))
             for key, label in _MATCH_FAIL_LABELS if detail.get(key)]
    return "（" + "/".join(parts) + "）" if parts else ""


def _dominant_match_fail_hint(detail: dict) -> str:
    """
    取占多数的那个「不匹配」子项，给出对应排查建议

    :param detail: 子项计数字典
    :return: 归因提示字符串，无数据时返回通用提示
    """
    if detail:
        key = max(detail, key=lambda k: detail.get(k, 0))
        if detail.get(key):
            return _MATCH_FAIL_HINTS.get(key, "结果与媒体信息不匹配")
    return "结果与媒体信息不匹配（名称/年份/季集对不上，可能是译名差异）"

class _IIndexClient(metaclass=ABCMeta):
    # 索引器ID
    client_id = ""
    # 索引器类型
    client_type = ""
    # 索引器名称
    client_name = "Indexer"

    media = None
    progress = None
    filter = None
    recognize_enhance_enable = False

    def __init__(self):
        self.media = Media()
        self.filter = Filter()
        self.progress = ProgressHelper()
        laboratory = Config().get_config("laboratory")
        if laboratory:
            self.recognize_enhance_enable = laboratory.get("recognize_enhance_enable", False) or False

    @abstractmethod
    def match(self, ctype):
        """
        匹配实例
        """
        pass

    @abstractmethod
    def get_status(self):
        """
        检查连通性
        """
        pass

    @abstractmethod
    def get_type(self):
        """
        获取类型
        """
        pass

    @abstractmethod
    def get_indexers(self):
        """
        :return:  indexer 信息 [(indexerId, indexerName, url)]
        """
        pass

    @abstractmethod
    def search(self, order_seq,
               indexer,
               key_word,
               filter_args: dict,
               match_media,
               in_from: SearchType):
        """
        根据关键字多线程搜索
        """
        pass

    def check_if_alpha(self, s):
        if s.isalpha():
            return True
        if s.isdigit():
            return True
        return False

    def is_indebug(self):
        loglevel = Config().get_config('app').get('loglevel') or "info"
        if loglevel == "debug":
            return True
        return False

    def get_similarity(self, meta_name, match_media, torrent_name, description):
        en_title = self.media.get_tmdb_us_title(match_media.tmdb_info)
        if match_media.original_title in torrent_name or \
                match_media.org_string in torrent_name or \
                en_title in torrent_name:
            return 1
        ratio = jellyfish.jaro_similarity(meta_name, en_title)
        log.debug(f"【{self.client_name}】{meta_name} 与 {en_title} 相似度为 {ratio}")
        ratio2 = jellyfish.jaro_similarity(meta_name, match_media.original_title)
        ratio = max(ratio2, ratio)
        log.debug(f"【{self.client_name}】{meta_name} 与 {match_media.original_title} 相似度为 {ratio2}")
        if ratio > 0.95:
            return 1
        else:
            if match_media.original_title in description or \
                    match_media.org_string in description or \
                    en_title in description:
                return 1
            elif ratio > 0.45:
                return 0
            elif ratio > 0:
                return -1

    def __tmdb_info_year_match(self, tmdb_info, target_year):
        """
        判断一条 TMDB 候选条目的年份是否与目标年份一致

        在线复核拿到的候选是按「名称」搜出来的，可能混入同名不同年的条目
        （重启版、同一译名下的另一部片）。这类条目名字相似度照样能过阈值，
        最终会撞在 tmdb_id 比对上被记成「ID 不符」，用户看到的是一大堆无从下手的失败。

        这里只做一件事：把年份不一致的候选提前剔除掉。
        电影看 release_date、剧集看 first_air_date，取不到年份的候选**放行**
        （宁可交给后面的 id 比对，也不要因为 TMDB 缺字段而误杀）。

        :param tmdb_info: TMDB 搜索结果中的一条
        :param target_year: 目标媒体的年份
        :return: 是否通过年份预筛
        """
        info_year = tmdb_info.get("release_date") or tmdb_info.get("first_air_date")
        if not info_year:
            return True
        return _norm_year(info_year) == _norm_year(target_year)

    def season_match(self, meta_info, media_info):
        # 如果没有解析到，默认返回 True, season 0 表示特别篇
        log.debug(f"【{self.client_name}】解析到：begin: {meta_info.begin_season}, end: {meta_info.end_season}")
        match = True
        if meta_info.begin_season:
            if meta_info.begin_season >= 1 and meta_info.begin_season <= media_info.tmdb_info.number_of_seasons:
                match = True
            else:
                match = False
                log.debug(f"【{self.client_name}】begin season {meta_info.begin_season} not match")
                return match
        if meta_info.end_season:
            if meta_info.end_season >= 1 and meta_info.end_season <= media_info.tmdb_info.number_of_seasons:
                match = True
            else:
                log.debug(f"【{self.client_name}】end season {meta_info.end_season} not match")
                match = False

        return match

    def year_match(self, meta_info, media_info):
        log.debug(f"【{self.client_name}】解析到：year: {meta_info.year}")
        match = True
        if meta_info.year:
            match = False
            for season in media_info.tmdb_info.seasons:
                if season.air_date:
                    year = season.air_date[0:4]
                    # 年份必须跨类型比较：种子名侧是 int（guessit 解析），TMDB 侧是 str（air_date[0:4]）
                    if _norm_year(meta_info.year) == _norm_year(year):
                        return True

        return match

    def filter_search_results_local_for_tv(self, result_array: list,
                              order_seq,
                              indexer,
                              filter_args: dict,
                              match_media,
                              start_time):
        """
        从搜索结果中匹配符合资源条件的记录
        """
        starttime = datetime.datetime.now()
        ret_array = []
        index_sucess = 0
        index_rule_fail = 0
        index_match_fail = 0
        index_error = 0
        matched_torrent = []
        # 「不匹配」的子项计数（只用于展示，sum 恒等于 index_match_fail）
        match_fail_detail = {}
        cached_tmdb_infos = None
        cached_en_info = None
        cached_cn_info = None
        cached_pinyin_info = None

        if self.is_indebug():
            self.print_result_array(result_array)
        log.debug(f"local tv match start")
        for item in result_array:
            try:
                # 名称
                torrent_name = item.get('title')
                # 描述
                description = item.get('description')
                if not torrent_name:
                    index_error += 1
                    continue
                enclosure = item.get('enclosure')
                size = item.get('size')
                seeders = item.get('seeders')
                peers = item.get('peers')
                page_url = item.get('page_url')
                uploadvolumefactor = round(float(item.get('uploadvolumefactor')), 1) if item.get(
                    'uploadvolumefactor') is not None else 1.0
                downloadvolumefactor = round(float(item.get('downloadvolumefactor')), 1) if item.get(
                    'downloadvolumefactor') is not None else 1.0
                imdbid = item.get("imdbid")
                labels = item.get("labels")
                # 全匹配模式下，非公开站点，过滤掉做种数为0的
                if filter_args.get("seeders") and not indexer.public and str(seeders) == "0":
                    log.info(f"【{self.client_name}】{torrent_name} 做种数为0")
                    index_rule_fail += 1
                    continue
                # 识别种子名称
                meta_info = MetaInfo(title=torrent_name, subtitle=f"{labels} {description}")
                # en_title = self.media.get_tmdb_us_title(match_media.tmdb_info)

                if not meta_info.get_name():
                    log.info(f"【{self.client_name}】{torrent_name} 无法识别到名称")
                    index_match_fail += 1
                    _bump_match_fail(match_fail_detail, "name")
                    continue

                if self.season_match(meta_info, match_media):
                    if self.year_match(meta_info, match_media):
                        # 如果识别到年份：
                        if meta_info.year:
                            ratio = self.get_similarity(meta_info.get_name(), match_media, torrent_name, description)
                            # 年份，季匹配，名称相似度高，中，都认为通过
                            if ratio >= 0:
                                pass
                            else:
                                log.info(
                                    f"【{self.client_name}】{torrent_name} 与 {match_media.original_title} 相似度太低，忽略")
                                index_match_fail += 1
                                _bump_match_fail(match_fail_detail, "ratio")
                                continue
                        # 未识别到年份，高通过，中低走在线
                        else:
                            ratio = self.get_similarity(meta_info.get_name(), match_media, torrent_name, description)
                            if ratio >= 1:
                                pass
                            elif ratio >= 0:
                                # 在线匹配
                                log.info(f"【{self.client_name}】{torrent_name}, try using online match")
                                # search tmdb same name，and filter again
                                if not cached_tmdb_infos:
                                    log.info(f"search tmdb for filter")
                                    en_title = self.media.get_tmdb_us_title(match_media.tmdb_info)
                                    # 带上年份一起查：这里本来就是因为种子名解析不出年份才来做在线复核，
                                    # 不带年份会让 TMDB 返回一堆同名无关条目（重启版、同译名另一部片），
                                    # 它们名字相似度照样能过 0.95，最后全部撞在 tmdb_id 比对上被判「不符」。
                                    cached_tmdb_infos = self.media.get_tmdb_infos(title=en_title,
                                                                                  year=match_media.year,
                                                                                  mtype=match_media.type,
                                                                                  page=1)
                                    if not cached_tmdb_infos:
                                        log.info(
                                            f"【{self.client_name}】{torrent_name} 未在 tmdb 中发现匹配 {en_title} 信息")

                                max_length_tmdb_info = []
                                max_ratio = 0.0
                                for info in cached_tmdb_infos:
                                    title = info.get('title')
                                    if not title:
                                        title = info.get('original_name')
                                    if not title:
                                        title = info.get('name')
                                    # 候选年份预筛：目标媒体有年份时，只认同年候选。
                                    # TMDB 的 year 查询并非严格过滤（无该年条目时会放宽返回），
                                    # 所以这里再卡一道，避免把同名不同年的条目放进 id 比对环节。
                                    if match_media.year and not self.__tmdb_info_year_match(info, match_media.year):
                                        log.debug(
                                            f"【{self.client_name}】{torrent_name} 候选 {title} "
                                            f"年份与 {match_media.year} 不符，跳过")
                                        continue
                                    # release_date 2016-01-01
                                    # release_year = info.get('release_date').split('-')[0]
                                    # tmdb_id = info.get('id')

                                    if title in torrent_name:
                                        # 英文 title 在种子名中，应该要与其他字母隔开，否则会误识别，比如 Prstas 2060p 不能识别为 Prstas 2
                                        if self.check_if_alpha(torrent_name[torrent_name.index(title) + len(title)]):
                                            log.debug(
                                                f"【{self.client_name}】{torrent_name} 识别 {title} 失败 ")
                                            continue

                                        ratio = jellyfish.jaro_similarity(meta_info.get_name(), title)
                                        if ratio <= 0.95:
                                            # 在线匹配使用高精度匹配，如果不满足，直接跳过（因为本身搜索是模糊的，所以匹配要精确才行）
                                            log.debug(
                                                f"【{self.client_name}】{meta_info.get_name()} 与 {title} 相似度太低，跳过")
                                            continue
                                        if ratio > max_ratio:
                                            max_length_tmdb_info.clear()
                                            max_length_tmdb_info.append(info)
                                            max_ratio = ratio
                                        elif ratio == max_ratio:
                                            max_length_tmdb_info.append(info)

                                found_matched = False
                                for matched_tmdb_info in max_length_tmdb_info:
                                    title = matched_tmdb_info.get('title')
                                    tmdb_id = matched_tmdb_info.get('id')
                                    if matched_tmdb_info["id"] == match_media.tmdb_info['id']:
                                        log.info(
                                            f"【{self.client_name}】{torrent_name} 与 {title} 名称匹配，tmdbid 匹配: ${tmdb_id}， 匹配成功")
                                        found_matched = True
                                        break
                                    else:
                                        log.info(
                                            f"【{self.client_name}】{torrent_name} 与 {title} 名称匹配，但 tmdbid 为: ${tmdb_id}， 匹配失败")
                                        index_match_fail += 1
                                        _bump_match_fail(match_fail_detail, "id")

                                if not found_matched:
                                    index_match_fail += 1
                                    _bump_match_fail(match_fail_detail, "tmdb")
                                    continue
                                else:
                                    continue
                    else:
                        log.info(
                            f"【{self.client_name}】{torrent_name} 与 {match_media.original_title} 年份不匹配，忽略")
                        index_match_fail += 1
                        _bump_match_fail(match_fail_detail, "year")
                        continue
                else:
                    log.info(
                        f"【{self.client_name}】{torrent_name} 与 {match_media.original_title} 季不匹配，忽略")
                    index_match_fail += 1
                    _bump_match_fail(match_fail_detail, "season")
                    continue

                # 大小及促销等
                meta_info.set_torrent_info(size=size,
                                           imdbid=imdbid,
                                           upload_volume_factor=uploadvolumefactor,
                                           download_volume_factor=downloadvolumefactor,
                                           labels=labels)

                # 先过滤掉可以明确的类型
                if meta_info.type == MediaType.TV and filter_args.get("type") == MediaType.MOVIE:
                    log.info(
                        f"【{self.client_name}】{torrent_name} 是 {meta_info.type.value}，"
                        f"不匹配类型：{filter_args.get('type').value}")
                    index_rule_fail += 1
                    continue
                # 检查订阅过滤规则匹配
                match_flag, res_order, match_msg = self.filter.check_torrent_filter(
                    meta_info=meta_info,
                    filter_args=filter_args,
                    uploadvolumefactor=uploadvolumefactor,
                    downloadvolumefactor=downloadvolumefactor)
                if not match_flag:
                    log.info(f"【{self.client_name}】{match_msg}")
                    index_rule_fail += 1
                    continue
                # 识别媒体信息
                if not match_media:
                    # 不过滤
                    media_info = meta_info
                else:
                    media_info = self.media.merge_media_info(meta_info, match_media)

                    # 过滤类型
                    if filter_args.get("type"):
                        if (filter_args.get("type") == MediaType.TV and media_info.type == MediaType.MOVIE) \
                                or (filter_args.get("type") == MediaType.MOVIE and media_info.type == MediaType.TV):
                            log.info(
                                f"【{self.client_name}】{torrent_name} 是 {media_info.type.value}/"
                                f"{media_info.tmdb_id}，不是 {filter_args.get('type').value}")
                            index_rule_fail += 1
                            continue
                    # 洗版
                    if match_media.over_edition:
                        # 季集不完整的资源不要
                        '''if media_info.type != MediaType.MOVIE \
                                and media_info.get_episode_list():
                            log.info(f"【{self.client_name}】"
                                     f"{media_info.get_title_string()}{media_info.get_season_string()} "
                                     f"正在洗版，过滤掉季集不完整的资源：{torrent_name} {description}")
                            continue'''
                        # 检查优先级是否更好
                        if match_media.res_order \
                                and int(res_order) <= int(match_media.res_order):
                            log.info(
                                f"【{self.client_name}】"
                                f"{media_info.get_title_string()}{media_info.get_season_string()} "
                                f"正在洗版，已洗版优先级：{100 - int(match_media.res_order)}，"
                                f"当前资源优先级：{100 - int(res_order)}，"
                                f"跳过低优先级或同优先级资源：{torrent_name}"
                            )
                            continue
                # 检查标题是否匹配季、集、年
                sey_ok = self.filter.is_torrent_match_sey(media_info,
                                                          filter_args.get("season"),
                                                          filter_args.get("episode"),
                                                          filter_args.get("year"))
                if not sey_ok and _retry_sey_without_subtitle(self.filter, media_info,
                                                               torrent_name, filter_args):
                    sey_ok = True
                    log.info(f"【{self.client_name}】{torrent_name} 副标题篇章号与标题季集冲突，"
                             f"已按原始标题修正为 {media_info.get_season_episode_string()}")
                if not sey_ok:
                    log.info(
                        f"【{self.client_name}】{torrent_name} 识别为 {media_info.type.value}/"
                        f"{media_info.get_title_string()}/{media_info.get_season_episode_string()} 不匹配季/集/年份")
                    index_match_fail += 1
                    _bump_match_fail(match_fail_detail, "sey")
                    continue

                # 匹配到了
                log.info(
                    f"【{self.client_name}】{torrent_name} {description} 识别为 {media_info.get_title_string()} "
                    f"{media_info.get_season_episode_string()} 匹配成功")
                media_info.set_torrent_info(site=indexer.name,
                                            site_order=order_seq,
                                            enclosure=enclosure,
                                            res_order=res_order,
                                            filter_rule=filter_args.get("rule"),
                                            size=size,
                                            seeders=seeders,
                                            peers=peers,
                                            description=description,
                                            page_url=page_url,
                                            upload_volume_factor=uploadvolumefactor,
                                            download_volume_factor=downloadvolumefactor)
                if media_info not in ret_array:
                    index_sucess += 1
                    matched_torrent.append(torrent_name)
                    ret_array.append(media_info)
                else:
                    index_rule_fail += 1
            except Exception as err:
                # 以前这里只 print 到 stdout：异常既不入日志也不计数，
                # 出错的种子凭空消失，现场只看到「有效 0、错误 0」，
                # 无法判断是「站点真没有」还是「程序内部报错」。
                index_error += 1
                log.error(f"【{self.client_name}】{locals().get('torrent_name', '')} 处理出错：{err}")
        # 循环结束
        # 计算耗时
        end_time = datetime.datetime.now()
        log.info(
            f"Local:【{self.client_name}】{indexer.name} {len(result_array)} 条数据中，"
            f"过滤 {index_rule_fail}，"
            f"不匹配 {index_match_fail}{_format_match_fail_detail(match_fail_detail)}，"
            f"错误 {index_error}，"
            f"有效 {index_sucess}，"
            f"耗时 {(end_time - start_time).seconds} 秒"
            f"匹配耗时 {(end_time - starttime).seconds} 秒"
        )
        self.progress.update(ptype=ProgressKey.Search,
                             text=f"{indexer.name} {len(result_array)} 条数据中，"
                                  f"过滤 {index_rule_fail}，"
                                  f"不匹配 {index_match_fail}{_format_match_fail_detail(match_fail_detail)}，"
                                  f"错误 {index_error}，"
                                  f"有效 {index_sucess}，"
                                  f"耗时 {(end_time - start_time).seconds} 秒"
                                  f"匹配耗时 {(end_time - starttime).seconds} 秒"
                             )

        log.debug(f"ret_array local")
        if self.is_indebug():
            self.print_ret_array(matched_torrent)
        return ret_array
    def filter_search_results_local(self, result_array: list,
                              order_seq,
                              indexer,
                              filter_args: dict,
                              match_media,
                              start_time):
        """
        从搜索结果中匹配符合资源条件的记录
        """
        starttime = datetime.datetime.now()
        ret_array = []
        index_sucess = 0
        index_rule_fail = 0
        index_match_fail = 0
        index_error = 0
        matched_torrent = []
        # 「不匹配」的子项计数（只用于展示，sum 恒等于 index_match_fail）
        match_fail_detail = {}
        cached_tmdb_infos = None
        cached_en_info = None
        cached_cn_info = None
        cached_pinyin_info = None

        log.debug(f"movie match start")
        if self.is_indebug():
            self.print_result_array(result_array)
        for item in result_array:
            try:
                # 名称
                torrent_name = item.get('title')
                # 描述
                description = item.get('description')
                if not torrent_name:
                    index_error += 1
                    continue
                enclosure = item.get('enclosure')
                size = item.get('size')
                seeders = item.get('seeders')
                peers = item.get('peers')
                page_url = item.get('page_url')
                uploadvolumefactor = round(float(item.get('uploadvolumefactor')), 1) if item.get(
                    'uploadvolumefactor') is not None else 1.0
                downloadvolumefactor = round(float(item.get('downloadvolumefactor')), 1) if item.get(
                    'downloadvolumefactor') is not None else 1.0
                imdbid = item.get("imdbid")
                labels = item.get("labels")
                # 全匹配模式下，非公开站点，过滤掉做种数为0的
                if filter_args.get("seeders") and not indexer.public and str(seeders) == "0":
                    log.info(f"【{self.client_name}】{torrent_name} 做种数为0")
                    index_rule_fail += 1
                    continue
                # 识别种子名称
                meta_info = MetaInfo(title=torrent_name, subtitle=f"{labels} {description}")
                # en_title = self.media.get_tmdb_us_title(match_media.tmdb_info)

                if not meta_info.get_name():
                    log.info(f"【{self.client_name}】{torrent_name} 无法识别到名称")
                    index_match_fail += 1
                    _bump_match_fail(match_fail_detail, "name")
                    continue

                if meta_info.year:
                    if _norm_year(meta_info.year) == _norm_year(match_media.year):
                        ratio = self.get_similarity(meta_info.get_name(), match_media, torrent_name, description)
                        # 年份相同，相似度，中，高，都认为通过
                        if ratio >= 0:
                            pass
                        else:
                            log.info(f"【{self.client_name}】{torrent_name} 与 {match_media.original_title} 相似度太低，忽略")
                            index_match_fail += 1
                            _bump_match_fail(match_fail_detail, "ratio")
                            continue
                    else:
                        # 两侧年份都打出来。老文案只有「与 1999 年份不匹配」，
                        # 当种子名里也写着 1999 时，现场完全看不出问题出在哪。
                        log.info(f"【{self.client_name}】{torrent_name} 资源年份 {meta_info.year} "
                                 f"与目标年份 {match_media.year} 不匹配")
                        index_match_fail += 1
                        _bump_match_fail(match_fail_detail, "year")
                        continue
                else:
                    ratio = self.get_similarity(meta_info.get_name(), match_media, torrent_name, description)
                    if ratio >= 1:
                        pass
                    elif ratio >= 0:
                        # 在线匹配
                        # search tmdb same name，and filter again
                        if not cached_tmdb_infos:
                            log.info(f"search tmdb for filter")
                            en_title = self.media.get_tmdb_us_title(match_media.tmdb_info)
                            # 同年份一起查，理由见 filter_search_results_local_for_tv 中同名注释
                            cached_tmdb_infos = self.media.get_tmdb_infos(title=en_title,
                                                                          year=match_media.year,
                                                                          mtype=match_media.type,
                                                                          page=1)
                            if not cached_tmdb_infos:
                                log.info(
                                    f"【{self.client_name}】{torrent_name} 未在 tmdb 中发现匹配 {en_title} 信息")

                        max_length_tmdb_info = []
                        max_ratio = 0.0
                        for info in cached_tmdb_infos:
                            title = info.get('title')
                            # 候选年份预筛，理由见 filter_search_results_local_for_tv 中同名注释
                            if match_media.year and not self.__tmdb_info_year_match(info, match_media.year):
                                log.debug(
                                    f"【{self.client_name}】{torrent_name} 候选 {title} "
                                    f"年份与 {match_media.year} 不符，跳过")
                                continue
                            # release_date 2016-01-01
                            # release_year = info.get('release_date').split('-')[0]
                            # tmdb_id = info.get('id')

                            if title in torrent_name:
                                # 英文 title 在种子名中，应该要与其他字母隔开，否则会误识别，比如 Prstas 2060p 不能识别为 Prstas 2
                                if self.check_if_alpha(torrent_name[torrent_name.index(title) + len(title)]):
                                    log.debug(
                                        f"【{self.client_name}】{torrent_name} 识别 {title} 失败 ")
                                    continue

                                ratio = jellyfish.jaro_similarity(meta_info.get_name(), title)
                                if ratio <= 0.95:
                                    # 在线匹配使用高精度匹配，如果不满足，直接跳过（因为本身搜索是模糊的，所以匹配要精确才行）
                                    log.debug(
                                        f"【{self.client_name}】{meta_info.get_name()} 与 {title} 相似度太低，跳过")
                                    continue
                                if ratio > max_ratio:
                                    max_length_tmdb_info.clear()
                                    max_length_tmdb_info.append(info)
                                    max_ratio = ratio
                                elif ratio == max_ratio:
                                    max_length_tmdb_info.append(info)

                        found_matched = False
                        for matched_tmdb_info in max_length_tmdb_info:
                            title = matched_tmdb_info.get('title')
                            tmdb_id = matched_tmdb_info.get('id')
                            if matched_tmdb_info["id"] == match_media.tmdb_info['id']:
                                log.info(
                                    f"【{self.client_name}】{torrent_name} 与 {title} 名称匹配，tmdbid 匹配: ${tmdb_id}， 匹配成功")
                                found_matched = True
                                break
                            else:
                                log.info(
                                    f"【{self.client_name}】{torrent_name} 与 {title} 名称匹配，但 tmdbid 为: ${tmdb_id}， 匹配失败")
                                index_match_fail += 1
                                _bump_match_fail(match_fail_detail, "id")

                        if not found_matched:
                            index_match_fail += 1
                            _bump_match_fail(match_fail_detail, "tmdb")
                            continue
                        else:
                            continue

                # 大小及促销等
                meta_info.set_torrent_info(size=size,
                                           imdbid=imdbid,
                                           upload_volume_factor=uploadvolumefactor,
                                           download_volume_factor=downloadvolumefactor,
                                           labels=labels)

                # 先过滤掉可以明确的类型
                if meta_info.type == MediaType.TV and filter_args.get("type") == MediaType.MOVIE:
                    log.info(
                        f"【{self.client_name}】{torrent_name} 是 {meta_info.type.value}，"
                        f"不匹配类型：{filter_args.get('type').value}")
                    index_rule_fail += 1
                    continue
                # 检查订阅过滤规则匹配
                match_flag, res_order, match_msg = self.filter.check_torrent_filter(
                    meta_info=meta_info,
                    filter_args=filter_args,
                    uploadvolumefactor=uploadvolumefactor,
                    downloadvolumefactor=downloadvolumefactor)
                if not match_flag:
                    log.info(f"【{self.client_name}】{match_msg}")
                    index_rule_fail += 1
                    continue
                # 识别媒体信息
                if not match_media:
                    # 不过滤
                    media_info = meta_info
                else:
                    media_info = self.media.merge_media_info(meta_info, match_media)

                    # 过滤类型
                    if filter_args.get("type"):
                        if (filter_args.get("type") == MediaType.TV and media_info.type == MediaType.MOVIE) \
                                or (filter_args.get("type") == MediaType.MOVIE and media_info.type == MediaType.TV):
                            log.info(
                                f"【{self.client_name}】{torrent_name} 是 {media_info.type.value}/"
                                f"{media_info.tmdb_id}，不是 {filter_args.get('type').value}")
                            index_rule_fail += 1
                            continue
                    # 洗版
                    if match_media.over_edition:
                        # 季集不完整的资源不要
                        '''if media_info.type != MediaType.MOVIE \
                                and media_info.get_episode_list():
                            log.info(f"【{self.client_name}】"
                                     f"{media_info.get_title_string()}{media_info.get_season_string()} "
                                     f"正在洗版，过滤掉季集不完整的资源：{torrent_name} {description}")
                            continue'''
                        # 检查优先级是否更好
                        if match_media.res_order \
                                and int(res_order) <= int(match_media.res_order):
                            log.info(
                                f"【{self.client_name}】"
                                f"{media_info.get_title_string()}{media_info.get_season_string()} "
                                f"正在洗版，已洗版优先级：{100 - int(match_media.res_order)}，"
                                f"当前资源优先级：{100 - int(res_order)}，"
                                f"跳过低优先级或同优先级资源：{torrent_name}"
                            )
                            continue
                # 检查标题是否匹配季、集、年
                sey_ok = self.filter.is_torrent_match_sey(media_info,
                                                          filter_args.get("season"),
                                                          filter_args.get("episode"),
                                                          filter_args.get("year"))
                if not sey_ok and _retry_sey_without_subtitle(self.filter, media_info,
                                                               torrent_name, filter_args):
                    sey_ok = True
                    log.info(f"【{self.client_name}】{torrent_name} 副标题篇章号与标题季集冲突，"
                             f"已按原始标题修正为 {media_info.get_season_episode_string()}")
                if not sey_ok:
                    log.info(
                        f"【{self.client_name}】{torrent_name} 识别为 {media_info.type.value}/"
                        f"{media_info.get_title_string()}/{media_info.get_season_episode_string()} 不匹配季/集/年份")
                    index_match_fail += 1
                    _bump_match_fail(match_fail_detail, "sey")
                    continue

                # 匹配到了
                log.info(
                    f"【{self.client_name}】{torrent_name} {description} 识别为 {media_info.get_title_string()} "
                    f"{media_info.get_season_episode_string()} 匹配成功")
                media_info.set_torrent_info(site=indexer.name,
                                            site_order=order_seq,
                                            enclosure=enclosure,
                                            res_order=res_order,
                                            filter_rule=filter_args.get("rule"),
                                            size=size,
                                            seeders=seeders,
                                            peers=peers,
                                            description=description,
                                            page_url=page_url,
                                            upload_volume_factor=uploadvolumefactor,
                                            download_volume_factor=downloadvolumefactor)
                if media_info not in ret_array:
                    index_sucess += 1
                    matched_torrent.append(torrent_name)
                    ret_array.append(media_info)
                else:
                    index_rule_fail += 1
            except Exception as err:
                # 以前这里只 print 到 stdout：异常既不入日志也不计数，
                # 出错的种子凭空消失，现场只看到「有效 0、错误 0」，
                # 无法判断是「站点真没有」还是「程序内部报错」。
                index_error += 1
                log.error(f"【{self.client_name}】{locals().get('torrent_name', '')} 处理出错：{err}")
        # 循环结束
        # 计算耗时
        end_time = datetime.datetime.now()
        log.info(
            f"Local:【{self.client_name}】{indexer.name} {len(result_array)} 条数据中，"
            f"过滤 {index_rule_fail}，"
            f"不匹配 {index_match_fail}{_format_match_fail_detail(match_fail_detail)}，"
            f"错误 {index_error}，"
            f"有效 {index_sucess}，"
            f"耗时 {(end_time - start_time).seconds} 秒"
            f"匹配耗时 {(end_time - starttime).seconds} 秒"
        )
        self.progress.update(ptype=ProgressKey.Search,
                             text=f"{indexer.name} {len(result_array)} 条数据中，"
                                  f"过滤 {index_rule_fail}，"
                                  f"不匹配 {index_match_fail}{_format_match_fail_detail(match_fail_detail)}，"
                                  f"错误 {index_error}，"
                                  f"有效 {index_sucess}，"
                                  f"耗时 {(end_time - start_time).seconds} 秒"
                                  f"匹配耗时 {(end_time - starttime).seconds} 秒"
                             )

        if self.is_indebug():
            log.debug(f"ret_array local")
            self.print_ret_array(matched_torrent)
        return ret_array

    def print_result_array(self, result_array):
        for result in result_array:
            log.info(f"item[title:{result.get('title', None)}, year:{result.get('year', None)}, season:{result.get('season', None)}, episode:{result.get('episode', None)}] ")

    def print_ret_array(self, torrents):
        for result in torrents:
            log.info(f"item[{result}]")

    def filter_search_results(self, result_array: list,
                              order_seq,
                              indexer,
                              filter_args: dict,
                              match_media,
                              start_time):
        """
        从搜索结果中匹配符合资源条件的记录
        """
        starttime = datetime.datetime.now()
        ret_array = []
        index_sucess = 0
        index_rule_fail = 0
        index_match_fail = 0
        index_error = 0
        matched_torrent = []
        # 「不匹配」的子项计数（只用于展示，sum 恒等于 index_match_fail）
        match_fail_detail = {}

        for item in result_array:
            try:
                # 名称
                torrent_name = item.get('title')
                # 描述
                description = item.get('description')
                if not torrent_name:
                    index_error += 1
                    continue
                enclosure = item.get('enclosure')
                size = item.get('size')
                seeders = item.get('seeders')
                peers = item.get('peers')
                page_url = item.get('page_url')
                uploadvolumefactor = round(float(item.get('uploadvolumefactor')), 1) if item.get(
                    'uploadvolumefactor') is not None else 1.0
                downloadvolumefactor = round(float(item.get('downloadvolumefactor')), 1) if item.get(
                    'downloadvolumefactor') is not None else 1.0
                imdbid = item.get("imdbid")
                labels = item.get("labels")
                # 全匹配模式下，非公开站点，过滤掉做种数为0的
                if filter_args.get("seeders") and not indexer.public and str(seeders) == "0":
                    log.info(f"【{self.client_name}】{torrent_name} 做种数为0")
                    index_rule_fail += 1
                    continue
                # 识别种子名称
                imdbid_match = False
                name_match = False
                year_match = False
                if match_media:
                    description = description if description else ""
                    torrent_name = torrent_name if torrent_name else ""
                    imdbid_match = imdbid and match_media.imdb_id and str(imdbid) == str(match_media.imdb_id)
                    # 繁简归一化后再做子串匹配：站点常用繁体命名（如「異次元駭客」），
                    # 而关键词是简体（如「异次元骇客」），不归一化则永远匹配不上。
                    # 只统一字形，不引入新的匹配维度，误匹配率不变。
                    torrent_name_norm = StringUtils.to_simplified(torrent_name)
                    description_norm = StringUtils.to_simplified(description)
                    org_string_norm = StringUtils.to_simplified(match_media.org_string)
                    original_title_norm = StringUtils.to_simplified(match_media.original_title)
                    name_match = org_string_norm in torrent_name_norm or \
                                original_title_norm in torrent_name_norm or \
                                org_string_norm in description_norm or \
                                original_title_norm in description_norm
                    # 年份一侧是 str（TMDB release_date[0:4]），但 match_media 若来自未填 TMDB 的
                    # MetaInfo 就会是 int（guessit 解析），直接 `in` 会 TypeError；统一成字符串再比，语义不变。
                    _media_year = _norm_year(match_media.year)
                    year_match = (not _media_year) or _media_year in torrent_name or \
                                 _media_year in description
                if (imdbid_match or name_match) and year_match and self.recognize_enhance_enable:
                    meta_info = MetaInfo(title=torrent_name,
                                         subtitle=f"{labels} {description}",
                                         mtype=match_media.media_type,
                                         cn_name=match_media.org_string,
                                         en_name=match_media.original_title,
                                         tmdb_id=match_media.tmdb_id,
                                         imdb_id=match_media.imdb_id)
                    meta_info.set_tmdb_info(self.media.get_tmdb_info(mtype=match_media.media_type,
                                                             tmdbid=match_media.tmdb_id,
                                                             append_to_response="all"))
                else:
                    meta_info = MetaInfo(title=torrent_name, subtitle=f"{labels} {description}")

                if not meta_info.get_name():
                    log.info(f"【{self.client_name}】{torrent_name} 无法识别到名称")
                    index_match_fail += 1
                    _bump_match_fail(match_fail_detail, "name")
                    continue
                # 大小及促销等
                meta_info.set_torrent_info(size=size,
                                           imdbid=imdbid,
                                           upload_volume_factor=uploadvolumefactor,
                                           download_volume_factor=downloadvolumefactor,
                                           labels=labels)

                # 先过滤掉可以明确的类型
                if meta_info.type == MediaType.TV and filter_args.get("type") == MediaType.MOVIE:
                    log.info(
                        f"【{self.client_name}】{torrent_name} 是 {meta_info.type.value}，"
                        f"不匹配类型：{filter_args.get('type').value}")
                    index_rule_fail += 1
                    continue
                # 检查订阅过滤规则匹配
                match_flag, res_order, match_msg = self.filter.check_torrent_filter(
                    meta_info=meta_info,
                    filter_args=filter_args,
                    uploadvolumefactor=uploadvolumefactor,
                    downloadvolumefactor=downloadvolumefactor)
                if not match_flag:
                    log.info(f"【{self.client_name}】{match_msg}")
                    index_rule_fail += 1
                    continue
                # 识别媒体信息
                if not match_media:
                    # 不过滤
                    media_info = meta_info
                else:
                    # 0-识别并模糊匹配；1-识别并精确匹配
                    if meta_info.imdb_id \
                            and match_media.imdb_id \
                            and str(meta_info.imdb_id) == str(match_media.imdb_id):
                        # IMDBID匹配，合并媒体数据
                        media_info = self.media.merge_media_info(meta_info, match_media)
                    else:
                        # 查询缓存
                        cache_info = self.media.get_cache_info(meta_info)
                        if match_media \
                                and str(cache_info.get("id")) == str(match_media.tmdb_id):
                            # 缓存匹配，合并媒体数据
                            media_info = self.media.merge_media_info(meta_info, match_media)
                        else:
                            # 重新识别
                            media_info = self.media.get_media_info(title=torrent_name, subtitle=description, chinese=False)
                            # 英文标题变体在 TMDB 搜不到 / 识别成别的 ID 时，
                            # 先用订阅标题复核种子原文，命中则按订阅 TMDB 信息放行
                            rechecked = None
                            if not media_info or not media_info.tmdb_info \
                                    or str(media_info.tmdb_id) != str(match_media.tmdb_id):
                                rechecked = _recheck_match_media(self.media, meta_info, match_media,
                                                                 torrent_name, description)
                            if rechecked is not None:
                                media_info = rechecked
                                log.info(f"【{self.client_name}】{torrent_name} 重新识别未命中，"
                                         f"标题复核与订阅一致，按订阅 TMDB {match_media.tmdb_id} 放行")
                            elif not media_info:
                                log.warn(f"【{self.client_name}】{torrent_name} 识别媒体信息出错！")
                                index_error += 1
                                continue
                            elif not media_info.tmdb_info:
                                log.info(
                                    f"【{self.client_name}】{torrent_name} 识别为 {media_info.get_name()} 未匹配到媒体信息")
                                index_match_fail += 1
                                _bump_match_fail(match_fail_detail, "tmdb")
                                continue
                            # TMDBID是否匹配
                            elif str(media_info.tmdb_id) != str(match_media.tmdb_id):
                                log.info(
                                    f"【{self.client_name}】{torrent_name} 识别为 "
                                    f"{media_info.type.value}/{media_info.get_title_string()}/{media_info.tmdb_id} "
                                    f"与 {match_media.type.value}/{match_media.get_title_string()}/{match_media.tmdb_id} 不匹配")
                                index_match_fail += 1
                                _bump_match_fail(match_fail_detail, "id")
                                continue
                            else:
                                # 合并媒体数据
                                media_info = self.media.merge_media_info(media_info, match_media)
                    # 过滤类型
                    if filter_args.get("type"):
                        if (filter_args.get("type") == MediaType.TV and media_info.type == MediaType.MOVIE) \
                                or (filter_args.get("type") == MediaType.MOVIE and media_info.type == MediaType.TV):
                            log.info(
                                f"【{self.client_name}】{torrent_name} 是 {media_info.type.value}/"
                                f"{media_info.tmdb_id}，不是 {filter_args.get('type').value}")
                            index_rule_fail += 1
                            continue
                    # 洗版
                    if match_media.over_edition:
                        # 季集不完整的资源不要
                        '''if media_info.type != MediaType.MOVIE \
                                and media_info.get_episode_list():
                            log.info(f"【{self.client_name}】"
                                     f"{media_info.get_title_string()}{media_info.get_season_string()} "
                                     f"正在洗版，过滤掉季集不完整的资源：{torrent_name} {description}")
                            continue'''
                        # 检查优先级是否更好
                        if match_media.res_order \
                                and int(res_order) <= int(match_media.res_order):
                            log.info(
                                f"【{self.client_name}】"
                                f"{media_info.get_title_string()}{media_info.get_season_string()} "
                                f"正在洗版，已洗版优先级：{100 - int(match_media.res_order)}，"
                                f"当前资源优先级：{100 - int(res_order)}，"
                                f"跳过低优先级或同优先级资源：{torrent_name}"
                            )
                            continue
                # 检查标题是否匹配季、集、年
                sey_ok = self.filter.is_torrent_match_sey(media_info,
                                                          filter_args.get("season"),
                                                          filter_args.get("episode"),
                                                          filter_args.get("year"))
                if not sey_ok and _retry_sey_without_subtitle(self.filter, media_info,
                                                               torrent_name, filter_args):
                    sey_ok = True
                    log.info(f"【{self.client_name}】{torrent_name} 副标题篇章号与标题季集冲突，"
                             f"已按原始标题修正为 {media_info.get_season_episode_string()}")
                if not sey_ok:
                    log.info(
                        f"【{self.client_name}】{torrent_name} 识别为 {media_info.type.value}/"
                        f"{media_info.get_title_string()}/{media_info.get_season_episode_string()} 不匹配季/集/年份")
                    index_match_fail += 1
                    _bump_match_fail(match_fail_detail, "sey")
                    continue

                # 匹配到了
                log.info(
                    f"【{self.client_name}】{torrent_name} {description} 识别为 {media_info.get_title_string()} "
                    f"{media_info.get_season_episode_string()} 匹配成功")
                media_info.set_torrent_info(site=indexer.name,
                                            site_order=order_seq,
                                            enclosure=enclosure,
                                            res_order=res_order,
                                            filter_rule=filter_args.get("rule"),
                                            size=size,
                                            seeders=seeders,
                                            peers=peers,
                                            description=description,
                                            page_url=page_url,
                                            upload_volume_factor=uploadvolumefactor,
                                            download_volume_factor=downloadvolumefactor)
                if media_info not in ret_array:
                    index_sucess += 1
                    ret_array.append(media_info)
                    matched_torrent.append(torrent_name)

                else:
                    index_rule_fail += 1
            except Exception as err:
                # 以前这里只 print 到 stdout：异常既不入日志也不计数，
                # 出错的种子凭空消失，现场只看到「有效 0、错误 0」，
                # 无法判断是「站点真没有」还是「程序内部报错」。
                index_error += 1
                log.error(f"【{self.client_name}】{locals().get('torrent_name', '')} 处理出错：{err}")
        # 循环结束
        # 计算耗时
        end_time = datetime.datetime.now()
        log.info(
            f"Online:【{self.client_name}】{indexer.name} {len(result_array)} 条数据中，"
            f"过滤 {index_rule_fail}，"
            f"不匹配 {index_match_fail}{_format_match_fail_detail(match_fail_detail)}，"
            f"错误 {index_error}，"
            f"有效 {index_sucess}，"
            f"耗时 {(end_time - start_time).seconds} 秒"
            f"匹配耗时 {(end_time - starttime).seconds} 秒"
        )
        # 有源数据但一条都没通过时，给出可归因的失败原因：
        #   过滤占多数 -> 订阅/站点过滤规则或促销条件拦下的
        #   不匹配占多数 -> 进一步细分到具体出口（名称脏/相似度/无条目/ID不符/年份季集）
        #   错误占多数 -> 种子名无法识别
        # 这几种情况在老代码里都只体现为「有效 0」，现场无法区分
        if result_array and index_sucess == 0:
            if index_rule_fail >= index_match_fail and index_rule_fail >= index_error:
                _fail_hint = "结果被过滤规则拦下（检查分辨率/质量/促销等过滤条件）"
            elif index_match_fail >= index_error:
                # 细分到占多数的那个出口，直接给出对应的排查方向
                _fail_hint = _dominant_match_fail_hint(match_fail_detail)
            else:
                _fail_hint = "种子名称无法识别"
            _fail_detail = _format_match_fail_detail(match_fail_detail)
            log.warn(f"【{self.client_name}】{indexer.name} {len(result_array)} 条数据全部未通过"
                     f"{_fail_detail}：{_fail_hint}")
            self.progress.update(ptype=ProgressKey.Search,
                                 text=f"{indexer.name} {len(result_array)} 条均未通过{_fail_detail}：{_fail_hint}")
        else:
            self.progress.update(ptype=ProgressKey.Search,
                                 text=f"{indexer.name} {len(result_array)} 条数据中，"
                                      f"过滤 {index_rule_fail}，"
                                      f"不匹配 {index_match_fail}{_format_match_fail_detail(match_fail_detail)}，"
                                      f"错误 {index_error}，"
                                      f"有效 {index_sucess}，"
                                      f"耗时 {(end_time - start_time).seconds} 秒"
                                      f"匹配耗时 {(end_time - starttime).seconds} 秒"
                                 )
        if self.is_indebug():
            log.debug(f"ret_array online")
            self.print_ret_array(matched_torrent)

        return ret_array
