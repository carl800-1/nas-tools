# -*- coding: utf-8 -*-
import time

from cacheout import CacheManager, LRUCache, Cache

CACHES = {
    "tmdb_supply": {'maxsize': 200}
}

cacheman = CacheManager(CACHES, cache_class=LRUCache)

TokenCache = Cache(maxsize=256, ttl=4*3600, timer=time.time, default=None)

ConfigLoadCache = Cache(maxsize=1, ttl=10, timer=time.time, default=None)

CategoryLoadCache = Cache(maxsize=2, ttl=3, timer=time.time, default=None)

OpenAISessionCache = Cache(maxsize=100, ttl=3600, timer=time.time, default=None)

# TMDB 真实季分集表：字幕组常用绝对集号/篇章号，归一化时需要拿它逐集反查。
# 分集表几乎不变，缓存一周；容量按剧集数控制，取不到时归一化会保守跳过。
TmdbSeasonTableCache = Cache(maxsize=512, ttl=7 * 24 * 3600, timer=time.time, default=None)
