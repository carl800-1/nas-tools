"""
集号编排归一化。

字幕组给动画编号有两种常见做法：每季从 1 重置，或全剧累计（绝对集号）；
同一部剧还可能混用，而种子标题里的「第 N 季」常常只是篇章号，TMDB 里根本没有这一季。

本模块不推断一部剧属于哪种编排，而是拿 TMDB 的真实分集表逐集做归属判定：
  1. 集号落在该季真实分集集合里      -> 直接命中
  2. 否则按各季集数累加的绝对区间反查 -> 绝对集号
  3. 反查失败、越界或跨季            -> 拒绝，由调用方保守跳过

这样「每季重置」和「第二季 6-10」都走第 1 条，不需要预先知道编排类型；
混合编排也能逐集处理。
"""
from typing import Dict, List, Optional, Tuple

# 归一化模式
MODE_DIRECT = "direct"
MODE_ABSOLUTE = "absolute"


def normalize_episodes(season,
                       episodes,
                       tmdb_seasons: Dict[int, dict]) -> Optional[Tuple[int, List[int], str]]:
    """
    把种子解析出的季集归一化到 TMDB 的季集口径。

    :param season: 种子解析出的季号，可能是字幕组的篇章号（TMDB 里不一定存在）
    :param episodes: 种子解析出的集号列表
    :param tmdb_seasons: TMDB 分集表，
        {季号: {"episodes": [真实分集号, ...], "count": 该季集数}}
    :return: (季号, 集号列表, 模式)，模式为 MODE_DIRECT / MODE_ABSOLUTE；
             判定不了返回 None
    """
    if not episodes or not tmdb_seasons:
        return None

    # 统一成 int，脏数据直接拒绝，不做猜测
    try:
        seed_eps = [int(ep) for ep in episodes]
        table = {}
        for key, value in tmdb_seasons.items():
            real_eps = [int(ep) for ep in (value.get("episodes") or [])]
            if not real_eps:
                continue
            table[int(key)] = {
                "episodes": real_eps,
                "count": int(value.get("count") or len(real_eps))
            }
    except (TypeError, ValueError):
        return None
    if not table:
        return None

    # 第 1 条：种子季在 TMDB 存在且集号全部落在真实分集集合里，直接命中。
    # TMDB 自身按累计编号时（如 S02 = 6..10），同样在这里命中，无需映射。
    info = table.get(int(season)) if season is not None else None
    if info and set(seed_eps).issubset(set(info["episodes"])):
        return int(season), seed_eps, MODE_DIRECT

    # 第 2 条：按季顺序累加集数，构造绝对集号区间，逐集反查真实季集。
    bounds = []
    offset = 0
    for one_season in sorted(s for s in table if s > 0):
        count = table[one_season]["count"]
        bounds.append((one_season, offset + 1, offset + count))
        offset += count

    mapped = []
    for ep in seed_eps:
        hit = None
        for one_season, low, high in bounds:
            if low <= ep <= high:
                real_eps = sorted(table[one_season]["episodes"])
                index = ep - low
                if index < len(real_eps):
                    hit = (one_season, real_eps[index])
                break
        if hit is None:
            return None
        mapped.append(hit)

    # 跨季绝对区间保持拒绝：下载门槛本来就是单季判定，放宽会牵连控重和文件筛选。
    if len({one_season for one_season, _ in mapped}) != 1:
        return None
    return mapped[0][0], [ep for _, ep in mapped], MODE_ABSOLUTE
